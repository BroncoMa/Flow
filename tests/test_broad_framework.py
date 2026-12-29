"""510500 中证500（宽基）买卖点框架单测：资金流 + 估值约束 + 净值技术位（全离线）。"""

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


def test_prior_low_excludes_latest_bar():
    s = pd.Series([10.0, 9.5, 9.0, 9.8, 8.5], index=pd.bdate_range("2026-12-21", periods=5))
    # 近 3 日最低（不含最新一日 8.5）= min(9.0, 9.8) = 9.0
    assert M.prior_low(s, 3) == pytest.approx(9.0)
    assert M.low_value(s, 3) == pytest.approx(8.5)
    assert M.prior_low(s, 5) is None          # 数据不足（需要 6 个观测）
    assert M.prior_low(None, 3) is None


def test_share_flow_signals_scaled_thresholds():
    bf = RC.BROAD_FLOW_FRAMEWORK
    # 前 20 日持平，最后 5 日每日净赎回 0.2 亿份 × 6.36 ≈ 1.27 亿元
    vals = [148.0e8] * 20 + [148.0e8 - 0.2e8 * i for i in range(1, 6)]
    sig = M.share_flow_signals(
        _shares_df(vals), nav_price=6.36,
        ease_wan=bf["flow_ease_wan"], accel_wan=bf["flow_accel_wan"],
        short_window=bf["flow_short_window"], long_window=bf["flow_long_window"],
    )
    assert sig["sufficient"] is True
    assert sig["flow_1d_wan"] == pytest.approx(-12720.0, abs=50.0)
    assert sig["flow_eased"] is False          # 单日净赎回 1.27 亿 > 1 亿，未收窄
    assert sig["flow_accel"] is True           # 近5日净流出较前5日扩大 6.36 亿 ≥ 5 亿
    # 单日净赎回 ≤1 亿元即视为流出放缓（宽基阈值放大到亿元量级）
    vals2 = [148.0e8] * 24 + [148.0e8 - 0.1e8]  # 末日赎回 0.1 亿份 × 6.36 ≈ 6360 万元
    sig2 = M.share_flow_signals(
        _shares_df(vals2), nav_price=6.36,
        ease_wan=bf["flow_ease_wan"], accel_wan=bf["flow_accel_wan"],
        short_window=bf["flow_short_window"], long_window=bf["flow_long_window"],
    )
    assert sig2["flow_eased"] is True
    assert sig2["flow_accel"] is False


def _row(**overrides) -> dict:
    row = {
        "code": "510500", "name": "中证500ETF南方",
        "flow_eased": 1, "flow_accel": 0, "flow_1d_wan": 3000.0, "flow_5d_wan": -2000.0,
        "nav": 6.36, "nav_ma20": 6.20, "nav_ma20_slope_pct": 0.5, "nav_low_20d": 6.10,
        "pe_pct": 35.0, "price": 6.365, "ma50": 6.60, "volume_ratio_20d": 0.9,
        "shares": 3300.0, "current_weight": 11.5, "target_weight": 12.0, "deviation": -0.5,
        "status_tag": "合理", "market_value": 21000.0,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("flow_eased", 0, "资金流出未放缓"),
    ("flow_eased", None, "份额资金流数据缺失"),
    ("nav", 6.10, "未站稳净值MA20"),
    ("nav_ma20_slope_pct", -0.8, "仍在下行"),
    ("nav", 6.50, "仍在下探"),          # 需同时抬高 nav_ma20，见下方单独用例
    ("pe_pct", 45.0, "估值偏高"),
    ("pe_pct", None, "PE分位数据缺失"),
    ("nav_low_20d", None, "近期低点数据缺失"),
])
def test_broad_buy_gate_blocks_any_missing_condition(field, value, keyword):
    kwargs = {field: value}
    if field == "nav" and value == 6.50:
        kwargs.update({"nav_ma20": 6.20, "nav_low_20d": 6.50, "nav_ma20_slope_pct": 0.5})
    ok, reason = R.broad_buy_gate_verdict(_row(**kwargs))
    assert ok is False
    assert keyword in reason


def test_broad_buy_gate_all_pass():
    ok, reason = R.broad_buy_gate_verdict(_row())
    assert ok is True
    assert "买入三条件确认" in reason and "资金流出放缓" in reason and "PE分位" in reason


def test_broad_exit_resistance_band_and_volume_override():
    # 价格落在 MA50 ±1.5% 且量比 <1.2 -> 反弹至密集成交区受阻，减半
    act, reason = R.broad_exit_verdict(_row(price=6.50, ma50=6.5078, volume_ratio_20d=0.6))
    assert "减半" in act and "密集成交区受阻" in act
    assert "未放量突破" in reason
    # 放量突破（量比 ≥1.2）-> 不触发该条，其余条件也未触发 -> None
    assert R.broad_exit_verdict(_row(price=6.50, ma50=6.5078, volume_ratio_20d=1.35)) is None
    # 远离 MA50 阻力区 -> 不触发
    assert R.broad_exit_verdict(_row(price=6.365, ma50=6.5078, volume_ratio_20d=0.5)) is None


