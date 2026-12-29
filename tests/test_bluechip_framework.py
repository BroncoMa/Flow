"""510300 沪深300（蓝筹宽基）买卖点框架单测：资金托底 + 超卖修复 + 估值否决（全离线）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import metrics as M
from etf_monitor import pipeline as PL
from etf_monitor import report as RP
from etf_monitor import rules as R
from etf_monitor import rules_config as RC


def _shares_df(values: list[float], end: str = "2026-12-25", ytd_base: float | None = None) -> pd.DataFrame:
    dates = list(pd.bdate_range(end=end, periods=len(values)))
    rows = [{"date": d, "shares": v} for d, v in zip(dates, values)]
    if ytd_base is not None:
        rows.insert(0, {"date": pd.Timestamp("2025-12-31"), "shares": ytd_base})
    return pd.DataFrame(rows)


def test_share_flow_signals_outflow_streak():
    bf = RC.BLUECHIP_FRAMEWORK
    # 前 20 日持平，随后 2 日净申购，最后 3 日连续净赎回
    vals = [640.0e8] * 20 + [643.0e8, 645.0e8, 644.0e8, 643.0e8, 642.0e8]
    sig = M.share_flow_signals(
        _shares_df(vals), nav_price=3.98,
        ease_wan=0.0, accel_wan=bf["flow_redeem_1d_wan"],
        short_window=bf["flow_short_window"], long_window=bf["flow_long_window"],
    )
    assert sig["sufficient"] is True
    assert sig["outflow_streak_days"] == 3
    assert sig["inflow_streak_days"] == 0
    assert sig["flow_5d_wan"] == pytest.approx(2.0e8 * 3.98 / 1e4, abs=50.0)
    assert sig["flow_20d_wan"] == pytest.approx(2.0e8 * 3.98 / 1e4, abs=50.0)
    assert sig["flow_20d_wan"] > 0
    # 末日转为净申购 -> 连续净赎回归零、连续净申购 1 日
    vals2 = vals + [643.0e8]
    sig2 = M.share_flow_signals(
        _shares_df(vals2), nav_price=3.98,
        ease_wan=0.0, accel_wan=bf["flow_redeem_1d_wan"],
        short_window=bf["flow_short_window"], long_window=bf["flow_long_window"],
    )
    assert sig2["outflow_streak_days"] == 0
    assert sig2["inflow_streak_days"] == 1


def _row(**overrides) -> dict:
    row = {
        "code": "510300", "name": "沪深300ETF华泰",
        "flow_1d_wan": 136800.0, "flow_5d_wan": 1853400.0, "flow_20d_wan": 4182900.0,
        "flow_inflow_streak": 2, "flow_outflow_streak": 0,
        "nav": 4.10, "nav_ma20": 4.05, "nav_ma20_slope_pct": 0.15,
        "rsi14": 45.0, "rsi14_prev": 38.0, "rsi14_recent_min": 33.99, "rsi14_fade": 0,
        "pe_pct": 66.7,
        "price": 3.978, "ma50": 4.0948, "volume_ratio_20d": 0.51,
        "shares": 3800.0, "current_weight": 8.0, "target_weight": 8.0, "deviation": 0.0,
        "status_tag": "合理", "market_value": 15116.4, "pnl_pct": -8.28,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("flow_5d_wan", None, "份额资金流数据缺失"),
    ("flow_20d_wan", -5000.0, "资金净流入未持续"),
    ("flow_5d_wan", -1.0, "资金净流入未持续"),
    ("nav", 4.00, "未站上净值MA20"),
    ("nav_ma20_slope_pct", -0.08, "均线仍在下行"),
    ("rsi14", 36.68, "仍处超卖区"),
    ("rsi14", 44.0, "未回升"),           # 前值 45.0 > 当前，未回升
    ("rsi14_recent_min", 42.0, "未进入超卖区"),
    ("rsi14", None, "RSI14 数据缺失"),
    ("pe_pct", 72.0, "估值偏高"),
])
def test_bluechip_buy_gate_blocks_any_missing_condition(field, value, keyword):
    kwargs = {field: value}
    if field == "rsi14" and value == 44.0:
        kwargs.update({"rsi14_prev": 45.0})
    ok, reason = R.bluechip_buy_gate_verdict(_row(**kwargs))
    assert ok is False
    assert keyword in reason


def test_bluechip_buy_gate_all_pass():
    ok, reason = R.bluechip_buy_gate_verdict(_row())
    assert ok is True
    assert "买入三条件确认" in reason and "资金净流入持续" in reason
    assert "RSI14 45.0" in reason and "估值高位否决未触发" in reason
    # PE 缺失：不启用估值否决，但三条件满足仍放行
    ok2, reason2 = R.bluechip_buy_gate_verdict(_row(pe_pct=None))
    assert ok2 is True and "估值高位否决未启用" in reason2


def test_bluechip_exit_resistance_band_and_volume_override():
    # 价格进入 MA50 ±1.5% 且量比 <1.2 -> 反弹受阻，减半
    act, reason = R.bluechip_exit_verdict(_row(price=4.08, ma50=4.0948, volume_ratio_20d=0.5))
    assert "减半" in act and "MA50阻力" in act
    assert "未放量突破" in reason
    # 放量突破（量比 ≥1.2）-> 不触发，其余条件也没触发 -> None
    assert R.bluechip_exit_verdict(_row(price=4.08, ma50=4.0948, volume_ratio_20d=1.3)) is None
    # 现价距 MA50 约 -2.9%，远离阻力区 -> 不触发
    assert R.bluechip_exit_verdict(_row()) is None


def test_bluechip_exit_flow_reversal_and_rsi_fade():
    # 连续 3 日净赎回 -> 减半
    act, reason = R.bluechip_exit_verdict(_row(flow_outflow_streak=3))
    assert "减半" in act and "资金净流入趋势逆转" in act
    assert "连续 3 个交易日净赎回" in reason
    # 单日净赎回 25 亿 (>20 亿) -> 减半
    act2, reason2 = R.bluechip_exit_verdict(_row(flow_outflow_streak=2, flow_1d_wan=-250000.0))
    assert "减半" in act2 and "25.00 亿元" in reason2
    # 连续净赎回仅 2 日且单日 1.37 亿，未达阈值 -> None
    assert R.bluechip_exit_verdict(_row(flow_outflow_streak=2, flow_1d_wan=-136800.0)) is None
    # RSI 冲高至 60~70 后拐头向下 -> 减半
    act3, reason3 = R.bluechip_exit_verdict(_row(rsi14_fade=1, rsi14=57.5, rsi14_prev=61.2))
    assert "减半" in act3 and "RSI冲高后拐头向下" in act3
    assert "现回落至 57.5" in reason3 and "跌破 60" in reason3
    # 无持仓不给出场
    assert R.bluechip_exit_verdict(_row(flow_outflow_streak=3, shares=0.0)) is None


def test_build_signals_bluechip_gate_and_exit_integration():
    # 低配且三条件达标 -> P2 补仓
    diag = pd.DataFrame([_row(current_weight=4.0, target_weight=12.0, deviation=-8.0)])
    sigs = R.build_signals(diag, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs[0]["priority"] == "P2" and "买入三条件确认" in sigs[0]["reason"]

    # 低配但 RSI 未回升 -> P4 暂停买入（蓝筹宽基框架）
    diag2 = pd.DataFrame([_row(current_weight=4.0, target_weight=12.0, deviation=-8.0, rsi14=36.68)])
    sigs2 = R.build_signals(diag2, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs2[0]["priority"] == "P4" and "蓝筹宽基买卖点框架未满足" in sigs2[0]["action"]
    assert "仍处超卖区" in sigs2[0]["reason"]

    # 持仓且连续 3 日净赎回 -> P5 减半（3800 -> 1900 份）
    diag3 = pd.DataFrame([_row(flow_outflow_streak=3)])
    sigs3 = R.build_signals(diag3, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs3[0]["priority"] == "P5" and "资金净流入趋势逆转" in sigs3[0]["action"]
    assert sigs3[0]["suggested_shares"] == 1900

    # 持仓且价格处于 MA50 阻力区未放量 -> P5 减半
    diag4 = pd.DataFrame([_row(price=4.08, ma50=4.0948, volume_ratio_20d=0.5)])
    sigs4 = R.build_signals(diag4, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs4[0]["priority"] == "P5" and "MA50阻力" in sigs4[0]["action"]

    # 持仓且 RSI 冲高后拐头 -> P5 减半
    diag5 = pd.DataFrame([_row(rsi14_fade=1)])
    sigs5 = R.build_signals(diag5, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs5[0]["priority"] == "P5" and "RSI冲高后拐头向下" in sigs5[0]["action"]


def test_pipeline_injects_bluechip_fields_and_report_section(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments

    class BlueChipDS(FakeDS):
        def fetch_etf_list(self):
            base = super().fetch_etf_list()
            extra = pd.DataFrame([("510300", "沪深300ETF华泰", "股票型", 3.978, 3.9802, DATA_DATE)],
                                 columns=base.columns)
            return pd.concat([base, extra], ignore_index=True)

        def fetch_etf_hist(self, code):
            if code == "510300":
                n = 120
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                # 前 60 日 4.40，后 60 日线性下行到 3.978：现价 < MA20、均线下行、RSI 超卖
                closes = [4.40] * 60 + [4.30 - (4.30 - 3.978) * i / 59.0 for i in range(60)]
                return pd.DataFrame({
                    "date": dates, "open": closes,
                    "high": [c * 1.002 for c in closes], "low": [c * 0.998 for c in closes],
                    "close": closes, "volume": [1_000_000.0] * n,
                })
            return super().fetch_etf_hist(code)

        def fetch_etf_nav_hist(self, code):
            if code == "510300":
                h = self.fetch_etf_hist(code)
                return pd.DataFrame({"date": h["date"], "nav": h["close"],
                                     "growth": h["close"].pct_change().fillna(0.0)})
            return super().fetch_etf_nav_hist(code)

        def fetch_sse_etf_shares(self, code, lookback_days=25):
            if code != "510300":
                return None
            # 20 日持平后 2 日净申购、最后 3 日连续净赎回：近5/20日仍净流入，但触发卖②
            vals = [640.0e8] * 20 + [642.0e8, 644.0e8, 643.0e8, 642.0e8, 641.0e8]
            dates = list(pd.bdate_range(end=DATA_DATE, periods=len(vals)))
            rows = [{"date": pd.Timestamp("2025-12-31"), "shares": 888.0e8}]
            rows += [{"date": d, "shares": v} for d, v in zip(dates, vals)]
            return pd.DataFrame(rows)

    inst = _instruments()
    inst = pd.concat([inst, pd.DataFrame([{
        "code": "510300", "name": "沪深300ETF华泰", "type": "unclassified",
        "target_weight": 8.0, "index_code": "000300",
        "is_dividend": 0, "is_qdii": 0, "is_bond": 0, "is_commodity": 0,
        "dividend_yield_override": None, "grid_up_pct": None, "grid_down_pct": None,
        "pool_type": "core",
    }])], ignore_index=True)
    hold = pd.concat([_holdings(), pd.DataFrame([{
        "code": "510300", "shares": 3800.0, "cost_price": 4.337,
    }])], ignore_index=True)

    monkeypatch.setattr(PL, "DataSource", lambda: BlueChipDS())
    # total_assets=200000 -> 510300 仓位约 7.6%，偏离 -0.4pp：不触发 P3，走框架 P5
    res = PL.run_refresh(["510300"], inst, hold, 200000.0, 50000.0, refreshed_on="2026-12-28")
    r = res.diag.set_index("code").loc["510300"]
    assert r["flow_date"] == DATA_DATE
    assert float(r["flow_20d_wan"]) > 0
    assert int(r["flow_outflow_streak"]) == 3
    assert r["rsi14_recent_min"] is not None and r["rsi14_prev"] is not None
    assert r["fund_scale"] == pytest.approx(641.0e8 * float(r["nav"]) / 1e8, rel=0.01)
    notes = str(r["notes"])
    assert "份额资金流" in notes and "蓝筹宽基买点待" in notes and "卖点盯" in notes
    assert "蓝筹宽基ETF折溢价" in notes
    sig = [s for s in res.signals if s["code"] == "510300"][0]
    assert sig["priority"] == "P5" and "资金净流入趋势逆转" in sig["action"]
    assert sig["suggested_shares"] == 1900

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 200000.0, 50000.0)
    assert "### 6.8 蓝筹宽基 ETF 买卖点框架" in md
    assert "①净流入持续" in md and "②净流入逆转" in md and "③60~70后拐头" in md
    assert "中位数法" in md
