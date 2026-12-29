"""回测框架测试：无前视偏差、费用扣减、指标口径、参数敏感性扫描。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_monitor import backtest as B


def _panel(n: int = 320, codes=("510500", "511360", "159915")) -> pd.DataFrame:
    idx = pd.bdate_range("2025-01-01", periods=n)
    data = {}
    for i, c in enumerate(codes):
        data[c] = [100.0 * (1.0 + 0.0004 * k + 0.02 * i) for k in range(n)]
    return pd.DataFrame(data, index=idx)


def test_no_lookahead():
    """截断未来数据不改变历史曲线：信号只用 T 日及之前数据。"""
    panel = _panel()
    month_ends = B._month_end_dates(panel.index)
    k = panel.index.get_loc(month_ends[3])
    full = B.run_backtest(panel, "rules", name="full")
    part = B.run_backtest(panel.iloc[: k + 1], "rules", name="part")
    common = full.curve.index[: k + 1]
    assert len(part.curve) == k + 1
    assert np.allclose(full.curve.loc[common].values, part.curve.values)


def test_fees_reduce_equity():
    """固定价格下不产生收益，但再平衡交易会带来佣金/滑点损耗。"""
    idx = pd.bdate_range("2025-01-01", periods=200)
    panel = pd.DataFrame({"510500": [100.0] * 200, "511360": [100.0] * 200}, index=idx)
    r = B.run_backtest(panel, "target_buy_hold", initial_cash=100000.0,
                       target={"510500": 60.0, "511360": 40.0})
    assert r.trades
    assert r.curve.iloc[-1] < 100000.0
    assert r.metrics["turnover"] is not None


def test_metrics_basic():
    idx = pd.bdate_range("2025-01-01", periods=260)
    panel = pd.DataFrame({"510500": [100.0 * (1.001 ** i) for i in range(260)],
                          "511360": [100.0] * 260}, index=idx)
    r = B.run_backtest(panel, "target_buy_hold", target={"510500": 50.0, "511360": 50.0})
    assert r.metrics["annual_return"] is not None and r.metrics["annual_return"] > 0
    assert r.metrics["sharpe"] is not None and r.metrics["sharpe"] > 0
    assert r.metrics["max_drawdown"] is not None and r.metrics["max_drawdown"] <= 0


def test_insufficient_data_is_explicit():
    idx = pd.bdate_range("2025-01-01", periods=40)
    panel = pd.DataFrame({"510500": [100.0] * 40}, index=idx)
    r = B.run_backtest(panel, "rules")
    assert r.curve.empty
    assert "区间不足" in r.warnings[0]


def test_stock_bond_requires_codes():
    panel = _panel(codes=("510500", "159915"))
    r = B.run_backtest(panel, "stock_bond")
    assert r.curve.empty and "股债基准" in r.warnings[0]


def test_sensitivity_scan():
    panel = _panel()
    df = B.sensitivity_scan(panel, corr_list=(0.85, 0.90), loss_list=(-15.0, -25.0))
    assert len(df) == 4
    assert {"参数", "sharpe", "max_drawdown", "turnover", "稳定性"} <= set(df.columns)
    assert set(df["稳定性"]) <= {"稳定", "敏感", "无影响"}
    md = B.build_summary([B.run_backtest(panel, "rules", name="当前规则组合")], df)
    assert "回测摘要" in md and "参数敏感性扫描" in md


def test_loss_pct_override_reaches_rules():
    """stop_verdict / build_signals / _rules_signals 的 loss_pct 覆盖必须真实生效。"""
    from etf_monitor import rules as R

    # 浮亏 -18%、权重 1%、跌破 MA20 且 RSI6 < 40：阈值 -15 触发 P0，-25 不触发
    assert R.stop_verdict(-18.0, 1.0, None, False, 25.0, loss_pct=-15.0) == (1, 0)
    assert R.stop_verdict(-18.0, 1.0, None, False, 25.0, loss_pct=-25.0) == (0, 0)

    diag = pd.DataFrame([{
        "code": "510500", "name": "测试", "price": 0.82, "shares": 1000.0,
        "market_value": 820.0, "current_weight": 1.0, "target_weight": 0.0,
        "deviation": 1.0, "pnl_pct": -18.0, "pe_pct": None, "above_ma20": False,
        "rsi6": 25.0, "status_tag": "合理", "tags": [], "stop_loss": 0,
        "stop_soft": 0, "dup_code": None, "dup_corr": None,
        "is_qdii": 0, "is_dividend": 0, "is_bond": 0, "is_commodity": 0,
        "type": "core", "anchor_name": None, "anchor_priority": None,
        "anchor_action": None, "anchor_reason": None, "avg_amount_20d": None,
    }])
    sig_tight = R.build_signals(diag, 10000.0, 82000.0, True, False, loss_pct=-15.0)
    sig_loose = R.build_signals(diag, 10000.0, 82000.0, True, False, loss_pct=-25.0)
    assert any(s["priority"] == "P0" for s in sig_tight)
    assert not any(s["priority"] == "P0" for s in sig_loose)

    # 回测信号层同样透传 loss_pct
    idx = pd.bdate_range("2025-01-01", periods=80)
    panel = pd.DataFrame({"510500": [100.0] * 65 + [82.0] * 15}, index=idx)
    shares = {"510500": 1000.0}
    # 现金足够大，使该标的权重 <3%（止损另一条件），同时浮亏 -18% 且趋势破位
    tight = B._rules_signals(panel, shares, {"510500": 100.0}, 3000000.0,
                             {"510500": 0.0}, loss_pct=-15.0)
    loose = B._rules_signals(panel, shares, {"510500": 100.0}, 3000000.0,
                             {"510500": 0.0}, loss_pct=-25.0)
    assert any(s["priority"] == "P0" for s in tight)
    assert not any(s["priority"] == "P0" for s in loose)


def test_load_price_panel_from_cache(tmp_db):
    """缓存缺失时显式返回缺失代码，不推断。"""
    idx = pd.bdate_range("2025-01-01", periods=80)
    df = pd.DataFrame({"date": idx, "close": [100.0] * 80})
    B.S.write_cache(df, "etf_hist_510500")
    panel, missing = B.load_price_panel(["510500", "511360"])
    assert list(panel.columns) == ["510500"]
    assert missing == ["511360"]
