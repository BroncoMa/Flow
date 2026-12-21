"""替代估值锚测试：511130/511360/518680 规则与降级逻辑。"""

from __future__ import annotations

from etf_monitor import anchors as A
from etf_monitor import rules as R
from tests.conftest import CASH, TOTAL_ASSETS


def test_anchor_511130_low_percentile():
    """511130 30Y 分位<10% → 赔率极低 → P4 不追高。"""
    r = A.evaluate("511130", {"cn30y": {"value": 1.97, "pct_1y": 2.0, "pct_3y": 18.6}})
    assert r is not None
    assert r["anchor_state"] == "已配置"
    assert r["anchor_tag"] == "赔率极低"
    assert r["anchor_priority"] == "P4"
    assert r["anchor_action"] == "不追高"
    # 分位中性时不触发 P4
    r2 = A.evaluate("511130", {"cn30y": {"value": 2.5, "pct_1y": 60.0, "pct_3y": 55.0}})
    assert r2["anchor_tag"] == "可配置"
    assert r2["anchor_priority"] is None


def test_anchor_511360_cash():
    """511360 短融 → 现金管理，不估值，固定持有。"""
    r = A.evaluate("511360", {})
    assert r["anchor_tag"] == "现金管理"
    assert r["anchor_priority"] == "P6"
    assert r["anchor_action"] == "持有"
    assert "不估值" in r["anchor_judge"]


def test_anchor_518680_gold_neutral():
    """518680 金价 3663 → 中性区间（3500~4500）。"""
    r = A.evaluate("518680", {"gold": {"price": 3663.0, "date": "2026-12-18"}})
    assert r["anchor_state"] == "已配置"
    assert r["anchor_tag"] == "中性"
    assert r["anchor_priority"] is None
    assert "3,500~4,500" in r["anchor_judge"] or "3500~4500" in r["anchor_judge"]
    # 金价过高 → P4
    r_hi = A.evaluate("518680", {"gold": {"price": 4600.0, "date": "2026-12-18"}})
    assert r_hi["anchor_tag"] == "偏高"
    assert r_hi["anchor_priority"] == "P4"


def test_anchor_degrade_to_p6(base_diag):
    """降级品种（513920/159920）→ 降级状态，行动清单落 P6 且标注降级。"""
    r = A.evaluate("513920", {"div_yield": None})
    assert r["anchor_state"] == "降级"
    assert r["anchor_tag"] == "降级"
    assert r["anchor_priority"] is None
    assert "股息率覆盖%" in r["anchor_judge"]

    sigs = {s["code"]: s for s in R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True)}
    s = sigs["513920"]
    assert s["priority"] == "P6"
    assert "降级" in s["reason"]
    # 159920 直接评估也是降级
    r2 = A.evaluate("159920", {})
    assert r2["anchor_state"] == "降级"
