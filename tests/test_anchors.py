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
    """518680 金价锚：分位口径为准（55% -> 中性）；绝对价位仅辅助参考。"""
    r = A.evaluate("518680", {"gold": {"price": 3663.0, "date": "2026-12-18", "pct_3y": 55.0}})
    assert r["anchor_state"] == "已配置"
    assert r["anchor_tag"] == "中性"
    assert r["anchor_priority"] is None
    assert "仅供参考" in r["anchor_judge"]
    # 分位过高（如金价中枢上移后创历史新高）-> P4，与绝对价位无关
    r_hi = A.evaluate("518680", {"gold": {"price": 4600.0, "date": "2026-12-18", "pct_3y": 95.0}})
    assert r_hi["anchor_tag"] == "偏高"
    assert r_hi["anchor_priority"] == "P4"
    # 绝对价位很高但分位不高（中枢上移）-> 仍按分位判中性，不误触发 P4
    r_shift = A.evaluate("518680", {"gold": {"price": 6000.0, "date": "2026-12-18", "pct_3y": 50.0}})
    assert r_shift["anchor_tag"] == "中性" and r_shift["anchor_priority"] is None
    # 无分位数据 -> 降级，不用绝对价位推断买卖
    r_deg = A.evaluate("518680", {"gold": {"price": 3663.0, "date": "2026-12-18"}})
    assert r_deg["anchor_state"] == "降级" and r_deg["anchor_priority"] is None


def test_anchor_dividend_thresholds_from_config():
    """红利锚阈值统一引用 config（港股红利专用口径），anchors 内不再硬编码冲突数值。"""
    from etf_monitor import config as C

    assert C.div_thresholds("513920") == (C.DIV_YIELD_HK_LOW, C.DIV_YIELD_HK_HIGH)
    assert C.div_thresholds("510880") == (C.DIV_YIELD_LOW, C.DIV_YIELD_HIGH)
    hi = A.evaluate("513920", {"div_yield": 5.8})
    assert hi["anchor_tag"] == "低估" and "港股通央企红利" in hi["anchor_judge"]
    mid = A.evaluate("513920", {"div_yield": 5.0})
    assert mid["anchor_tag"] == "合理"
    low = A.evaluate("513920", {"div_yield": 4.0})
    assert low["anchor_tag"] == "偏高" and low["anchor_priority"] == "P4"
    # 513920 的规则参数里不再硬编码 low/high（全部由 config 提供）
    assert A.ANCHOR_RULES["513920"]["params"] == {}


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
