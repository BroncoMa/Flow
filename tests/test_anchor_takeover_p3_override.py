"""159920 主锚由 §6.10 框架接管 + P3 目标权重归零清仓覆盖提示口径。"""
from etf_monitor import anchors as A
from etf_monitor import portfolio as P
from etf_monitor import report as RP
from etf_monitor import rules as R
from etf_monitor import rules_config as RC

from tests.conftest import TOTAL_ASSETS, CASH


def test_159920_anchor_fallback_points_to_framework():
    r = A.evaluate("159920", {})
    assert r["anchor_state"] == "降级"          # 诊断语义保留
    assert "§6.10" in r["anchor_judge"]
    assert "不再计入主锚降级" in r["anchor_judge"]
    assert RC.FRAMEWORK_TAKEOVER_ANCHORS["159920"].startswith("§6.10")


def test_summarize_excludes_framework_covered_from_degraded(base_diag):
    ps = P.summarize(base_diag, TOTAL_ASSETS, CASH)
    assert "159920" in ps["framework_covered_codes"]
    assert "159920" not in ps["degraded_codes"]
    assert "159920" not in ps["missing_codes"]
    alerts = P.health_alerts(ps)
    assert any("159920" in a and "§6.10" in a and "不再计入" in a for a in alerts)


def test_p3_zero_target_reason_flags_framework_override(base_diag):
    sigs = {s["code"]: s for s in R.build_signals(
        base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True
    )}
    s = sigs["159920"]
    assert s["priority"] == "P3"
    assert "目标权重 0%" in s["action"]
    assert "优先于 §6.10 买卖点框架信号" in s["reason"]

    s2 = sigs["510300"]
    assert s2["priority"] == "P3"
    assert "优先于 §6.8 买卖点框架信号" in s2["reason"]


def test_p3_override_notes_and_markdown_sections(base_diag):
    sigs = R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True)
    notes = RP._p3_override_notes(base_diag, sigs)
    assert len(notes) == 1
    assert "159920" in notes[0] and "§6.10" in notes[0]
    assert "510300" in notes[0] and "§6.8" in notes[0]
    assert "优先于对应 §6 买卖点框架的全部买点与卖点判定" in notes[0]

    md = RP.build_markdown(base_diag, sigs, TOTAL_ASSETS, CASH, [], "2026-12-29 19:00:00")
    assert md.count("P3 清仓覆盖提醒") >= 3          # §4 / §6.1 / §6.8 / §6.10
    assert "✅ 已接管（§6.10）" in md
    assert "⚠️ 降级" not in md.split("### 5.2 主锚 / 替代锚")[1].split("### 5.3")[0].split("| 159920 |")[-1].split("\n")[0]
    deg_line = next(line for line in md.splitlines() if line.startswith("- 主锚降级（数据缺失"))
    assert "159920" not in deg_line
    assert "已由 §6.10 港股宽基 ETF 买卖点框架接管" in md
