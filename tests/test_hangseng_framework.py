"""159920 恒生ETF（港股宽基）买卖点框架单测：东财主力资金流 + MA20 + 折价 + 阻力区（全离线）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import metrics as M
from etf_monitor import pipeline as PL
from etf_monitor import report as RP
from etf_monitor import rules as R
from etf_monitor import rules_config as RC


def _flow_df(vals_wan: list[float], end: str = "2026-12-25") -> pd.DataFrame:
    dates = list(pd.bdate_range(end=end, periods=len(vals_wan)))
    return pd.DataFrame({"date": dates, "main_net": [v * 10000.0 for v in vals_wan]})


def test_main_flow_signals_eased_and_accel():
    hf = RC.HANGSENG_FRAMEWORK
    # 前 10 日小幅流出，最后一日 -300 万（≤500 万）→ 流出收窄
    vals = [-800.0] * 9 + [-300.0]
    sig = M.main_flow_signals(
        _flow_df(vals), short_window=hf["flow_short_window"], long_window=hf["flow_long_window"],
        tiny_outflow_wan=hf["flow_tiny_outflow_wan"], accel_1d_wan=hf["flow_accel_1d_wan"],
        inflow_streak_min=hf["flow_inflow_streak_min"],
    )
    assert sig["sufficient"] is True
    assert sig["flow_1d_wan"] == pytest.approx(-300.0)
    assert sig["flow_5d_wan"] == pytest.approx(-3500.0)
    assert sig["flow_10d_wan"] == pytest.approx(-7500.0)
    assert sig["flow_eased"] is True
    assert sig["flow_accel"] is False
    assert sig["outflow_streak_days"] == 10 and sig["inflow_streak_days"] == 0

    # 单日 -2600 万（未超 3000 万）、5 日 -2790 万 vs 前 5 日 -6000 万（流出在收窄）：
    # 买①不满足（未收窄至 500 万内、无连续净流入）；卖②也不触发（未达单日阈值、5 日未扩大）
    vals2 = [-1200.0] * 5 + [-200.0, -100.0, 50.0, 60.0, -2600.0]
    sig2 = M.main_flow_signals(
        _flow_df(vals2), short_window=5, long_window=10,
        tiny_outflow_wan=hf["flow_tiny_outflow_wan"], accel_1d_wan=hf["flow_accel_1d_wan"],
    )
    assert sig2["flow_eased"] is False
    assert sig2["flow_accel"] is False
    # 单日加速：-3500 万（>3000 万）→ 卖②触发
    sig3 = M.main_flow_signals(_flow_df([-100.0] * 9 + [-3500.0]),
                               accel_1d_wan=hf["flow_accel_1d_wan"])
    assert sig3["flow_accel"] is True and sig3["flow_eased"] is False
    # 5 日净流出重新扩大：前 5 日 -300/日，后 5 日 -700/日
    vals4 = [-300.0] * 5 + [-700.0] * 5
    sig4 = M.main_flow_signals(_flow_df(vals4), short_window=5, accel_1d_wan=hf["flow_accel_1d_wan"])
    assert sig4["flow_5d_wan"] == pytest.approx(-3500.0)
    assert sig4["flow_prev5_wan"] == pytest.approx(-1500.0)
    assert sig4["flow_accel"] is True
    # 连续净流入 ≥2 日 → 买①满足
    sig5 = M.main_flow_signals(_flow_df([-100.0] * 8 + [60.0, 80.0]), short_window=5)
    assert sig5["inflow_streak_days"] == 2 and sig5["flow_eased"] is True
    # 数据缺失不推断
    empty = M.main_flow_signals(None)
    assert empty["sufficient"] is False and empty["flow_eased"] is None


def _row(**overrides) -> dict:
    row = {
        "code": "159920", "name": "恒生ETF华夏",
        "main_flow_date": "2026-12-25",
        "main_flow_1d_wan": -300.0, "main_flow_5d_wan": 800.0,
        "main_flow_prev5_wan": -1000.0, "main_flow_10d_wan": -2500.0,
        "main_flow_inflow_streak": 0,
        "nav": 1.3381, "nav_ma20": 1.3218, "nav_ma20_slope_pct": 0.25,
        "premium_rate": -0.1569,
        "price": 1.336, "volume_ratio_20d": 0.339, "daily_chg_pct": 0.075,
        "prior_low_20d": 1.293,
        "shares": 7300.0, "current_weight": 5.34, "target_weight": 12.0, "deviation": -6.66,
        "status_tag": "合理", "market_value": 9752.8, "pnl_pct": -7.16,
        "is_qdii": 1,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("main_flow_1d_wan", None, "主力资金流数据缺失"),
    ("main_flow_1d_wan", -1710.72, "资金流出未收窄"),
    ("nav", 1.3000, "未站上净值MA20"),
    ("nav_ma20_slope_pct", -0.19, "均线仍在下行"),
    ("premium_rate", 0.35, "买入存在溢价损耗"),
    ("premium_rate", None, "折溢价数据缺失"),
])
def test_hangseng_buy_gate_blocks_any_missing_condition(field, value, keyword):
    ok, reason = R.hangseng_buy_gate_verdict(_row(**{field: value}))
    assert ok is False
    assert keyword in reason


def test_hangseng_buy_gate_all_pass_and_streak():
    # 三条件满足：单日 -300 万（收窄至 ≤500 万）+ 净值站上MA20走平 + 折价 -0.16%
    ok, reason = R.hangseng_buy_gate_verdict(_row(main_flow_1d_wan=-300.0))
    assert ok is True
    assert "买入三条件确认" in reason and "折价保护" in reason
    # 单日仍大幅流出，但连续 2 日净流入 → 买①满足（注意：连续净流入时单日必为正）
    ok2, _ = R.hangseng_buy_gate_verdict(_row(main_flow_1d_wan=120.0, main_flow_inflow_streak=2))
    assert ok2 is True
    # 平价（0%）也满足折价 ≤0%
    ok3, _ = R.hangseng_buy_gate_verdict(_row(main_flow_1d_wan=-300.0, premium_rate=0.0))
    assert ok3 is True


def test_hangseng_exit_resistance_volume_and_low_break():
    # 进入 1.35~1.36 阻力区 + 量比 1.4 + 当日涨幅 0.2% → 放量滞涨减半
    act, reason = R.hangseng_exit_verdict(_row(
        price=1.352, volume_ratio_20d=1.4, daily_chg_pct=0.2,
        main_flow_1d_wan=-100.0, main_flow_5d_wan=100.0, main_flow_prev5_wan=50.0,
    ))
    assert "减半" in act and "阻力区放量滞涨" in act
    assert "1.35~1.36" in reason
    # 同区域但缩量（量比 0.8）→ 不触发
    assert R.hangseng_exit_verdict(_row(
        price=1.352, volume_ratio_20d=0.8, daily_chg_pct=0.2,
        main_flow_1d_wan=-100.0, main_flow_5d_wan=100.0, main_flow_prev5_wan=50.0,
    )) is None
    # 同区域放量但继续上攻（涨幅 1.5% > 0.5%）→ 视为突破，不触发
    assert R.hangseng_exit_verdict(_row(
        price=1.355, volume_ratio_20d=1.5, daily_chg_pct=1.5,
        main_flow_1d_wan=-100.0, main_flow_5d_wan=100.0, main_flow_prev5_wan=50.0,
    )) is None
    # 收盘跌破近 20 日回调低点 1.293 → 减半
    act2, reason2 = R.hangseng_exit_verdict(_row(
        price=1.290, prior_low_20d=1.293,
        main_flow_1d_wan=-100.0, main_flow_5d_wan=100.0, main_flow_prev5_wan=50.0,
    ))
    assert "减半" in act2 and "跌破近期低点" in act2
    assert "1.293" in reason2


def test_hangseng_exit_flow_accel():
    # 单日主力净流出 3500 万 > 3000 万 → 减半
    act, reason = R.hangseng_exit_verdict(_row(
        main_flow_1d_wan=-3500.0, main_flow_5d_wan=9999.0, main_flow_prev5_wan=9999.0))
    assert "减半" in act and "资金流出加速" in act
    assert "3,500 万元" in reason
    # 单日 -1200 万未超阈值，但近 5 日净流出较前 5 日重新扩大（-5000 < -3000）→ 减半
    act2, reason2 = R.hangseng_exit_verdict(_row(
        main_flow_1d_wan=-1200.0, main_flow_5d_wan=-5000.0, main_flow_prev5_wan=-3000.0))
    assert "减半" in act2 and "重新扩大" in reason2
    # 近 5 日仍为净流入 → 不触发
    assert R.hangseng_exit_verdict(_row(
        main_flow_1d_wan=-1200.0, main_flow_5d_wan=800.0, main_flow_prev5_wan=-3000.0)) is None
    # 无持仓不给出场
    assert R.hangseng_exit_verdict(_row(
        shares=0.0, main_flow_1d_wan=-3500.0)) is None


def test_build_signals_hangseng_gate_exit_integration():
    # 低配且三条件达标（含 QDII 身份）：买入闸门由本框架接管（不去套 QDII 的 Q20≈-0.99% 门槛）
    d = _row(premium_q20_1y=-0.9885, main_flow_1d_wan=-300.0)
    sigs = R.build_signals(pd.DataFrame([d]), cash=50000.0, total_assets=100000.0,
                           has_holdings=True, has_targets=True)
    assert sigs[0]["priority"] == "P2" and "买入三条件确认" in sigs[0]["reason"]

    # 低配但资金仍在流出（-1710 万，未收窄且无连续净流入）→ P4 暂停买入
    d2 = _row(main_flow_1d_wan=-1710.72, main_flow_inflow_streak=0)
    sigs2 = R.build_signals(pd.DataFrame([d2]), cash=50000.0, total_assets=100000.0,
                            has_holdings=True, has_targets=True)
    assert sigs2[0]["priority"] == "P4" and "港股宽基买卖点框架未满足" in sigs2[0]["action"]
    assert "资金流出未收窄" in sigs2[0]["reason"]

    # 持仓且近 5 日净流出扩大 → P5 减半（7300 -> 3600 份）
    d3 = _row(main_flow_1d_wan=-1200.0, main_flow_5d_wan=-5000.0, main_flow_prev5_wan=-3000.0)
    sigs3 = R.build_signals(pd.DataFrame([d3]), cash=50000.0, total_assets=100000.0,
                            has_holdings=True, has_targets=True)
    assert sigs3[0]["priority"] == "P5" and "资金流出加速" in sigs3[0]["action"]
    assert sigs3[0]["suggested_shares"] == 3600

    # 持仓且跌破近 20 日低点 → P5 减半
    d4 = _row(price=1.290, prior_low_20d=1.293, main_flow_1d_wan=-100.0,
              main_flow_5d_wan=100.0, main_flow_prev5_wan=50.0,
              current_weight=5.34, target_weight=2.0, deviation=3.34)
    sigs4 = R.build_signals(pd.DataFrame([d4]), cash=50000.0, total_assets=100000.0,
                            has_holdings=True, has_targets=True)
    assert sigs4[0]["priority"] == "P5" and "跌破近期低点" in sigs4[0]["action"]


def test_fetch_etf_fund_flow_normalizes_and_caches(monkeypatch, tmp_db):
    from etf_monitor import config as C
    from etf_monitor.datasource import DataSource

    calls: list[tuple[str, str]] = []

    def fake(stock="", market="sh"):
        calls.append((stock, market))
        dates = pd.bdate_range(end="2026-12-25", periods=30)
        return pd.DataFrame({
            "日期": [d.strftime("%Y-%m-%d") for d in dates],
            "收盘价": [1.30] * 30,
            "涨跌幅": [0.0] * 30,
            "主力净流入-净额": [-1.0e6 * (i + 1) for i in range(30)],
        })

    monkeypatch.setattr("etf_monitor.datasource.ak.stock_individual_fund_flow", fake)
    ds = DataSource()
    df = ds.fetch_etf_fund_flow("159920")
    assert df is not None and len(df) == 30
    assert calls == [("159920", "sz")]
    assert df["date"].is_monotonic_increasing
    assert float(df["main_net"].iloc[-1]) == pytest.approx(-30.0e6)
    assert (C.CACHE_DIR / "etf_fund_flow_159920.parquet").exists()
    # 6h 内再次调用命中缓存，不再请求接口
    ds.fetch_etf_fund_flow("159920")
    assert len(calls) == 1


def test_pipeline_injects_hangseng_fields_and_report_section(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments

    class HangsengDS(FakeDS):
        def fetch_etf_hist(self, code):
            if code == "159920":
                n = 120
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                # 单边缓升：净值 > MA20 且斜率 > 0；前低 20 日 < 现价
                closes = [1.20 + (1.336 - 1.20) * i / (n - 1) for i in range(n)]
                return pd.DataFrame({
                    "date": dates, "open": closes,
                    "high": [c * 1.003 for c in closes], "low": [c * 0.997 for c in closes],
                    "close": closes, "volume": [1_000_000.0] * n,
                })
            return super().fetch_etf_hist(code)

        def fetch_etf_nav_hist(self, code):
            if code == "159920":
                h = self.fetch_etf_hist(code)
                return pd.DataFrame({"date": h["date"], "nav": h["close"],
                                     "growth": h["close"].pct_change().fillna(0.0)})
            return super().fetch_etf_nav_hist(code)

        def fetch_etf_list(self):
            base = super().fetch_etf_list()
            extra = pd.DataFrame([("159920", "恒生ETF华夏", "海外股票型", 1.336, 1.3381, DATA_DATE)],
                                 columns=base.columns)
            return pd.concat([base, extra], ignore_index=True)

        def fetch_etf_fund_flow(self, code, lookback=40):
            if code != "159920":
                return None
            # 前 8 日 -1000 万/日，最后 2 日小幅净流入：买①（连续≥2日净流入）满足、卖②不触发
            vals = [-1000.0] * 8 + [80.0, 120.0]
            dates = pd.bdate_range(end=DATA_DATE, periods=len(vals))
            return pd.DataFrame({"date": dates, "main_net": [v * 10000.0 for v in vals]})

    inst = _instruments()
    inst = inst[inst["code"] != "159920"]
    inst = pd.concat([inst, pd.DataFrame([{
        "code": "159920", "name": "恒生ETF华夏", "type": "unclassified",
        "target_weight": 15.0, "index_code": "",
        "is_dividend": 0, "is_qdii": 1, "is_bond": 0, "is_commodity": 0,
        "dividend_yield_override": None, "grid_up_pct": None, "grid_down_pct": None,
        "pool_type": "core",
    }])], ignore_index=True)
    hold = pd.concat([_holdings(), pd.DataFrame([{
        "code": "159920", "shares": 7300.0, "cost_price": 1.439,
    }])], ignore_index=True)

    monkeypatch.setattr(PL, "DataSource", lambda: HangsengDS())
    # total_assets=150000 -> 159920 市值约 9,753 元 ≈ 6.5%，目标 15% -> 偏离约 -8.5pp -> P2 补仓
    res = PL.run_refresh(["159920"], inst, hold, 150000.0, 50000.0, refreshed_on="2026-12-28")
    r = res.diag.set_index("code").loc["159920"]
    assert r["main_flow_date"] == DATA_DATE
    assert float(r["main_flow_1d_wan"]) == pytest.approx(120.0)
    assert float(r["main_flow_5d_wan"]) == pytest.approx(-2800.0)
    assert int(r["main_flow_inflow_streak"]) == 2
    assert r["prior_low_20d"] is not None and float(r["prior_low_20d"]) < float(r["price"])
    notes = str(r["notes"])
    assert "主力资金流（东财订单流口径" in notes and "港股宽基买点待" in notes and "卖点盯" in notes
    sig = [s for s in res.signals if s["code"] == "159920"][0]
    assert sig["priority"] == "P2" and "买入三条件确认" in sig["reason"]

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 150000.0, 50000.0)
    assert "### 6.10 港股宽基 ETF 买卖点框架" in md
    assert "①流出收窄/转正" in md and "②站稳MA20且走平" in md and "③折价≤0%" in md
    assert "①阻力区放量滞涨" in md and "②流出加速" in md and "③跌破近期低点" in md
    assert "东财（ak.stock_individual_fund_flow" in md and "订单流口径" in md
