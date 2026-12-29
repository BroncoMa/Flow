"""批次跟踪测试：状态流转、幂等同步、报告批次状态（使用临时库，不触碰生产库）。"""

from __future__ import annotations

from etf_monitor import report as RP
from etf_monitor import rules as R
from etf_monitor import storage as S
from tests.conftest import CASH, TOTAL_ASSETS


def test_batch_lifecycle(tmp_db):
    """plan_batches=3 → remaining=3；执行 1 次→进行中；执行 3 次→已完成。"""
    bid = S.create_batch("159513", "纳斯达克100ETF", "QDII分批", plan_batches=3,
                         batch_amount=1000.0, note="test")
    b = S.get_batch(bid)
    assert b["plan_batches"] == 3
    assert b["remaining_batches"] == 3
    assert b["executed_batches"] == 0
    assert b["status"] == "待执行"

    b = S.mark_batch_executed(bid, price=1.71)
    assert b["executed_batches"] == 1
    assert b["remaining_batches"] == 2
    assert b["status"] == "进行中"
    assert b["executed_amount"] == 1000.0
    assert b["last_exec_price"] == 1.71
    assert b["last_exec_date"]

    b = S.mark_batch_executed(bid, price=1.72)
    assert b["executed_batches"] == 2 and b["remaining_batches"] == 1 and b["status"] == "进行中"

    b = S.mark_batch_executed(bid, price=1.73)
    assert b["executed_batches"] == 3
    assert b["remaining_batches"] == 0
    assert b["status"] == "已完成"
    assert b["executed_amount"] == 3000.0

    # 已完成后再标记不再递增
    b = S.mark_batch_executed(bid, price=1.74)
    assert b["executed_batches"] == 3 and b["executed_amount"] == 3000.0


def test_batch_single_and_cancel(tmp_db):
    """P0/P1/P3/P5 单批（plan=1）；取消后不可执行。"""
    bid = S.create_batch("561380", "电网设备ETF国泰", "P0清仓", plan_batches=1, batch_amount=3084.6)
    b = S.mark_batch_executed(bid, price=0.582)
    assert b["status"] == "已完成" and b["remaining_batches"] == 0
    assert b["executed_amount"] == 3084.6

    bid2 = S.create_batch("513920", "港股通央企红利ETF", "手工换仓", plan_batches=2,
                          batch_amount=500.0, note="自由现金→央企40")
    b2 = S.cancel_batch(bid2)
    assert b2["status"] == "已取消"
    b2 = S.mark_batch_executed(bid2)
    assert b2["executed_batches"] == 0 and b2["status"] == "已取消"


def test_sync_batches_idempotent(tmp_db):
    """行动清单 → 自动建批次（QDII 分批 3 批、其余 1 批），重复同步不重复建；状态文案正确。"""
    sigs = [
        {"code": "159513", "name": "纳斯达克100ETF", "priority": "P2", "action": "建议补仓",
         "reason": "QDII 分批执行：本次为第 1 批，单批 ≤ 计划金额 1/3",
         "suggested_amount": 2720.0, "suggested_shares": 1600,
         "plan_batches": 3, "plan_amount": 8300.0, "batch_amount": 2766.67},
        {"code": "511130", "name": "30年国债ETF博时", "priority": "P3", "action": "建议清仓（目标权重 0%）",
         "reason": "超配 +12.4 个百分点", "suggested_amount": 22672.6, "suggested_shares": 200},
        {"code": "515070", "name": "人工智能ETF华夏", "priority": "P5", "action": "止盈减半（重复+盈利止盈）",
         "reason": "浮盈 +32.6%", "suggested_amount": 1393.6, "suggested_shares": 1600},
        {"code": "159513", "name": "纳斯达克100ETF", "priority": "P4", "action": "暂停场内买入/等待",
         "reason": "溢价 12.51% → 放弃"},
    ]
    n1 = S.sync_batches(sigs, "2026-12-18")
    assert n1 == 3
    df = S.list_batches()
    assert len(df) == 3
    q = df[df["action_type"] == "QDII分批"].iloc[0]
    assert q["plan_batches"] == 3 and q["remaining_batches"] == 3
    assert abs(float(q["batch_amount"]) - 2766.67) < 1e-6
    assert df[df["action_type"] == "P3减仓"].iloc[0]["plan_batches"] == 1
    assert df[df["action_type"] == "P5止盈"].iloc[0]["plan_batches"] == 1

    # 幂等：再次同步不新增
    assert S.sync_batches(sigs, "2026-12-18") == 0
    assert len(S.list_batches()) == 3

    # 状态文案：待执行 → 进行中
    assert S.batch_status_text(sigs[0]) == "已执行 0/3 批，剩余 3 批（待执行）"
    S.mark_batch_executed(int(q["id"]), price=1.713)
    txt = S.batch_status_text(sigs[0])
    assert "已执行 1/3 批" in txt and "剩余 2 批" in txt and "进行中" in txt
    # 无记录 → 待执行
    assert S.batch_status_text({"code": "999999", "priority": "P6", "action": "持有/观察"}) == "待执行"


def test_report_includes_batch_status(base_diag, tmp_db):
    """报告 §2 显示进行中批次统计；§4 每条建议带批次状态。"""
    sigs = R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True)
    # P1 159866 + P3×3 + P5 515070；561380 止损降级 P4 不建批次
    assert S.sync_batches(sigs, "2026-12-18") == 5
    batches = S.list_batches()
    bid = int(batches[batches["action_type"] == "P3减仓"].iloc[0]["id"])
    S.mark_batch_executed(bid, price=113.363)

    stats = S.batch_stats()
    assert stats["active_count"] == 4
    assert stats["done_count"] == 1
    assert stats["executed_amount"] > 0

    md = RP.build_markdown(base_diag, sigs, TOTAL_ASSETS, CASH, [])
    assert "批次跟踪：进行中批次 4 条" in md
    assert "累计已执行金额" in md
    sec4 = md.split("## 4.")[1].split("## 5.")[0]
    assert sec4.count("批次：") >= len(sigs)
    assert "已执行 1/1 批" in sec4
