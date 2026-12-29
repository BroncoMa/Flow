"""Phase 1（P0 缺陷）回归测试：flag 覆盖、缺失统计并集、QDII 溢价缺失、替代锚 P3 金额。"""

from __future__ import annotations

import pandas as pd

from etf_monitor import anchors as A
from etf_monitor import pipeline as PL
from etf_monitor import portfolio as P
from etf_monitor import rules as R
from tests.conftest import CASH, TOTAL_ASSETS


def _by_code(signals: list[dict]) -> dict[str, dict]:
    return {s["code"]: s for s in signals}


# ---------------------------------------------------------------------------
# 1.1 手工 flag 不被 or 吞掉
# ---------------------------------------------------------------------------
def test_resolve_flags_explicit_zero():
    auto = {"is_qdii": 1, "is_bond": 0, "is_commodity": 0, "is_dividend": 0}
    assert PL.resolve_flags({"is_qdii": 0}, auto)["is_qdii"] == 0
    assert PL.resolve_flags({"is_qdii": 1}, auto)["is_qdii"] == 1
    assert PL.resolve_flags({"is_qdii": None}, auto)["is_qdii"] == 1
    assert PL.resolve_flags({}, auto)["is_qdii"] == 1
    # 空串 / NaN 视作未设置 -> 回退自动推断
    assert PL.resolve_flags({"is_qdii": ""}, auto)["is_qdii"] == 1
    assert PL.resolve_flags({"is_qdii": float("nan")}, auto)["is_qdii"] == 1
    # 字符串 "0" 也按 0 处理
    assert PL.resolve_flags({"is_bond": "0"}, {"is_bond": 1})["is_bond"] == 0
    # 其它 flag 同理
    out = PL.resolve_flags({"is_dividend": 0, "is_bond": 1},
                           {"is_qdii": 0, "is_bond": 0, "is_commodity": 0, "is_dividend": 1})
    assert out == {"is_qdii": 0, "is_bond": 1, "is_commodity": 0, "is_dividend": 0}


# ---------------------------------------------------------------------------
# 1.2 锚降级不再覆写 status_tag，缺失统计取并集
# ---------------------------------------------------------------------------
def test_anchor_tag_does_not_override_status(base_diag):
    row = base_diag[base_diag["code"] == "159513"].iloc[0]
    assert row["status_tag"] == "数据缺失"       # classify() 语义保留
    assert row["anchor_state"] == "已配置"
    assert "放弃" in str(row["anchor_judge"])     # 锚结论仍由 anchor 字段表达

    deg = base_diag[base_diag["code"] == "513920"].iloc[0]
    assert deg["status_tag"] == "数据缺失"
    assert deg["anchor_state"] == "降级"


def test_portfolio_missing_union(base_diag, tmp_db):
    """159920 已由 §6.10 港股宽基框架接管，不再计入主锚降级/需人工确认。"""
    ps = P.summarize(base_diag, TOTAL_ASSETS, CASH)
    assert ps["missing_count"] >= 2
    for code in ("159866", "513920"):
        assert code in ps["missing_codes"]
    assert "159920" not in ps["missing_codes"]
    assert "159920" in ps["framework_covered_codes"]
    assert ps["degraded_count"] >= 2
    assert set(ps["degraded_codes"]) >= {"159866", "513920"}
    assert "159920" not in ps["degraded_codes"]
    alerts = P.health_alerts(ps)
    assert any("主锚降级" in a for a in alerts)
    assert any("关键估值数据缺失" in a for a in alerts)
    assert any("159920" in a and "已由专属买卖点框架接管" in a for a in alerts)


def test_missing_row_single(base_diag, tmp_db):
    """status_tag=合理 但 anchor_state=降级 的行也要计入缺失并集。"""
    d = base_diag.copy()
    d.loc[d["code"] == "510300", "anchor_state"] = "降级"
    ps = P.summarize(d, TOTAL_ASSETS, CASH)
    assert "510300" in ps["missing_codes"]
    assert "510300" in ps["degraded_codes"]


