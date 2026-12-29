"""513920 港股红利 ETF 买卖点框架单测（资金流约束版，全离线）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import metrics as M
from etf_monitor import pipeline as PL
from etf_monitor import report as RP
from etf_monitor import rules as R


def _shares_df(values: list[float], end: str = "2026-12-25", ytd_base: float | None = None) -> pd.DataFrame:
    """构造上交所日频份额序列（份）。ytd_base 为去年最后一个交易日份额。"""
    dates = list(pd.bdate_range(end=end, periods=len(values)))
    rows = [{"date": d, "shares": v} for d, v in zip(dates, values)]
    if ytd_base is not None:
        rows.insert(0, {"date": pd.Timestamp("2025-12-31"), "shares": ytd_base})
    return pd.DataFrame(rows)


def test_share_flow_signals_eased_when_redemption_small():
    # 前 20 日净赎回，最后一日份额持平（净赎回 0，收窄至千万级以下）
    vals = [18.0e8 - i * 0.05e8 for i in range(20)] + [17.05e8, 17.05e8]
    sig = M.share_flow_signals(_shares_df(vals), nav_price=1.6)
    assert sig["sufficient"] is True
    assert sig["flow_1d_wan"] == pytest.approx(0.0)
    assert sig["flow_eased"] is True
    assert sig["flow_accel"] is False


def test_share_flow_signals_accel_on_big_single_day_redemption():
    vals = [18.0e8] * 20 + [18.0e8, 17.9e8]   # 末日赎回 0.1 亿份 × 1.6 = 1600 万
    sig = M.share_flow_signals(_shares_df(vals), nav_price=1.6, accel_wan=5000.0)
    assert sig["flow_1d_wan"] < -1500
    assert sig["flow_eased"] is False      # 单日净赎回收窄不足千万级
    assert sig["flow_accel"] is False      # 未超 5000 万

    vals2 = [18.0e8] * 20 + [18.0e8, 17.5e8]  # 末日赎回 0.5 亿份 × 1.6 = 8000 万
    sig2 = M.share_flow_signals(_shares_df(vals2), nav_price=1.6, accel_wan=5000.0)
    assert sig2["flow_accel"] is True
    assert sig2["flow_eased"] is False


def test_share_flow_signals_accel_on_widening_5d_outflow():
    # 前 5 日小幅赎回（-1600万），近 5 日每日赎回 0.1 亿份（-1600万/日），近 5 日累计 -8000万，较前 5 日扩大 6400万
    base = 18.0e8
    vals = [base] * 15
    for _ in range(5):
        vals.append(vals[-1] - 0.02e8)
    for _ in range(5):
        vals.append(vals[-1] - 0.10e8)
    sig = M.share_flow_signals(_shares_df(vals), nav_price=1.6, accel_wan=5000.0)
    assert sig["flow_1d_wan"] == pytest.approx(-1600.0, abs=1.0)
    assert sig["flow_5d_wan"] == pytest.approx(-8000.0, abs=1.0)
    assert sig["flow_accel"] is True


def test_share_flow_signals_consecutive_inflow_eased():
    vals = [18.0e8] * 20 + [17.9e8, 17.95e8, 18.05e8]  # 最近2日连续净申购
    sig = M.share_flow_signals(_shares_df(vals), nav_price=1.6)
    assert sig["flow_eased"] is True
    assert sig["flow_accel"] is False


def test_share_flow_signals_ytd_and_missing_inputs():
    vals = [17.0e8] * 21 + [16.75731e8]
    sig = M.share_flow_signals(_shares_df(vals, ytd_base=38.76731e8), nav_price=1.5999)
    assert sig["share_latest"] == pytest.approx(16.75731e8, rel=1e-6)
    assert sig["share_ytd_chg_pct"] == pytest.approx(-56.77, abs=0.05)
    # 无净值不推断金额
    assert M.share_flow_signals(_shares_df(vals), nav_price=None)["sufficient"] is False
    # 无数据
    assert M.share_flow_signals(None, nav_price=1.6)["sufficient"] is False
    # 仅 1 日不足
    assert M.share_flow_signals(_shares_df([17.0e8]), nav_price=1.6)["sufficient"] is False


def _row(**overrides) -> dict:
    row = {
        "code": "513920", "name": "港股通央企红利ETF", "is_qdii": 0, "is_dividend": 1,
        "premium_rate": 0.26, "nav": 1.5999, "nav_ma20": 1.5583, "nav_ma20_slope_pct": 0.75,
        "flow_eased": 1, "flow_accel": 0, "flow_1d_wan": 0.0, "flow_5d_wan": -1200.0,
        "price": 1.604, "high_120d": 1.749, "volume_ratio_20d": 0.43, "rsi14": 68.4,
        "shares": 10000.0, "current_weight": 8.79, "target_weight": 8.0, "deviation": 0.79,
        "status_tag": "数据缺失", "market_value": 16040.0,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("premium_rate", 0.8, "溢价"),
    ("premium_rate", None, "缺失"),
    ("nav", 1.50, "未站上净值MA20"),
    ("nav_ma20_slope_pct", 1.5, "走平/平缓阈值"),
    ("flow_eased", 0, "资金流出未放缓"),
    ("flow_eased", None, "份额资金流数据缺失"),
])
def test_flow_buy_gate_blocks_any_missing_condition(field, value, keyword):
    ok, reason = R.flow_buy_gate_verdict(_row(**{field: value}))
    assert ok is False
    assert keyword in reason


def test_flow_buy_gate_all_pass():
    ok, reason = R.flow_buy_gate_verdict(_row())
    assert ok is True
    assert "买入三条件确认" in reason and "资金流出放缓" in reason


def test_flow_exit_verdict_high_stall_and_volume_override():
    # 接近 120 日前高且量比 <1.2 -> 前高滞涨减半
    row = _row(price=1.748, high_120d=1.749, volume_ratio_20d=0.8)
    act, reason = R.flow_exit_verdict(row)
    assert "减半" in act and "前高附近滞涨" in act
    assert "前高受阻" in reason
    # 放量突破 -> 前高条不触发；RSI/资金流均未触发 -> None
    assert R.flow_exit_verdict(_row(price=1.748, high_120d=1.749, volume_ratio_20d=1.5)) is None
    # 远离前高 -> 不触发
    assert R.flow_exit_verdict(_row(price=1.604, high_120d=1.749, volume_ratio_20d=0.8)) is None


def test_flow_exit_verdict_rsi_and_flow_accel():
    act, reason = R.flow_exit_verdict(_row(rsi14=72.5))
    assert "RSI14超买" in act and "> 70" in reason
    act2, reason2 = R.flow_exit_verdict(_row(flow_accel=1, flow_1d_wan=-6200.0))
    assert "资金流出加速" in act2 and "-6,200" in reason2
    # 无持仓不出场
    assert R.flow_exit_verdict(_row(rsi14=75.0, shares=0.0)) is None


def test_build_signals_flow_gate_and_exit_integration():
    # 低配且三条件达标 -> P2 补仓
    diag = pd.DataFrame([_row(current_weight=2.0, target_weight=8.0, deviation=-6.0, shares=3000.0)])
    sigs = R.build_signals(diag, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs[0]["priority"] == "P2" and "买入三条件确认" in sigs[0]["reason"]

    # 低配但资金流出未放缓 -> P4 暂停买入
    diag2 = pd.DataFrame([_row(current_weight=2.0, target_weight=8.0, deviation=-6.0,
                               shares=3000.0, flow_eased=0, flow_1d_wan=-3500.0)])
    sigs2 = R.build_signals(diag2, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs2[0]["priority"] == "P4" and "港股红利买卖点框架未满足" in sigs2[0]["action"]
    assert "资金流出未放缓" in sigs2[0]["reason"]

    # 持仓且 RSI14>70 -> P5 减仓（优先于替代锚 P4）
    diag3 = pd.DataFrame([_row(rsi14=71.2, deviation=0.79, current_weight=8.79, target_weight=8.0)])
    sigs3 = R.build_signals(diag3, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs3[0]["priority"] == "P5" and "RSI14超买" in sigs3[0]["action"]


def test_datasource_sse_shares_parsing_and_cache(monkeypatch):
    import etf_monitor.datasource as DS

    store: dict[str, pd.DataFrame] = {}
    monkeypatch.setattr(DS, "read_cache", lambda name: store.get(name))
    monkeypatch.setattr(DS, "write_cache", lambda df, name: store.__setitem__(name, df))
    calls: list[str] = []

    def fake_scale(date: str):
        calls.append(date)
        return pd.DataFrame({
            "基金代码": ["513920", "510300"],
            "统计日期": [f"{date[:4]}-{date[4:6]}-{date[6:]}"] * 2,
            "基金份额": [1.675731e9, 1.0e9],
        })

    monkeypatch.setattr(DS.ak, "fund_etf_scale_sse", fake_scale)
    ds = DS.DataSource()
    out = ds.fetch_sse_etf_shares("513920", lookback_days=5)
    assert out is not None and not out.empty
    assert set(out.columns) >= {"date", "shares"}
    assert (out["shares"] - 1.675731e9).abs().max() < 1.0
    n_first = len(calls)
    assert n_first > 0
    # 二次调用：已缓存日期不重复请求，增量结果去重且有序
    out2 = ds.fetch_sse_etf_shares("513920", lookback_days=5)
    assert len(out2) >= len(out)
    assert out2["date"].is_unique and out2["date"].is_monotonic_increasing
    assert len(calls) == len(set(calls))


def test_pipeline_injects_flow_fields_and_report_section(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments

    class FlowDS(FakeDS):
        def fetch_etf_list(self):
            df = super().fetch_etf_list()
            df.loc[df["code"] == "513920", ["price", "nav", "nav_date"]] = [1.60, 1.5999, DATA_DATE]
            return df

        def fetch_etf_hist(self, code):
            if code == "513920":
                n = 120
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                # 前 60 日高位 1.68，后 60 日窄幅震荡 1.595~1.605（MA20 走平、RSI≈50、前高 1.68 不触发）
                closes = [1.68] * 60 + [1.597 + (0.003 if i % 2 else -0.003) for i in range(60)]
                return pd.DataFrame({
                    "date": dates, "open": closes,
                    "high": [c * 1.002 for c in closes], "low": [c * 0.998 for c in closes],
                    "close": closes, "volume": [1_000_000.0] * n,
                })
            return super().fetch_etf_hist(code)

        def fetch_etf_nav_hist(self, code):
            if code == "513920":
                h = self.fetch_etf_hist(code)
                return pd.DataFrame({"date": h["date"], "nav": h["close"],
                                     "growth": h["close"].pct_change().fillna(0.0)})
            return super().fetch_etf_nav_hist(code)

        def fetch_sse_etf_shares(self, code, lookback_days=25):
            if code != "513920":
                return None
            vals = [17.0e8] * 23 + [16.75731e8, 16.75731e8]
            dates = list(pd.bdate_range(end="2026-12-25", periods=len(vals)))
            rows = [{"date": pd.Timestamp("2025-12-31"), "shares": 38.76731e8}]
            rows += [{"date": d, "shares": v} for d, v in zip(dates, vals)]
            return pd.DataFrame(rows)

    monkeypatch.setattr(PL, "DataSource", lambda: FlowDS())
    inst = _instruments()
    inst.loc[inst["code"] == "513920", "target_weight"] = 30.0  # 低配，触发 P2 判断
    res = PL.run_refresh(["159513", "159866", "513920", "510500"], inst, _holdings(),
                         100000.0, 50000.0, refreshed_on="2026-12-28")
    d = res.diag.set_index("code")
    r = d.loc["513920"]
    assert r["flow_date"] == "2026-12-25"
    assert r["flow_1d_wan"] == pytest.approx(0.0)
    assert r["share_ytd_chg_pct"] == pytest.approx(-56.77, abs=0.05)
    assert int(r["flow_eased"]) == 1
    assert int(r["flow_accel"]) == 0
    assert r["high_120d"] == pytest.approx(1.68)
    # 规模改用上交所日频份额口径：16.757亿份 × 1.5999 ≈ 26.81 亿
    assert r["fund_scale"] == pytest.approx(26.81, abs=0.05)
    notes = str(r["notes"])
    assert "份额资金流" in notes and "买点待" in notes and "卖点盯" in notes
    sig = [s for s in res.signals if s["code"] == "513920"][0]
    assert sig["priority"] == "P2" and "买入三条件确认" in sig["reason"]

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 100000.0, 50000.0)
    assert "### 6.4 港股红利 ETF 买卖点框架" in md
    assert "③资金流出放缓" in md and "②RSI>70" in md and "④" not in md
