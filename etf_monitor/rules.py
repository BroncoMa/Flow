"""规则引擎：状态标签（PRD 6.1）与行动清单（PRD 6.2）。

规则 P0 写死，后续可配置；每条建议都必须带可追溯的理由。
"""

from __future__ import annotations

import math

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


def classify(row: dict) -> tuple[str, list[str]]:
    """返回 (状态标签, 附加标签列表)。"""
    name = str(row.get("name") or "")
    pe_pct = _num(row.get("pe_pct"))
    div = _num(row.get("dividend_yield"))
    premium = _num(row.get("premium_rate"))

    if row.get("is_commodity"):
        status = "规则待定"
    elif row.get("is_bond"):
        status = "现金管理" if "短融" in name else "规则待定"
    elif row.get("is_dividend"):
        if div is None:
            status = "数据缺失"
        elif div >= C.DIV_YIELD_LOW:
            status = "低估"
        elif div >= C.DIV_YIELD_HIGH:
            status = "合理"
        else:
            status = "偏高"
    else:
        if pe_pct is None:
            status = "数据缺失"
        elif pe_pct < C.PE_PCT_LOW:
            status = "低估"
        elif pe_pct <= C.PE_PCT_HIGH:
            status = "合理"
        elif pe_pct <= C.PE_PCT_EXTREME:
            status = "偏高"
        else:
            status = "高估"

    tags: list[str] = []
    if premium is not None:
        tier = RC.premium_tier(premium)  # 分级：>8% 强溢价警告 / >5% 高溢价警告 / >2% 溢价关注
        if tier and tier.get("level") and tier["level"] != RC.PREMIUM_NORMAL_LEVEL:
            tags.append(tier["level"])
    dup_corr = _num(row.get("dup_corr"))
    if dup_corr is not None and dup_corr > C.CORR_WARN:
        tags.append("重复配置")
    return status, tags


def _pick_keep(a: dict, b: dict, has_targets: bool, has_holdings: bool) -> tuple[dict, dict]:
    """在高度相关的两只核心/卫星标的中决定保留哪一只。"""
    # 1) 核心优先于卫星
    a_core = a.get("type") == C.TYPE_CORE
    b_core = b.get("type") == C.TYPE_CORE
    if a_core != b_core:
        return (a, b) if a_core else (b, a)
    # 2) 目标权重高者优先
    if has_targets:
        aw, bw = _num(a.get("target_weight")) or 0, _num(b.get("target_weight")) or 0
        if abs(aw - bw) > 1e-9:
            return (a, b) if aw > bw else (b, a)
    # 3) 市值大者优先
    if has_holdings:
        am, bm = _num(a.get("market_value")) or 0, _num(b.get("market_value")) or 0
        if abs(am - bm) > 1e-9:
            return (a, b) if am > bm else (b, a)
    # 4) 代码小者优先（保证结果稳定）
    return (a, b) if str(a.get("code")) <= str(b.get("code")) else (b, a)


