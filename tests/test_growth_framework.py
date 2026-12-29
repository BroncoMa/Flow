"""159915 创业板（成长宽基）买卖点框架单测：深交所份额资金流 + 超卖修复 + MA20 阻力（全离线）。"""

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


def test_share_flow_signals_szse_ytd_and_streak():
    gf = RC.GROWTH_FRAMEWORK
    # 前 20 日持平，随后 2 日净申购，最后 3 日连续净赎回
    vals = [640.0e8] * 20 + [643.0e8, 645.0e8, 644.0e8, 643.0e8, 642.0e8]
    sig = M.share_flow_signals(
        _shares_df(vals, ytd_base=310.0e8), nav_price=2.2048,
        ease_wan=0.0, accel_wan=gf["flow_redeem_1d_wan"],
        short_window=gf["flow_short_window"], long_window=gf["flow_long_window"],
    )
    assert sig["sufficient"] is True
    assert sig["outflow_streak_days"] == 3
    assert sig["inflow_streak_days"] == 0
    assert sig["flow_5d_wan"] == pytest.approx(2.0e8 * 2.2048 / 1e4, abs=50.0)
    assert sig["flow_20d_wan"] == pytest.approx(2.0e8 * 2.2048 / 1e4, abs=50.0)
    # 年内份额变化以 2025-12-31 基准行计算
    assert sig["share_ytd_chg_pct"] == pytest.approx((642.0 / 310.0 - 1.0) * 100.0, abs=0.01)


def _row(**overrides) -> dict:
    row = {
        "code": "159915", "name": "创业板ETF易方达",
        "flow_1d_wan": 323900.0, "flow_5d_wan": 414900.0, "flow_20d_wan": 1633500.0,
        "flow_inflow_streak": 1, "flow_outflow_streak": 0,
        "nav": 2.30, "nav_ma20": 2.25, "nav_ma20_slope_pct": 0.12,
        "rsi14": 45.0, "rsi14_prev": 38.0, "rsi14_recent_min": 35.83, "rsi14_fade": 0,
        "pe_pct": 49.2,
        "price": 2.30, "volume_ratio_20d": 0.84,
        "shares": 3300.0, "current_weight": 8.0, "target_weight": 8.0, "deviation": 0.0,
        "status_tag": "合理", "market_value": 7592.0, "pnl_pct": -19.6,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("flow_5d_wan", None, "份额资金流数据缺失"),
    ("flow_20d_wan", -5000.0, "资金净流入未持续"),
    ("flow_5d_wan", -1.0, "资金净流入未持续"),
    ("rsi14", 35.83, "仍处超卖区"),
    ("rsi14", 44.0, "未回升"),           # 前值 45.0 > 当前，未回升
    ("rsi14_recent_min", 42.0, "未进入超卖区"),
    ("rsi14", None, "RSI14 数据缺失"),
    ("nav", 2.20, "未站上净值MA20"),
    ("nav_ma20_slope_pct", -0.19, "均线仍在下行"),
    ("pe_pct", 72.0, "估值偏高"),
])
def test_growth_buy_gate_blocks_any_missing_condition(field, value, keyword):
    kwargs = {field: value}
    if field == "rsi14" and value == 44.0:
        kwargs.update({"rsi14_prev": 45.0})
    ok, reason = R.growth_buy_gate_verdict(_row(**kwargs))
    assert ok is False
    assert keyword in reason


def test_growth_buy_gate_all_pass():
    ok, reason = R.growth_buy_gate_verdict(_row())
    assert ok is True
    assert "买入三条件确认" in reason and "资金净流入持续" in reason
    assert "RSI14 45.0" in reason and "估值高位否决未触发" in reason
    # PE 缺失：不启用估值否决，但三条件满足仍放行
    ok2, reason2 = R.growth_buy_gate_verdict(_row(pe_pct=None))
    assert ok2 is True and "估值高位否决未启用" in reason2


def test_growth_exit_ma20_resistance_and_volume_override():
    # 价格进入净值MA20 ±1.5% 且量比 <1.2 -> 反弹受阻，减半
    act, reason = R.growth_exit_verdict(_row(price=2.26, nav_ma20=2.25, volume_ratio_20d=0.5))
    assert "减半" in act and "MA20阻力" in act
    assert "未放量突破" in reason
    # 放量突破（量比 ≥1.2）-> 不触发，其余条件也没触发 -> None
    assert R.growth_exit_verdict(_row(price=2.26, nav_ma20=2.25, volume_ratio_20d=1.3)) is None
    # 现价 2.206 距 MA20 2.363 约 -6.6%，远离阻力区 -> 不触发
    assert R.growth_exit_verdict(_row(price=2.206, nav_ma20=2.363)) is None