def test_broad_exit_flow_accel_and_breakdown():
    act, reason = R.broad_exit_verdict(_row(flow_accel=1, flow_1d_wan=-42737.0, flow_5d_wan=-156448.0))
    assert "减半" in act and "资金流出加速" in act
    assert "-42,737" in reason
    # 净值跌破近20日前低 -> 减半
    act2, reason2 = R.broad_exit_verdict(_row(nav=6.30, nav_low_20d=6.40))
    assert "减半" in act2 and "跌破近期低点" in act2 and "6.4000" in reason2
    # 净值刚好等于前低（未跌破）不触发
    assert R.broad_exit_verdict(_row(nav=6.40, nav_low_20d=6.40)) is None
    # 无持仓不出场
    assert R.broad_exit_verdict(_row(flow_accel=1, shares=0.0)) is None


def test_build_signals_broad_gate_and_exit_integration():
    # 低配且三条件达标 -> P2 补仓
    diag = pd.DataFrame([_row(current_weight=4.0, target_weight=12.0, deviation=-8.0, shares=3300.0)])
    sigs = R.build_signals(diag, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs[0]["priority"] == "P2" and "买入三条件确认" in sigs[0]["reason"]

    # 低配但资金流出未放缓 -> P4 暂停买入（宽基框架）
    diag2 = pd.DataFrame([_row(current_weight=4.0, target_weight=12.0, deviation=-8.0,
                               shares=3300.0, flow_eased=0, flow_1d_wan=-42737.0)])
    sigs2 = R.build_signals(diag2, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs2[0]["priority"] == "P4" and "宽基买卖点框架未满足" in sigs2[0]["action"]
    assert "资金流出未放缓" in sigs2[0]["reason"]

    # 持仓且资金流出加速 -> P5 减半（3300 -> 1600 份）
    diag3 = pd.DataFrame([_row(flow_accel=1)])
    sigs3 = R.build_signals(diag3, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs3[0]["priority"] == "P5" and "资金流出加速" in sigs3[0]["action"]
    assert sigs3[0]["suggested_shares"] == 1600

    # 持仓且价格在 MA50 阻力区未放量 -> P5 减半
    diag4 = pd.DataFrame([_row(price=6.50, ma50=6.5078, volume_ratio_20d=0.6)])
    sigs4 = R.build_signals(diag4, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert sigs4[0]["priority"] == "P5" and "密集成交区受阻" in sigs4[0]["action"]


def test_pipeline_injects_broad_fields_and_report_section(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments

    class BroadDS(FakeDS):
        def fetch_etf_hist(self, code):
            if code == "510500":
                n = 120
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                # 前 60 日 6.90，后 60 日线性下行到 6.365（MA50≈6.51，现价远离阻力区；净值 6.36 < 前低 6.40）
                closes = [6.90] * 60 + [6.70 - (6.70 - 6.365) * i / 59.0 for i in range(60)]
                return pd.DataFrame({
                    "date": dates, "open": closes,
                    "high": [c * 1.002 for c in closes], "low": [c * 0.998 for c in closes],
                    "close": closes, "volume": [1_000_000.0] * n,
                })
            return super().fetch_etf_hist(code)

        def fetch_etf_nav_hist(self, code):
            if code == "510500":
                h = self.fetch_etf_hist(code)
                return pd.DataFrame({"date": h["date"], "nav": h["close"],
                                     "growth": h["close"].pct_change().fillna(0.0)})
            return super().fetch_etf_nav_hist(code)

        def fetch_sse_etf_shares(self, code, lookback_days=25):
            if code != "510500":
                return None
            vals = [148.0e8] * 20 + [148.0e8 - 0.2e8 * i for i in range(1, 6)]
            dates = list(pd.bdate_range(end="2026-12-25", periods=len(vals)))
            rows = [{"date": pd.Timestamp("2025-12-31"), "shares": 190.645686e8}]
            rows += [{"date": d, "shares": v} for d, v in zip(dates, vals)]
            return pd.DataFrame(rows)

    monkeypatch.setattr(PL, "DataSource", lambda: BroadDS())
    inst = _instruments()
    res = PL.run_refresh(["159513", "159866", "513920", "510500"], inst, _holdings(),
                         100000.0, 50000.0, refreshed_on="2026-12-28")
    d = res.diag.set_index("code")
    r = d.loc["510500"]
    assert r["flow_date"] == "2026-12-25"
    assert int(r["flow_eased"]) == 0
    assert int(r["flow_accel"]) == 1
    assert r["nav_low_20d"] is not None and r["nav_low_20d"] > 6.365  # 前低不含最新一日
    assert r["fund_scale"] == pytest.approx(147.0e8 * float(r["nav"]) / 1e8, rel=0.01)
    notes = str(r["notes"])
    assert "份额资金流" in notes and "宽基买点待" in notes and "卖点盯" in notes
    assert "宽基ETF折溢价" in notes
    sig = [s for s in res.signals if s["code"] == "510500"][0]
    assert sig["priority"] == "P5" and "资金流出加速" in sig["action"]

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 100000.0, 50000.0)
    assert "### 6.6 宽基 ETF 买卖点框架" in md
    assert "③PE<40%" in md and "②流出加速" in md and "③跌破前低" in md
