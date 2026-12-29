"""515070 人工智能（行业主题）买卖点框架单测：超卖修复 + MA20 + 资金流确认（全离线）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import metrics as M
from etf_monitor import pipeline as PL
from etf_monitor import report as RP
from etf_monitor import rules as R
from etf_monitor import rules_config as RC


def _shares_df(values: list[float], end: str = "2026-12-25") -> pd.DataFrame:
    dates = list(pd.bdate_range(end=end, periods=len(values)))
    return pd.DataFrame({"date": dates, "shares": values})


def test_share_flow_signals_prev5_and_streak():
    sf = RC.SECTOR_FRAMEWORK
    # 前 9 日持平，最后 6 日每日净申购 0.18 亿份（×0.8 ≈ 1440 万元）
    vals = [70.0e8] * 9 + [70.0e8 + 0.18e8 * i for i in range(1, 7)]
    sig = M.share_flow_signals(
        _shares_df(vals), nav_price=0.8,
        ease_wan=sf["flow_ease_wan"], accel_wan=sf["flow_accel_wan"],
        short_window=sf["flow_short_window"], long_window=sf["flow_long_window"],
    )
    assert sig["sufficient"] is True
    assert sig["inflow_streak_days"] == 6
    assert sig["flow_prev5_wan"] == pytest.approx(0.18e8 * 0.8 / 1e4, abs=1.0)
    assert sig["flow_5d_wan"] == pytest.approx(5 * 0.18e8 * 0.8 / 1e4, abs=5.0)
    assert sig["flow_1d_wan"] == pytest.approx(0.18e8 * 0.8 / 1e4, abs=1.0)


def test_rsi_framework_state_rebound_and_fade():
    # 下跌后回升：RSI 曾进入超卖区，当前回升且高于前值
    up = [100 - i for i in range(15)] + [85 + 1.2 * i for i in range(1, 8)]
    s1 = pd.Series(up, index=pd.bdate_range("2026-01-01", periods=len(up)))
    st1 = M.rsi_framework_state(s1)
    assert st1["sufficient"] is True
    assert st1["recent_min"] < 40 and st1["rsi"] >= 40 and st1["rsi"] > st1["rsi_prev"]
    assert st1["rebounded"] is True and st1["fade"] is False

    # 上涨后回落：RSI 曾进入 50~60 区间，随后跌破 50 且低于前值
    fade = [100 + i for i in range(20)] + [119 - 1.5 * i for i in range(1, 9)]
    s2 = pd.Series(fade, index=pd.bdate_range("2026-01-01", periods=len(fade)))
    st2 = M.rsi_framework_state(s2)
    assert st2["fade"] is True and st2["rsi"] < 50 and st2["rsi"] < st2["rsi_prev"]
    assert st2["rebounded"] is False
    assert M.rsi_framework_state(None)["sufficient"] is False


def _row(**overrides) -> dict:
    row = {
        "code": "515070", "name": "人工智能ETF华夏",
        "rsi14": 45.0, "rsi14_prev": 38.0, "rsi14_recent_min": 30.0,
        "nav": 0.8800, "nav_ma20": 0.8600, "nav_ma20_slope_pct": 0.5,
        "flow_inflow_streak": 5, "flow_5d_wan": 5000.0, "flow_prev5_wan": 1000.0,
        "flow_1d_wan": 800.0, "rsi14_fade": 0,
        "price": 0.8900, "volume_ratio_20d": 1.4, "daily_chg_pct": 0.2,
        "shares": 3200.0, "current_weight": 1.41, "target_weight": 0.0, "deviation": 1.41,
        "status_tag": "低估", "market_value": 2848.0,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("rsi14", 38.2, "仍处超卖区"),
    ("rsi14_prev", 46.0, "未回升"),
    ("rsi14_prev", None, "RSI14 数据缺失"),
    ("rsi14_recent_min", 45.0, "未进入超卖区"),
    ("nav", 0.8400, "未站上净值MA20"),
    ("nav_ma20_slope_pct", -0.3, "仍在下行"),
    ("flow_inflow_streak", 2, "连续净申购仅 2 日"),
    ("flow_inflow_streak", None, "份额资金流数据缺失"),
    ("flow_5d_wan", 2000.0, "力度不足"),
    ("flow_prev5_wan", 6000.0, "未较前5日"),
    ("nav_ma20", None, "技术确认数据缺失"),
])
def test_sector_buy_gate_blocks_any_missing_condition(field, value, keyword):
    ok, reason = R.sector_buy_gate_verdict(_row(**{field: value}))
    assert ok is False
    assert keyword in reason


def test_sector_buy_gate_all_pass():
    ok, reason = R.sector_buy_gate_verdict(_row())
    assert ok is True
    assert "买入三条件确认" in reason and "RSI14" in reason and "资金净流入持续扩大" in reason


def test_sector_exit_ma20_stall_fade_and_outflow():
    # ① 价格在净值MA20 ±1.5% 阻力区、量比 ≥1.2、当日涨幅 <1% -> 放量滞涨减半
    act, reason = R.sector_exit_verdict(_row(price=0.8650, nav_ma20=0.8600,
                                             volume_ratio_20d=1.5, daily_chg_pct=0.3,
                                             rsi14_fade=0, flow_1d_wan=100.0))
    assert "减半" in act and "放量滞涨" in act and "量比 1.50" in reason
    # 放量但大涨（≥1%）不视为滞涨 -> 不触发
    assert R.sector_exit_verdict(_row(price=0.8650, nav_ma20=0.8600, volume_ratio_20d=1.5,
                                      daily_chg_pct=1.8, rsi14_fade=0, flow_1d_wan=100.0)) is None
    # 缩量反弹 -> 不触发卖①
    assert R.sector_exit_verdict(_row(price=0.8650, nav_ma20=0.8600, volume_ratio_20d=0.8,
                                      daily_chg_pct=0.3, rsi14_fade=0, flow_1d_wan=100.0)) is None

    # ② RSI 回升至 50~60 后拐头向下 -> 减半
    act2, reason2 = R.sector_exit_verdict(_row(rsi14_fade=1, rsi14=38.2, rsi14_prev=41.7,
                                               price=0.803, nav_ma20=0.8680))
    assert "RSI修复后拐头向下" in act2 and "38.2" in reason2 and "41.7" in reason2

    # ③ 单日净流出 ≥1亿元 -> 减半
    act3, reason3 = R.sector_exit_verdict(_row(flow_1d_wan=-12000.0, rsi14_fade=0,
                                               price=0.803, nav_ma20=0.8680))
    assert "单日净流出放大" in act3 and "12,000" in reason3

    # 无持仓不出场
    assert R.sector_exit_verdict(_row(flow_1d_wan=-12000.0, shares=0.0)) is None


def test_build_signals_sector_gate_and_exit_integration():
    # 低配且三条件达标 -> P2 补仓
    diag = pd.DataFrame([_row(current_weight=2.0, target_weight=8.0, deviation=-6.0,
                              market_value=2848.0, shares=3200.0)])
    sigs = R.build_signals(diag, cash=50000.0, total_assets=100000.0,
                           has_holdings=True, has_targets=True)
    assert sigs[0]["priority"] == "P2" and "买入三条件确认" in sigs[0]["reason"]

    # 低配但 RSI 未回升至 40 -> P4 暂停买入（行业主题框架）
    diag2 = pd.DataFrame([_row(current_weight=2.0, target_weight=8.0, deviation=-6.0,
                               rsi14=38.2)])
    sigs2 = R.build_signals(diag2, cash=50000.0, total_assets=100000.0,
                            has_holdings=True, has_targets=True)
    assert sigs2[0]["priority"] == "P4" and "行业主题买卖点框架未满足" in sigs2[0]["action"]
    assert "仍处超卖区" in sigs2[0]["reason"]

    # 持仓且 RSI 修复后拐头向下 -> P5 减半（3200 -> 1600 份）
    diag3 = pd.DataFrame([_row(rsi14_fade=1, rsi14=38.2, rsi14_prev=41.7)])
    sigs3 = R.build_signals(diag3, cash=50000.0, total_assets=100000.0,
                            has_holdings=True, has_targets=True)
    assert sigs3[0]["priority"] == "P5" and "RSI修复后拐头向下" in sigs3[0]["action"]
    assert sigs3[0]["suggested_shares"] == 1600

    # 持仓且单日净流出 ≥1 亿 -> P5 减半
    diag4 = pd.DataFrame([_row(flow_1d_wan=-12000.0, rsi14_fade=0)])
    sigs4 = R.build_signals(diag4, cash=50000.0, total_assets=100000.0,
                            has_holdings=True, has_targets=True)
    assert sigs4[0]["priority"] == "P5" and "单日净流出放大" in sigs4[0]["action"]


def test_pipeline_injects_sector_fields_and_report_section(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments

    class SectorDS(FakeDS):
        def fetch_etf_list(self):
            df = super().fetch_etf_list()
            extra = pd.DataFrame([("515070", "人工智能ETF华夏", "股票型", 0.8800, 0.8800, DATA_DATE)],
                                 columns=df.columns)
            return pd.concat([df, extra], ignore_index=True)

        def fetch_etf_hist(self, code):
            if code == "515070":
                n = 120
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                closes = [0.80 + 0.08 * i / (n - 1) for i in range(n)]   # 稳步上行，RSI 高位、MA20 上行
                return pd.DataFrame({
                    "date": dates, "open": closes,
                    "high": [c * 1.002 for c in closes], "low": [c * 0.998 for c in closes],
                    "close": closes, "volume": [1_000_000.0] * n,          # 量比 1.0，不触发放量滞涨
                })
            return super().fetch_etf_hist(code)

        def fetch_etf_nav_hist(self, code):
            if code == "515070":
                h = self.fetch_etf_hist(code)
                return pd.DataFrame({"date": h["date"], "nav": h["close"],
                                     "growth": h["close"].pct_change().fillna(0.0)})
            return super().fetch_etf_nav_hist(code)

        def fetch_sse_etf_shares(self, code, lookback_days=25):
            if code != "515070":
                return None
            vals = [70.0e8] * 20 + [70.0e8 - 1.5e8]   # 末日净赎回 1.5 亿份 × 0.88 ≈ 1.32 亿元
            dates = list(pd.bdate_range(end=DATA_DATE, periods=len(vals)))
            rows = [{"date": pd.Timestamp("2025-12-31"), "shares": 45.0e8}]
            rows += [{"date": d, "shares": v} for d, v in zip(dates, vals)]
            return pd.DataFrame(rows)

    monkeypatch.setattr(PL, "DataSource", lambda: SectorDS())
    inst = pd.concat([_instruments(), pd.DataFrame([{
        "code": "515070", "name": "人工智能ETF华夏", "type": "unclassified",
        "target_weight": 0.0, "index_code": "930713", "is_dividend": 0,
        "is_qdii": 0, "is_bond": 0, "is_commodity": 0,
        "dividend_yield_override": None, "grid_up_pct": None, "grid_down_pct": None,
        "pool_type": "satellite",
    }])], ignore_index=True)
    hold = pd.concat([_holdings(), pd.DataFrame([{
        "code": "515070", "shares": 3200.0, "cost_price": 0.657,
    }])], ignore_index=True)
    res = PL.run_refresh(
        ["159513", "159866", "513920", "510500", "515070"],
        inst, hold, 182510.0, 10643.0, refreshed_on="2026-12-28",
    )
    r = res.diag.set_index("code").loc["515070"]
    assert r["flow_date"] == DATA_DATE
    assert r["flow_1d_wan"] == pytest.approx(-13200.0, abs=50.0)
    assert r["flow_prev5_wan"] == pytest.approx(0.0, abs=1.0)
    assert int(r["flow_inflow_streak"]) == 0
    assert r["rsi14_prev"] is not None and r["rsi14_recent_min"] is not None
    assert int(r["rsi14_fade"]) == 0
    assert r["daily_chg_pct"] is not None and r["daily_chg_pct"] > 0
    assert r["premium_rate"] == pytest.approx(0.0, abs=0.05)
    assert r["fund_scale"] == pytest.approx(68.5e8 * float(r["nav"]) / 1e8, rel=0.01)
    notes = str(r["notes"])
    assert "份额资金流" in notes and "行业主题买点待" in notes and "卖点盯" in notes
    assert "行业主题ETF折溢价" in notes
    sig = [s for s in res.signals if s["code"] == "515070"][0]
    assert sig["priority"] == "P5" and "单日净流出放大" in sig["action"]
    assert sig["suggested_shares"] == 1600

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 182510.0, 10643.0)
    assert "### 6.7 行业主题 ETF 买卖点框架" in md
    assert "③净流入持续扩大" in md and "②50~60后拐头" in md and "③单日净流出≥1亿" in md
