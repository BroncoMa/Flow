"""ETF 质量门槛评级：规模 / 20 日日均成交额 / 年化跟踪误差（规则见 rules_config.QUALITY_RULES）。"""

from __future__ import annotations

from . import rules_config as RC


def _grade_scale(v: float | None) -> tuple[str | None, str | None]:
    if v is None:
        return None, "缺失"
    for r in RC.QUALITY_RULES["scale_yi"]:
        if v >= r["min"]:
            return r["level"], r["label"]
    return None, "缺失"


def _grade_amount(v: float | None) -> tuple[str | None, str | None]:
    if v is None:
        return None, "缺失"
    for r in RC.QUALITY_RULES["avg_amount_yi"]:
        if v >= r["min"]:
            return r["level"], r["label"]
    return None, "缺失"


def _grade_te(v: float | None) -> tuple[str | None, str | None]:
    if v is None:
        return None, "缺失"
    for r in RC.QUALITY_RULES["tracking_error_pct"]:
        if v <= r["max"]:
            return r["level"], r["label"]
    return None, "缺失"


def evaluate(scale_yi: float | None, avg_amount_yi: float | None,
             te_pct: float | None) -> dict:
    """返回 {quality_grade, quality_note}；数据缺失时显式标注，不推断。"""
    items = [
        ("规模", scale_yi, _grade_scale(scale_yi), "亿"),
        ("20日均成交额", avg_amount_yi, _grade_amount(avg_amount_yi), "亿"),
        ("跟踪误差", te_pct, _grade_te(te_pct), "%"),
    ]
    levels: list[str] = []
    parts: list[str] = []
    for label, val, (level, word), unit in items:
        if level is None:
            levels.append("missing")
            parts.append(f"{label} 数据缺失")
            continue
        levels.append(level)
        v_txt = f"{val:.3f}".rstrip("0").rstrip(".") if unit == "%" else f"{val:.2f}"
        parts.append(f"{label} {v_txt}{unit}（{word}）")

    if "fail" in levels:
        grade = RC.QUALITY_GRADES["fail"]
    elif "warn" in levels:
        grade = RC.QUALITY_GRADES["warn"]
    elif all(x == "missing" for x in levels):
        grade = RC.QUALITY_GRADES["none"]
    elif "missing" in levels:
        grade = RC.QUALITY_GRADES["missing"]
    else:
        grade = RC.QUALITY_GRADES["pass"]
    return {"quality_grade": grade, "quality_note": "；".join(parts)}