def test_growth_exit_rsi_fade_and_flow_reversal():
    # RSI 回升至 50~60 后拐头向下（跌破 50）-> 减半
    act, reason = R.growth_exit_verdict(_row(rsi14_fade=1, rsi14=47.5, rsi14_prev=51.2))
    assert "减半" in act and "RSI冲高后拐头向下" in act
    assert "现回落至 47.5" in reason and "跌破 50" in reason
    # 连续 3 日净赎回 -> 减半
    act2, reason2 = R.growth_exit_verdict(_row(flow_outflow_streak=3))
    assert "减半" in act2 and "资金净流入趋势逆转" in act2
    assert "连续 3 个交易日净赎回" in reason2
    # 单日净赎回 25 亿 (>20 亿) -> 减半
    act3, reason3 = R.growth_exit_verdict(_row(flow_outflow_streak=2, flow_1d_wan=-250000.0))
    assert "减半" in act3 and "25.00 亿元" in reason3
    # 连续净赎回仅 2 日且单日 1.37 亿，未达阈值 -> None
    assert R.growth_exit_verdict(_row(flow_outflow_streak=2, flow_1d_wan=-136800.0)) is None
    # 无持仓不给出场
    assert R.growth_exit_verdict(_row(flow_outflow_streak=3, shares=0.0)) is None


