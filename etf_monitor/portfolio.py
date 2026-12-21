"""组合层面体检：仓位、现金、集中度、重复配置、数据缺失与盈亏汇总。"""

from __future__ import annotations

import pandas as pd

from . import config as C
from . import rules_config as RC


def _num(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except Exception:
        pass
    try:
        return float(v)
    except Exception:
        return None


def summarize(diag: pd.DataFrame, total_assets: float, cash: float) -> dict:
    rows = diag.to_dict("records") if diag is not None and not diag.empty else []
    mv = sum(_num(r.get("market_value")) or 0.0 for r in rows)
    total = _num(total_assets) or 0.0
    c = _num(cash) or 0.0
    mvs = sorted((_num(r.get("market_value")) or 0.0 for r in rows), reverse=True)
    pairs: set[tuple[str, str]] = set()
    for r in rows:
        dc = r.get("dup_code")
        corr = _num(r.get("dup_corr"))
        if dc and corr is not None and corr > C.CORR_WARN:
            pairs.add(tuple(sorted((str(r["code"]), str(dc)))))
    missing = [r for r in rows if r.get("status_tag") == "数据缺失"]
    # 季度再平衡窗口：按快照日期（数据日期）所在月份判断
    month = None
    for r in rows:
        d = r.get("data_date") or r.get("date")
        if d:
            try:
                month = int(str(d)[5:7])
                break
            except Exception:
                pass
    return {
        "rebalance_window": RC.in_rebalance_window(month),
        "rebalance_months": RC.REBALANCE["quarter_months"],
        "deviation_pp": RC.REBALANCE["deviation_pp"],
        "total_assets": total,
        "cash": c,
        "market_value": mv,
        "position_pct": (mv / total * 100.0) if total > 0 else None,
        "cash_pct": (c / total * 100.0) if total > 0 else None,
        "count": len(rows),
        "held_count": sum(1 for r in rows if (_num(r.get("market_value")) or 0.0) > 0),
        "top3_pct": (sum(mvs[:3]) / mv * 100.0) if mv > 0 else None,
        "dup_pairs": len(pairs),
        "missing_count": len(missing),
        "target_sum": sum(_num(r.get("target_weight")) or 0.0 for r in rows),
        "pnl_amount": sum(_num(r.get("pnl_amount")) or 0.0 for r in rows),
        "pnl_pct": None,
    }


def health_alerts(s: dict) -> list[str]:
    """组合层面的提示（与个股 P0–P6 行动清单互补）。"""
    alerts: list[str] = []
    pos = s.get("position_pct")
    cash_pct = s.get("cash_pct")
    if pos is not None and pos > 90:
        alerts.append(f"总仓位 {pos:.1f}%（>90%）：接近满仓，回调时缺少补仓弹药")
    if cash_pct is not None and cash_pct < 10:
        alerts.append(f"现金比例 {cash_pct:.1f}%（<10%）：建议保留至少 10% 现金用于网格/补仓")
    if s.get("count", 0) > 8:
        alerts.append(f"持仓 {s['count']} 只（>8）：标的偏多，建议精简到 6~8 只")
    if s.get("top3_pct") is not None and s["top3_pct"] > 50:
        alerts.append(f"前三大持仓占持仓市值 {s['top3_pct']:.1f}%（>50%）：集中度偏高")
    if s.get("dup_pairs", 0) > 0:
        alerts.append(f"存在 {s['dup_pairs']} 对相关性 >{C.CORR_WARN} 的重复配置，见诊断表「重复配置」标签")
    if s.get("rebalance_window") and (s.get("target_sum") or 0.0) > 0:
        alerts.append(
            f"本季度为再平衡检查窗口（每季度 {'/'.join(str(m) for m in s['rebalance_months'])} 月触发）："
            f"复核偏离目标权重 >{s['deviation_pp']:.0f}pp 的标的"
        )
    if (s.get("target_sum") or 0.0) <= 0:
        alerts.append("未设置目标权重：无法生成补仓/减仓（P2/P3）建议")
    if s.get("missing_count", 0) > 0:
        alerts.append(f"{s['missing_count']} 只标的关键估值数据缺失（状态「数据缺失」），不据此推断贵贱")
    return alerts