def build_signals(diag: pd.DataFrame, cash: float, total_assets: float,
                  has_holdings: bool, has_targets: bool, rebalance_window: bool = False) -> list[dict]:
    """按 P0–P6 优先级生成行动清单，每只标的最多一条（高优先级覆盖低优先级）。

    rebalance_window: 是否处于季度再平衡检查窗口（3/6/9/12 月，见 rules_config.REBALANCE）。
    """
    rows = diag.to_dict("records")
    assigned: dict[str, dict] = {}

    def put(r: dict, priority: str, action: str, reason: str,
            amount: float | None = None, shares: float | None = None) -> None:
        code = r["code"]
        if code in assigned:
            return
        assigned[code] = {
            "code": code,
            "name": r.get("name"),
            "priority": priority,
            "action": action,
            "reason": reason,
            "suggested_amount": amount,
            "suggested_shares": shares,
        }

    def mkt_value(r: dict) -> float | None:
        if not has_holdings:
            return None
        mv = _num(r.get("market_value"))
        return mv if mv and mv > 0 else None

    # ---------------- P0 淘汰池 -> 建议清仓 ----------------
    for r in rows:
        if r.get("type") == C.TYPE_ELIMINATE:
            mv = mkt_value(r)
            reason = "标注为淘汰池"
            if mv:
                reason += f"，当前市值约 {mv:,.0f} 元"
            reason += "，建议清仓回收现金"
            put(r, "P0", "建议清仓", reason, round(mv, 2) if mv else None, None)

    # ---------------- P1 相关性>0.9 的重复配置 -> 合并 ----------------
    by_code = {r["code"]: r for r in rows}
    pairs = []
    seen_pairs: set[tuple[str, str]] = set()
    for r in rows:
        dc = r.get("dup_code")
        corr = _num(r.get("dup_corr"))
        if not dc or corr is None or corr <= C.CORR_WARN:
            continue
        key = tuple(sorted((str(r["code"]), str(dc))))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        a, b = r, by_code.get(dc)
        if b is None:
            continue
        if a.get("type") not in (C.TYPE_CORE, C.TYPE_SATELLITE):
            continue
        if b.get("type") not in (C.TYPE_CORE, C.TYPE_SATELLITE):
            continue
        pairs.append((corr, a, b))
    pairs.sort(key=lambda x: -x[0])
    dropped: set[str] = set()
    for corr, a, b in pairs:
        if a["code"] in dropped or b["code"] in dropped:
            continue
        keep, drop = _pick_keep(a, b, has_targets, has_holdings)
        if drop["code"] in assigned:  # 已被 P0 覆盖
            keep, drop = drop, keep
            if drop["code"] in assigned or drop["code"] in dropped:
                continue
        if drop["code"] in assigned:
            continue
        dropped.add(drop["code"])
        mv = mkt_value(drop)
        put(
            drop, "P1", "建议合并（清仓/减仓重复项）",
            f"与 {keep.get('name')}({keep.get('code')}) 相关性 {corr:.2f} > {C.CORR_WARN}，属重复配置，"
            f"建议合并（保留 {keep.get('name')}）",
            round(mv, 2) if mv else None, None,
        )

    # ---------------- P2 低配补仓 / P3 超配减仓 ----------------
    if has_holdings and has_targets:
        for r in rows:
            if r["code"] in assigned:
                continue
            dev = _num(r.get("deviation"))
            if dev is None:
                continue
            price = _num(r.get("price"))
            cur = _num(r.get("current_weight")) or 0.0
            tgt = _num(r.get("target_weight")) or 0.0
            status = r.get("status_tag")
            if dev <= -C.DEVIATION_WARN and status in ("低估", "合理"):
                # QDII 增持闸门：溢价 >3% 不补仓，交由 P4 替代锚闸门给出「暂停买入」
                if r.get("is_qdii") and (_num(r.get("premium_rate")) or 0.0) > RC.QDII_BUY_GATE["allow_max"]:
                    continue
                gap = -dev / 100.0 * total_assets
                amt = min(gap, max(cash, 0.0))
                shares = int(amt // (price * 100) * 100) if price and price > 0 else 0
                actual = round(shares * price, 2) if shares else 0.0
                pe_txt = f"PE分位 {_num(r.get('pe_pct')):.1f}%" if _num(r.get("pe_pct")) is not None else "PE分位 数据缺失"
                reason = (
                    f"当前权重 {cur:.1f}%，目标 {tgt:.1f}%，偏离 {dev:+.1f}%；{pe_txt}，状态「{status}」，建议补仓"
                )
                if shares == 0:
                    reason += f"（可用现金 {cash:,.0f} 元不足买入 1 手）"
                # QDII 分批执行：单批 ≤ 计划金额 1/batches，不宜一次性满仓（rules_config.QDII_BUY_GATE）
                if shares > 0 and r.get("is_qdii"):
                    gate = RC.QDII_BUY_GATE
                    plan = min(gap, max(cash, 0.0))
                    cap = plan * gate["batch_ratio"]
                    b_shares = int(cap // (price * 100) * 100)
                    if b_shares <= 0:
                        shares, actual = 0, 0.0
                        reason += (
                            f"；QDII 分批执行：单批上限（计划 {plan:,.0f} 元 ÷ {gate['batches']}）不足 1 手，本次不买"
                        )
                    elif b_shares < shares:
                        shares = b_shares
                        actual = round(shares * price, 2)
                        reason += (
                            f"；QDII 分批执行：本次为第 1 批，单批 ≤ 计划金额 1/{gate['batches']}"
                            f"（{actual:,.0f} 元），不宜一次性满仓"
                        )
                if rebalance_window:
                    reason += "；当前处于季度再平衡检查窗口（3/6/9/12月）"
                put(r, "P2", "建议补仓", reason, actual, shares)
            elif dev >= C.DEVIATION_WARN:
                amt = dev / 100.0 * total_assets
                if price and price > 0:
                    shares = int(amt // (price * 100) * 100)
                    if shares == 0:
                        shares = int(amt // price)
                    actual = round(shares * price, 2)
                else:
                    shares, actual = 0, round(amt, 2)
                reason = f"当前权重 {cur:.1f}%，目标 {tgt:.1f}%，超配 {dev:+.1f} 个百分点，建议减仓"
                if rebalance_window:
                    reason += "；当前处于季度再平衡检查窗口（3/6/9/12月）"
                put(r, "P3", "建议减仓", reason, actual, shares)

    # ---------------- 替代锚触发的建议（优先级 P3/P4；不得低于 P4，见 anchors.evaluate） ----------------
    for r in rows:
        if r["code"] in assigned:
            continue
        pri = r.get("anchor_priority")
        act = r.get("anchor_action")
        if pri in ("P0", "P1", "P2", "P3", "P4", "P6") and act:
            reason = r.get("anchor_reason") or r.get("anchor_judge") or "替代锚触发"
            put(r, pri, act, reason)

    # ---------------- P4 跨境溢价闸门（分级 2%/5%/8%；未配置替代锚的 QDII 兜底） ----------------
    for r in rows:
        if r["code"] in assigned or not r.get("is_qdii"):
            continue
        prem = _num(r.get("premium_rate"))
        tier = RC.premium_tier(prem)
        if tier and tier.get("action_priority") and tier.get("action"):
            put(
                r, tier["action_priority"], tier["action"],
                f"溢价率 {prem:.2f}% → {tier['level']}（{tier['desc']}）；净值日期 {r.get('nav_date') or '未知'}",
            )

    # ---------------- P5 红利股息率过低 -> 提示止盈 ----------------
    for r in rows:
        if r["code"] in assigned:
            continue
        if r.get("is_dividend"):
            div = _num(r.get("dividend_yield"))
            if div is not None and div < C.DIV_YIELD_HIGH:
                put(r, "P5", "提示止盈/暂停买入", f"股息率 {div:.2f}% < {C.DIV_YIELD_HIGH:.0f}% 阈值，红利类估值偏高")

    # ---------------- P6 持有/观察 ----------------
    for r in rows:
        if r["code"] in assigned:
            continue
        status = r.get("status_tag")
        dev = _num(r.get("deviation"))
        if r.get("anchor_name"):
            reason = f"替代锚「{r.get('anchor_name')}」：{r.get('anchor_judge') or '—'}"
        elif status == "数据缺失":
            reason = "关键估值数据缺失，需人工确认；不据此推断低估或高估"
        elif status == "规则待定":
            reason = "该品类不套用估值分位规则（商品/长债），人工判断"
        elif status == "现金管理":
            reason = "现金替代品种，按现金管理，不参与估值择时"
        elif status == "高估":
            reason = f"状态「高估」（估值分位 > {C.PE_PCT_EXTREME:.0f}%），考虑部分止盈"
        elif status == "偏高":
            reason = f"状态「偏高」（估值分位 > {C.PE_PCT_HIGH:.0f}%），暂停买入、持有观察"
        else:
            if status == "低估":
                reason = "状态「低估」"
                if dev is not None:
                    reason += f"，权重偏离 {dev:+.1f} 个百分点（未达 ±{C.DEVIATION_WARN:.0f}% 再平衡阈值）"
                reason += "，持有观察"
            elif status == "合理":
                reason = "状态「合理」"
                if dev is not None:
                    reason += f"，权重偏离 {dev:+.1f} 个百分点"
                reason += "，持有观察"
            else:
                reason = f"状态「{status}」，持有观察"
        put(r, "P6", "持有/观察", reason)

    out = sorted(assigned.values(), key=lambda s: (s["priority"], str(s["code"])))
    return out
