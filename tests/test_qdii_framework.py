"""跨境 ETF 分层溢价与技术确认框架单测（rules_config.QDII_PREMIUM_FRAMEWORK / TECH_CONFIRM）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import config as C
from etf_monitor import metrics as M
from etf_monitor import rules as R
from etf_monitor import rules_config as RC
from etf_monitor import storage as S
from tests.conftest import CASH, TOTAL_ASSETS


def _row(**kw):
    base = {
        "code": "159866", "name": "日经ETF工银", "price": 1.508, "nav": 1.4789,
        "shares": 4000.0, "market_value": 6032.0, "current_weight": 3.31,
        "target_weight": 10.0, "deviation": -6.69, "status_tag": "合理",
        "is_qdii": 1, "is_dividend": 0, "is_bond": 0, "is_commodity": 0,
        "premium_rate": 0.40, "premium_q20_1y": 1.13, "premium_rank_1y": 10.0,
        "nav_ma20": 1.4635, "nav_ma20_slope_pct": 0.20, "rsi14": 55.0,
        "rsi14_rebound": 1, "ma50": 1.532, "low_60d": 1.424,
        "avg_amount_20d": 2.56, "stop_loss": 0, "stop_soft": 0, "tags": [],
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# 1) 指标纯函数
# ---------------------------------------------------------------------------
def test_ma_value_slope_and_low_value():
    s = pd.Series([1.0] * 20 + [1.0] * 5)
    assert M.ma_value(s, 20) == pytest.approx(1.0)
    assert M.ma_slope_pct(s, 20, 5) == pytest.approx(0.0)
    rising = pd.Series([1.0 + 0.01 * i for i in range(30)])
    assert M.ma_slope_pct(rising, 20, 5) > 0
    assert M.low_value(rising, 60) is None  # 数据不足
    assert M.low_value(rising, 20) == pytest.approx(1.1)
    assert M.ma_value(pd.Series([1.0] * 5), 20) is None


def test_rsi_series_matches_rsi_and_oversold_rebound():
    down_up = pd.Series([2.0 - 0.01 * i for i in range(30)] +
                        [1.71 + 0.02 * i for i in range(40)])
    assert M.rsi_series(down_up, 14).dropna().iloc[-1] == pytest.approx(M.rsi(down_up, 14))
    assert M.oversold_rebound(down_up) is True
    monotonic_up = pd.Series([1.0 + 0.01 * i for i in range(100)])
    assert M.oversold_rebound(monotonic_up) is False
    assert M.oversold_rebound(pd.Series([1.0] * 10)) is None


def test_premium_series_ffill_and_percentiles():
    dates = pd.date_range("2026-01-01", periods=4)
    px = pd.Series([1.0, 1.02, 1.04, 1.06], index=dates)
    nav = pd.Series([1.0, 1.02], index=dates[[0, 2]])  # d2/d4 净值滞后，沿前值
    prem = M.premium_series(px, nav)
    assert prem.iloc[1] == pytest.approx(2.0)  # 1.02 / 1.00 - 1
    assert prem.iloc[3] == pytest.approx(3.92, abs=0.02)  # 1.06 / 1.02 - 1
    vals = pd.Series([1.0 + 0.1 * i for i in range(30)])
    assert M.percentile_value(vals, 20, 250) == pytest.approx(vals.quantile(0.2))
    assert M.percentile_rank(vals, 250) == pytest.approx(100.0)
    assert M.percentile_value(vals, 20, 250) is not None
    assert M.percentile_value(pd.Series([1.0, 2.0]), 20, 250) is None


# ---------------------------------------------------------------------------
# 2) 分层买入门禁（溢价 + 净值MA20 + RSI14，缺一不可）
# ---------------------------------------------------------------------------
def test_buy_gate_all_three_conditions():
    ok, why = R.qdii_buy_gate_verdict(_row())
    assert ok and "分层买入确认" in why

    # 溢价超过 min(1.0%, Q20)
    ok, why = R.qdii_buy_gate_verdict(_row(premium_rate=1.97, premium_q20_1y=1.13))
    assert not ok and "分层买入门槛" in why
    # 净值未站上 MA20
    ok, why = R.qdii_buy_gate_verdict(_row(nav=1.45, nav_ma20=1.4635))
    assert not ok and "未站上净值MA20" in why
    # MA20 未走平（斜率 > 0.5%）
    ok, why = R.qdii_buy_gate_verdict(_row(nav_ma20_slope_pct=1.113))
    assert not ok and "未走平" in why
    # RSI14 未完成超卖回升
    ok, why = R.qdii_buy_gate_verdict(_row(rsi14_rebound=0))
    assert not ok and "RSI14" in why
    # 任一数据缺失 -> 不推断、禁止买入
    ok, why = R.qdii_buy_gate_verdict(_row(rsi14_rebound=None))
    assert not ok and "数据缺失" in why


def test_buy_gate_fallback_without_quantile():
    ok, why = R.qdii_buy_gate_verdict(_row(premium_rate=1.5, premium_q20_1y=None))
    assert ok and "兼容闸门" in why
    ok, why = R.qdii_buy_gate_verdict(_row(premium_rate=12.5, premium_q20_1y=None))
    assert not ok


def test_buy_gate_real_159866_blocked_by_premium_and_slope():
    nav = S.read_cache("nav_hist_159866")
    px = S.read_cache("etf_hist_159866")
    if nav is None or px is None:
        pytest.skip("本地无 159866 缓存")
    nav_s = pd.Series(pd.to_numeric(nav["nav"]).values,
                      index=pd.to_datetime(nav["date"])).dropna().sort_index()
    px_s = pd.to_numeric(px.set_index("date")["close"]).astype(float)
    ps = M.premium_series(px_s, nav_s)
    row = _row(
        nav=float(nav_s.iloc[-1]),
        premium_rate=round(float(ps.iloc[-1]), 2),
        premium_q20_1y=M.percentile_value(ps, 20, 250),
        premium_rank_1y=M.percentile_rank(ps, 250),
        nav_ma20=M.ma_value(nav_s, 20),
        nav_ma20_slope_pct=M.ma_slope_pct(nav_s, 20, 5),
        rsi14_rebound=1,
    )
    ok, why = R.qdii_buy_gate_verdict(row)
    assert not ok and ("分层买入门槛" in why or "未走平" in why)


# ---------------------------------------------------------------------------
# 3) 卖出 / 减仓判定（触发任一即执行）
# ---------------------------------------------------------------------------
def test_exit_verdict_clear_and_trim_by_premium_rank():
    r = R.qdii_exit_verdict(_row(premium_rate=16.34, premium_rank_1y=98.0))
    assert r is not None and "清仓/换平价同类" in r[0]
    r = R.qdii_exit_verdict(_row(premium_rate=3.20, premium_rank_1y=82.0))
    assert r is not None and "减半" in r[0]
    r = R.qdii_exit_verdict(_row(premium_rate=1.97, premium_rank_1y=39.2))
    assert r is None  # 159866 当前不触发


def test_exit_verdict_ma50_resistance_and_low_break():
    r = R.qdii_exit_verdict(_row(price=1.530, ma50=1.532, premium_rate=2.50, premium_rank_1y=50.0))
    assert r is not None and "MA50阻力" in r[0]
    r = R.qdii_exit_verdict(_row(price=1.390, ma50=1.532, low_60d=1.404,
                                 premium_rate=1.0, premium_rank_1y=20.0))
    assert r is not None and "跌破近60日低点" in r[0]


def test_exit_verdict_ignores_non_qdii_or_no_holding():
    assert R.qdii_exit_verdict(_row(is_qdii=0, premium_rate=16.34, premium_rank_1y=99.0)) is None
    assert R.qdii_exit_verdict(_row(shares=0.0, premium_rate=16.34, premium_rank_1y=99.0)) is None


# ---------------------------------------------------------------------------
# 4) build_signals 集成
# ---------------------------------------------------------------------------
def test_build_signals_p5_premium_trim_half_shares():
    d = pd.DataFrame([_row(premium_rate=3.20, premium_rank_1y=82.0)])
    sigs = {s["code"]: s for s in R.build_signals(d, CASH, TOTAL_ASSETS, True, True)}
    s = sigs["159866"]
    assert s["priority"] == "P5"
    assert "减半" in s["action"]
    assert s["suggested_shares"] == 2000
    assert s["suggested_amount"] == pytest.approx(3016.0)


def test_build_signals_p2_buy_requires_all_layers():
    good = pd.DataFrame([_row(premium_rate=0.40, premium_q20_1y=1.13,
                              nav_ma20_slope_pct=0.20, rsi14_rebound=1)])
    sigs = {s["code"]: s for s in R.build_signals(good, 20000.0, TOTAL_ASSETS, True, True,
                                                  rebalance_window=True)}
    assert sigs["159866"]["priority"] == "P2"
    assert "分层买入确认" in sigs["159866"]["reason"]
    assert sigs["159866"].get("plan_batches") == 3

    bad = good.copy()
    bad.at[0, "nav_ma20_slope_pct"] = 1.113
    sigs2 = {s["code"]: s for s in R.build_signals(bad, 20000.0, TOTAL_ASSETS, True, True,
                                                   rebalance_window=True)}
    assert sigs2["159866"]["priority"] != "P2"


def test_build_signals_p5_premium_exit_precedes_anchor_p4_pause():
    d = pd.DataFrame([_row(
        premium_rate=16.21, premium_rank_1y=98.0,
        anchor_name="QDII溢价率（主锚）", anchor_priority="P4",
        anchor_action="暂停买入", anchor_reason="溢价16.21%→放弃",
    )])
    sigs = {s["code"]: s for s in R.build_signals(d, CASH, TOTAL_ASSETS, True, True)}
    s = sigs["159866"]
    assert s["priority"] == "P5"
    assert "清仓/换平价同类" in s["action"]
    assert "近1年 98.0% 分位" in s["reason"]


def test_build_signals_anchor_p3_buy_blocked_by_layer_gate():
    d = pd.DataFrame([_row(
        premium_rate=1.97, premium_q20_1y=1.13, premium_rank_1y=39.2,
        nav_ma20_slope_pct=1.113,
        anchor_name="QDII溢价率（主锚）", anchor_priority="P3",
        anchor_action="分批买入", anchor_reason="溢价1.97%→理想买入区",
    )])
    sigs = {s["code"]: s for s in R.build_signals(d, CASH, TOTAL_ASSETS, True, True)}
    s = sigs["159866"]
    assert s["priority"] == "P4"
    assert "QDII分层闸门" in s["action"]


def test_premium_exit_batch_action_type():
    s = {"code": "159513", "priority": "P5", "action": "建议清仓/换平价同类（高溢价回归）",
         "reason": "溢价率 16.21% 处于近1年 98.0% 分位"}
    assert S.signal_action_type(s) == "P5溢价减仓"
    s2 = {"code": "515070", "priority": "P5", "action": "止盈减半（重复+盈利止盈）", "reason": "浮盈 >20%"}
    assert S.signal_action_type(s2) == "P5止盈"


def test_storage_roundtrip_new_fields(tmp_db):
    d = pd.DataFrame([_row()])
    S.save_snapshot("2026-12-28", d)
    out = S.load_snapshot("2026-12-28")
    for col in ("rsi14", "rsi14_rebound", "nav_ma20", "nav_ma20_slope_pct",
                "ma50", "low_60d", "premium_q20_1y", "premium_rank_1y"):
        assert col in out.columns
    assert out.at[0, "premium_q20_1y"] == pytest.approx(1.13)
    assert all(c in C.DIAG_COLUMNS for c in out.columns if c in
               ("rsi14", "rsi14_rebound", "nav_ma20", "nav_ma20_slope_pct",
                "ma50", "low_60d", "premium_q20_1y", "premium_rank_1y"))
