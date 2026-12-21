"""组合体检测试：以最新持仓快照为准，口径对账与告警。"""

from __future__ import annotations

from etf_monitor import portfolio as P
from etf_monitor import storage as S
from tests.conftest import CASH, TOTAL_ASSETS


def test_portfolio_summary(base_diag, tmp_db):
    """组合体检：13 只、市值/浮动盈亏以最新快照为准，与录入总资产差额显式提示。"""
    ps = P.summarize(base_diag, TOTAL_ASSETS, CASH)
    assert ps["held_count"] == 13
    assert ps["count"] == 13
    assert abs(ps["market_value"] - 176071.68) < 0.01
    assert abs(ps["pnl_amount"] - (-3949.53)) < 0.01
    assert ps["pnl_pct"] is not None and ps["pnl_pct"] < 0
    assert abs(ps["reconciled_total"] - (176071.68 + 5887.95)) < 0.01
    assert abs(ps["total_gap"] - (TOTAL_ASSETS - 176071.68 - CASH)) < 0.01
    assert ps["dup_pairs"] == 4
    assert ps["target_sum"] > 0
    assert ps["rebalance_window"] is True  # 2026-12 属季度窗口
    alerts = P.health_alerts(ps)
    assert any("口径对账" in a for a in alerts)
    assert not any("未设置目标权重" in a for a in alerts)


def test_portfolio_cash_target_and_no_targets(base_diag, tmp_db):
    """目标现金 23% 提示；目标权重全 0 时提示未设置目标权重。"""
    S.set_config("target_cash_pct", 23.0)
    ps = P.summarize(base_diag, TOTAL_ASSETS, CASH)
    assert ps["target_cash_pct"] == 23.0
    assert ps["cash_gap_pp"] is not None and ps["cash_gap_pp"] < -10
    alerts = P.health_alerts(ps)
    assert any("低于目标 23.0%" in a for a in alerts)

    d0 = base_diag.copy()
    d0["target_weight"] = 0.0
    ps0 = P.summarize(d0, TOTAL_ASSETS, CASH)
    assert any("未设置目标权重" in a for a in P.health_alerts(ps0))
