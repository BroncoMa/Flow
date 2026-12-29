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


def _grade_te(v: float | None, relax: float = 1.0) -> tuple[str | None, str | None]:
    if v is None:
        return None, "缺失"
    for r in RC.QUALITY_RULES["tracking_error_pct"]:
        if v <= r["max"] * relax:
            return r["level"], r["label"]
    return None, "缺失"


def evaluate(scale_yi: float | None, avg_amount_yi: float | None,
             te_pct: float | None, te_caliber: str | None = None) -> dict:
    """返回 {quality_grade, quality_note}；数据缺失时显式标注，不推断。

    te_caliber="price" 表示跟踪误差按价格指数口径计算（不含股息再投资，系统性偏高），
    此时阈值按 RC.TE_PRICE_RELAX 放宽并在备注中显式标注，避免误判降级。
    """
    relax = RC.TE_PRICE_RELAX if te_caliber == "price" else 1.0
    items = [
        ("规模", scale_yi, _grade_scale(scale_yi), "亿"),
        ("20日均成交额", avg_amount_yi, _grade_amount(avg_amount_yi), "亿"),
        ("跟踪误差", te_pct, _grade_te(te_pct, relax), "%"),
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
        txt = f"{label} {v_txt}{unit}（{word}）"
        if label == "跟踪误差" and relax != 1.0:
            txt += f"（价格指数口径，不含股息再投资，阈值已放宽×{relax:g}）"
        parts.append(txt)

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


def fee_drag_pct(fee_rate: float | None, base_fee: float | None = None,
                 years: int | None = None) -> float | None:
    """相对基准费率的复利拖累（%）= [(1 - base/100)^years - (1 - fee/100)^years] × 100。"""
    if fee_rate is None:
        return None
    try:
        import math

        f = float(fee_rate)
        if math.isnan(f):
            return None
        base = RC.FEE_DRAG["base_fee"] if base_fee is None else float(base_fee)
        yrs = RC.FEE_DRAG["years"] if years is None else int(years)
        drag = ((1.0 - base / 100.0) ** yrs - (1.0 - f / 100.0) ** yrs) * 100.0
        return round(float(drag), 3)
    except Exception:
        return None


def fee_drag_note(fee_rate: float | None) -> str | None:
    """费率长期损耗提示：fee >= warn_fee 时输出文案；<=0.25% 或缺失不提示。"""
    if fee_rate is None:
        return None
    try:
        import math

        f = float(fee_rate)
        if math.isnan(f):
            return None
    except Exception:
        return None
    if f < RC.FEE_DRAG["warn_fee"]:
        return None
    drag = fee_drag_pct(f)
    if drag is None:
        return None
    return (
        f"年费率{f:.2f}%，持有{RC.FEE_DRAG['years']}年相对"
        f"{RC.FEE_DRAG['base_fee']:.2f}%基准多损耗约{drag:.1f}%"
    )


def new_fund_note(tracking_error: float | None, quality_grade: str | None,
                  first_date, last_date, nav_rows: int, years_threshold: float | None = None) -> str | None:
    """新基金 TE 备注：成立/数据窗口 < years_threshold 年且质量因 TE 不达标时，提示 TE 参考意义有限。"""
    if tracking_error is None or quality_grade != RC.QUALITY_GRADES["fail"]:
        return None
    try:
        import pandas as pd

        d0 = pd.to_datetime(first_date)
        d1 = pd.to_datetime(last_date)
        yrs = (d1 - d0).days / 365.25
    except Exception:
        return None
    thr = RC.NEW_FUND_YEARS if years_threshold is None else years_threshold
    if yrs < thr:
        return (
            f"新基金（数据窗口约 {yrs:.1f} 年 / {nav_rows} 个交易日 <{thr:.0f} 年），"
            f"TE {tracking_error:.3f}% 参考意义有限"
        )
    return None