# ---------------------------------------------------------------------------
# 1.3 QDII 溢价缺失 -> 禁止买入类动作
# ---------------------------------------------------------------------------
def _qdii_row(premium):
    return {
        "code": "159513", "name": "纳斯达克100ETF", "price": 1.7, "shares": 1000,
        "market_value": 1700.0, "current_weight": 1.7, "target_weight": 10.0, "deviation": -8.3,
        "pnl_pct": 2.0, "premium_rate": premium, "status_tag": "合理", "tags": [], "stop_loss": 0,
        "is_qdii": 1, "is_dividend": 0, "is_bond": 0, "is_commodity": 0,
    }


def test_qdii_premium_missing_blocks_buy():
    diag = pd.DataFrame([_qdii_row(None)])
    sigs = _by_code(R.build_signals(diag, 100000.0, 100000.0, True, True))
    s = sigs["159513"]
    assert s["priority"] != "P2"
    assert s["suggested_amount"] is None
    assert s["suggested_shares"] is None
    assert "溢价率数据缺失" in s["reason"]
    assert "买入" not in str(s["action"]).replace("暂停买入", "")

    # 溢价正常时仍按闸门出 P2 分批
    diag2 = pd.DataFrame([_qdii_row(1.5)])
    sigs2 = _by_code(R.build_signals(diag2, 100000.0, 100000.0, True, True))
    assert sigs2["159513"]["priority"] == "P2"
    assert sigs2["159513"]["suggested_amount"] > 0


# ---------------------------------------------------------------------------
# 1.4 替代锚 P3「分批买入」必须有金额/份数且受现金与目标权重约束
# ---------------------------------------------------------------------------
def _anchor_p3_diag(target_weight=10.0, shares=1000, cash_ok=True):
    anc = A.evaluate("159513", {"premium_rate": 1.5})
    row = _qdii_row(1.5)
    row.update({
        "target_weight": target_weight,
        "shares": shares,
        "market_value": round(1.7 * shares, 2),
        "current_weight": round(1.7 * shares / 100000.0 * 100.0, 2),
        "status_tag": "数据缺失",  # 不满足 P2 的估值条件，走替代锚分支
        "anchor_name": anc["anchor_name"], "anchor_value": anc["anchor_value"],
        "anchor_judge": anc["anchor_judge"], "anchor_state": anc["anchor_state"],
        "anchor_priority": anc["anchor_priority"], "anchor_action": anc["anchor_action"],
        "anchor_reason": anc["anchor_reason"],
    })
    row["deviation"] = round(row["current_weight"] - target_weight, 2)
    return pd.DataFrame([row])


def test_anchor_p3_batch_amount_and_cash():
    sigs = _by_code(R.build_signals(_anchor_p3_diag(), 100000.0, 100000.0, True, True))
    s = sigs["159513"]
    assert s["priority"] == "P3"
    assert s["suggested_amount"] and s["suggested_amount"] > 0
    assert s["suggested_shares"] and s["suggested_shares"] > 0
    assert s["suggested_shares"] % 100 == 0
    plan = s["plan_amount"]
    assert plan == 8300.0                                  # (10% - 1.7%) × 10 万
    assert s["suggested_amount"] <= plan / 3 + 1e-6
    assert s.get("plan_batches") == 3
    assert abs(s["batch_amount"] - round(plan / 3, 2)) < 1e-6


def test_anchor_p3_target_zero_no_amount():
    sigs = _by_code(R.build_signals(_anchor_p3_diag(target_weight=0.0, shares=0), 100000.0, 100000.0, True, False))
    s = sigs["159513"]
    assert s["priority"] == "P3"
    assert s["suggested_amount"] is None and s["suggested_shares"] is None
    assert "仅提示" in s["reason"]


def test_anchor_p3_insufficient_cash():
    sigs = _by_code(R.build_signals(_anchor_p3_diag(), 100.0, 100000.0, True, True))
    s = sigs["159513"]
    assert s["suggested_amount"] is None
    assert "不足" in s["reason"]
