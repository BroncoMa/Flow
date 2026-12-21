"""QDII 溢价分级 / 跨境三档 / 买入闸门测试。"""

from __future__ import annotations

from etf_monitor import rules as R
from etf_monitor import rules_config as RC
from tests.conftest import CASH, TOTAL_ASSETS


def test_premium_grade():
    """12.51%→放弃；8~10%→观望；5~8%→高溢价警告；2~5%→溢价关注；<2%→正常；2.31%→优选。"""
    assert RC.premium_tier(12.51)["level"] == "放弃"
    assert RC.premium_tier(10.0)["level"] == "放弃"
    assert RC.premium_tier(9.0)["level"] == "观望"
    assert RC.premium_tier(8.0)["level"] == "观望"
    assert RC.premium_tier(6.0)["level"] == "高溢价警告"
    assert RC.premium_tier(5.0)["level"] == "高溢价警告"
    assert RC.premium_tier(3.0)["level"] == "溢价关注"
    assert RC.premium_tier(2.0)["level"] == "溢价关注"
    assert RC.premium_tier(1.5)["level"] == "溢价正常"  # <2% 溢价正常
    assert RC.premium_tier(None) is None
    # 跨境三档
    assert RC.qdii_premium_grade(12.51)["label"] == "放弃"
    assert RC.qdii_premium_grade(9.5)["label"] == "观望"
    assert RC.qdii_premium_grade(8.0)["label"] == "观望"
    assert RC.qdii_premium_grade(2.31)["label"] == "优选"
    assert RC.qdii_premium_grade(0.0)["label"] == "优选"
    assert RC.qdii_premium_grade(None) is None


def test_qdii_gate(base_diag):
    """159513 溢价>3% → P4 暂停买入，低配也不补仓。"""
    d = base_diag.copy()
    # 人为压低持仓（低配 >5pp），验证溢价闸门仍拦截 P2
    i = d.index[d["code"] == "159513"][0]
    d.at[i, "shares"] = 2000.0
    d.at[i, "market_value"] = round(2000 * 1.713, 2)
    cur_w = round(d.at[i, "market_value"] / TOTAL_ASSETS * 100.0, 2)
    d.at[i, "current_weight"] = cur_w
    d.at[i, "deviation"] = round(cur_w - 10.0, 2)
    assert d.at[i, "deviation"] <= -5.0  # 确实低配 >5pp
    sigs = {s["code"]: s for s in R.build_signals(d, CASH, TOTAL_ASSETS, True, True, rebalance_window=True)}
    s = sigs["159513"]
    assert s["priority"] == "P4"
    assert "暂停" in s["action"]
    assert s["priority"] != "P2"


def test_qdii_gate_allow_batch():
    """溢价≤3% 且低配 → P2 补仓走 QDII 分批：单批 ≤ 计划 1/3，带 plan_batches=3。"""
    import pandas as pd

    diag = pd.DataFrame([{
        "code": "159513", "name": "纳斯达克100ETF", "price": 1.7, "shares": 1000,
        "market_value": 1700.0, "current_weight": 1.7, "target_weight": 10.0, "deviation": -8.3,
        "pnl_pct": 2.0, "premium_rate": 1.5, "status_tag": "合理", "tags": [], "stop_loss": 0,
        "is_qdii": 1, "is_dividend": 0, "is_bond": 0, "is_commodity": 0,
    }])
    sigs = {s["code"]: s for s in R.build_signals(diag, 20000.0, 100000.0, True, True, rebalance_window=True)}
    s = sigs["159513"]
    assert s["priority"] == "P2"
    assert "分批执行" in s["reason"]
    assert "1/3" in s["reason"]
    assert s.get("plan_batches") == 3
    assert s.get("plan_amount") == 8300.0
    assert abs(s.get("batch_amount") - round(8300.0 / 3, 2)) < 1e-6
    # 单批金额不超过计划 1/3（约）
    assert s["suggested_amount"] <= s["plan_amount"] / 3 + 1e-6