def test_build_signals_growth_gate_and_exit_integration():
    # 低配且三条件达标 -> P2 补仓
    diag = pd.DataFrame([_row(current_weight=2.0, target_weight=8.0, deviation=-6.0)])
    sigs = R.build_signals(diag, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs[0]["priority"] == "P2" and "买入三条件确认" in sigs[0]["reason"]

    # 低配但净值未站上 MA20 -> P4 暂停买入（成长宽基框架）
    diag2 = pd.DataFrame([_row(current_weight=2.0, target_weight=8.0, deviation=-6.0,
                               nav=2.2048, nav_ma20=2.363, nav_ma20_slope_pct=-0.19)])
    sigs2 = R.build_signals(diag2, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs2[0]["priority"] == "P4" and "成长宽基买卖点框架未满足" in sigs2[0]["action"]
    assert "未站上净值MA20" in sigs2[0]["reason"]

    # 持仓且连续 3 日净赎回 -> P5 减半（3300 -> 1600 份）
    diag3 = pd.DataFrame([_row(flow_outflow_streak=3)])
    sigs3 = R.build_signals(diag3, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs3[0]["priority"] == "P5" and "资金净流入趋势逆转" in sigs3[0]["action"]
    assert sigs3[0]["suggested_shares"] == 1600

    # 持仓且价格处于 MA20 阻力区未放量 -> P5 减半
    diag4 = pd.DataFrame([_row(price=2.26, nav_ma20=2.25, volume_ratio_20d=0.5)])
    sigs4 = R.build_signals(diag4, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs4[0]["priority"] == "P5" and "MA20阻力" in sigs4[0]["action"]

    # 持仓且 RSI 50~60 后拐头 -> P5 减半
    diag5 = pd.DataFrame([_row(rsi14_fade=1)])
    sigs5 = R.build_signals(diag5, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs5[0]["priority"] == "P5" and "RSI冲高后拐头向下" in sigs5[0]["action"]


def test_fetch_szse_etf_shares_windows_and_cache(monkeypatch, tmp_db):
    """深交所日频份额按 ≤30 天窗口分段抓取（避免 xlsx 截断）+ 上年末基准 + 6h 缓存。"""
    from etf_monitor import config as C
    from etf_monitor.datasource import DataSource

    calls: list[tuple[str, str]] = []

    def fake(start_date, end_date, symbol="ETF"):
        calls.append((start_date, end_date))
        s = pd.Timestamp(start_date)
        e = pd.Timestamp(end_date)
        assert (e - s).days <= 31, "单次窗口超过 31 天，可能触发 xlsx 行数截断"
        days = pd.bdate_range(start=s, end=e)
        shares = [300.0e8 + i * 1.0e8 for i in range(len(days))]
        return pd.DataFrame({
            "日期": [d.date() for d in days],
            "基金代码": ["159915"] * len(days),
            "基金简称": ["创业板ETF易方达"] * len(days),
            "基金份额": shares,
        })

    monkeypatch.setattr("etf_monitor.datasource.ak.fund_scale_daily_szse", fake)
    ds = DataSource()
    df = ds.fetch_szse_etf_shares("159915", lookback_days=25)
    assert df is not None and not df.empty
    assert df["date"].is_monotonic_increasing
    assert (df["date"].dt.year == 2025).any(), "应包含上年末基准行"
    assert len(calls) >= 3  # 上年末 + 至少 2 个近端窗口
    assert (C.CACHE_DIR / "szse_shares_159915.parquet").exists()
    # 6h 内再次调用命中缓存，不再请求接口
    n = len(calls)
    df2 = ds.fetch_szse_etf_shares("159915", lookback_days=25)
    assert len(calls) == n and len(df2) == len(df)


def test_pipeline_injects_growth_fields_and_report_section(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments

    class GrowthDS(FakeDS):
        def fetch_etf_list(self):
            base = super().fetch_etf_list()
            extra = pd.DataFrame([("159915", "创业板ETF易方达", "股票型", 2.206, 2.2048, DATA_DATE)],
                                 columns=base.columns)
            return pd.concat([base, extra], ignore_index=True)

        def fetch_etf_hist(self, code):
            if code == "159915":
                n = 120
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                # 前 60 日 2.60，后 60 日线性下行到 2.206：现价 < MA20、均线下行、RSI 超卖
                closes = [2.60] * 60 + [2.55 - (2.55 - 2.206) * i / 59.0 for i in range(60)]
                return pd.DataFrame({
                    "date": dates, "open": closes,
                    "high": [c * 1.002 for c in closes], "low": [c * 0.998 for c in closes],
                    "close": closes, "volume": [1_000_000.0] * n,
                })
            return super().fetch_etf_hist(code)

        def fetch_etf_nav_hist(self, code):
            if code == "159915":
                h = self.fetch_etf_hist(code)
                return pd.DataFrame({"date": h["date"], "nav": h["close"],
                                     "growth": h["close"].pct_change().fillna(0.0)})
            return super().fetch_etf_nav_hist(code)

        def fetch_szse_etf_shares(self, code, lookback_days=25):
            if code != "159915":
                return None
            # 20 日持平后 2 日净申购、最后 3 日连续净赎回：近5/20日仍净流入，但触发卖③
            vals = [630.0e8] * 20 + [632.0e8, 634.0e8, 633.0e8, 632.0e8, 631.0e8]
            dates = list(pd.bdate_range(end=DATA_DATE, periods=len(vals)))
            rows = [{"date": pd.Timestamp("2025-12-31"), "shares": 315.0e8}]
            rows += [{"date": d, "shares": v} for d, v in zip(dates, vals)]
            return pd.DataFrame(rows)

    inst = _instruments()
    inst = pd.concat([inst, pd.DataFrame([{
        "code": "159915", "name": "创业板ETF易方达", "type": "unclassified",
        "target_weight": 8.0, "index_code": "399006",
        "is_dividend": 0, "is_qdii": 0, "is_bond": 0, "is_commodity": 0,
        "dividend_yield_override": None, "grid_up_pct": None, "grid_down_pct": None,
        "pool_type": "core",
    }])], ignore_index=True)
    hold = pd.concat([_holdings(), pd.DataFrame([{
        "code": "159915", "shares": 3300.0, "cost_price": 2.863,
    }])], ignore_index=True)

    monkeypatch.setattr(PL, "DataSource", lambda: GrowthDS())
    # total_assets=200000 -> 159915 仓位约 3.6%，偏离 -4.4pp（不触发 P3），走框架 P5
    res = PL.run_refresh(["159915"], inst, hold, 200000.0, 50000.0, refreshed_on="2026-12-28")
    r = res.diag.set_index("code").loc["159915"]
    assert r["flow_date"] == DATA_DATE
    assert float(r["flow_20d_wan"]) > 0
    assert int(r["flow_outflow_streak"]) == 3
    assert r["rsi14_recent_min"] is not None and r["rsi14_prev"] is not None
    assert r["fund_scale"] == pytest.approx(631.0e8 * float(r["nav"]) / 1e8, rel=0.01)
    notes = str(r["notes"])
    assert "深交所日频" in notes and "成长宽基买点待" in notes and "卖点盯" in notes
    assert "成长宽基ETF折溢价" in notes
    sig = [s for s in res.signals if s["code"] == "159915"][0]
    assert sig["priority"] == "P5" and "资金净流入趋势逆转" in sig["action"]
    assert sig["suggested_shares"] == 1600

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 200000.0, 50000.0)
    assert "### 6.9 成长宽基 ETF 买卖点框架" in md
    assert "①净流入持续" in md and "②超卖回升≥40" in md and "③站稳MA20且走平" in md
    assert "①MA20阻力滞涨" in md and "②50~60后拐头" in md and "③净流入逆转" in md
    assert "深交所日频披露" in md
