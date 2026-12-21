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
        tier = RC.premium_tier(premium)  # 分级：>=10% 放弃 / >=8% 观望 / >5% 高溢价警告 / >2% 溢价关注
        if tier and tier.get("level") and tier["level"] != RC.PREMIUM_NORMAL_LEVEL:
            tags.append(tier["level"])
    dup_corr = _num(row.get("dup_corr"))
    if dup_corr is not None and dup_corr > C.CORR_WARN:
        tags.append("重复配置")
    if row.get("stop_loss"):
        tags.append("止损→淘汰池")
    if str(row.get("pool_type") or "") == "satellite" and "卫星池" not in tags:
        tags.append("卫星池")
    return status, tags


_STATUS_RANK = {"低估": 0, "合理": 1, "偏高": 2, "高估": 3}


def liquidity_tip(avg_amount_20d: float | None) -> str | None:
    """流动性差 ETF 拆分多日提示（20日均成交额，单位亿元）。

    < low_amount_yi：流动性偏低，建议拆分多日交易；
    < split_amount_yi：建议分 2~3 日执行；其余/缺失不提示。
    """
    v = _num(avg_amount_20d)
    if v is None:
        return None
    if v < RC.LIQUIDITY_TIP["low_amount_yi"]:
        return f"该ETF日均成交额偏低（{v:.2f}亿），建议拆分多日交易"
    if v < RC.LIQUIDITY_TIP["split_amount_yi"]:
        return f"日均成交额 {v:.2f}亿，建议分2~3日执行"
    return None


def _pick_keep(a: dict, b: dict, has_targets: bool, has_holdings: bool) -> tuple[dict, dict, str]:
    """重复配置取舍：权重 -> 估值 -> 费率 -> 代码稳定性。返回 (保留, 清仓, 依据说明)。"""
    # 1) 权重：有目标权重时先比目标权重，否则比当前权重
    if has_targets:
        aw, bw = _num(a.get("target_weight")) or 0.0, _num(b.get("target_weight")) or 0.0
        if abs(aw - bw) > 1e-9:
            basis = f"权重：目标权重 {aw:.1f}% vs {bw:.1f}%"
            return (a, b, basis) if aw > bw else (b, a, basis)
    acw, bcw = _num(a.get("current_weight")) or 0.0, _num(b.get("current_weight")) or 0.0
    if abs(acw - bcw) > 1e-9:
        basis = f"权重：当前权重 {acw:.2f}% vs {bcw:.2f}%"
        return (a, b, basis) if acw > bcw else (b, a, basis)
    # 2) 估值：PE 分位低者保留；缺失时按状态排序（低估 > 合理 > 偏高 > 高估）
    ape, bpe = _num(a.get("pe_pct")), _num(b.get("pe_pct"))
    if ape is not None and bpe is not None and abs(ape - bpe) > 1e-9:
        basis = f"估值：PE分位 {ape:.1f}% vs {bpe:.1f}%（更低者保留）"
        return (a, b, basis) if ape < bpe else (b, a, basis)
    asr = _STATUS_RANK.get(str(a.get("status_tag") or ""), 9)
    bsr = _STATUS_RANK.get(str(b.get("status_tag") or ""), 9)
    if asr != bsr:
        basis = f"估值：状态「{a.get('status_tag') or '—'}」vs「{b.get('status_tag') or '—'}」"
        return (a, b, basis) if asr < bsr else (b, a, basis)
    # 3) 费率：综合费率低者保留
    af, bf = _num(a.get("fee_rate")), _num(b.get("fee_rate"))
    if af is not None and bf is not None and abs(af - bf) > 1e-9:
        basis = f"费率：综合费率 {af:.2f}% vs {bf:.2f}%（更低者保留）"
        return (a, b, basis) if af < bf else (b, a, basis)
    # 4) 稳定性兜底：代码小者保留
    basis = "权重/估值/费率均相同，按代码稳定性保留"
    return (a, b, basis) if str(a.get("code")) <= str(b.get("code")) else (b, a, basis)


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
        # 流动性差 ETF 拆分多日提示：仅在带金额建议时追加（流动性提示在前，不改变优先级与理由口径）
        if amount:
            tip = liquidity_tip(r.get("avg_amount_20d"))
            if tip:
                reason = f"{reason}；{tip}"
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

    # ---------------- P0 淘汰池 / 止损清仓 ----------------
    for r in rows:
        mv = mkt_value(r)
        pnl = _num(r.get("pnl_pct"))
        w = _num(r.get("current_weight"))
        loss_hit = bool(r.get("stop_loss")) or (
            pnl is not None and pnl <= RC.STOP_LOSS["loss_pct"]
            and w is not None and w < RC.STOP_LOSS["weight_max"]
        )
        if r.get("type") == C.TYPE_ELIMINATE:
            reason = "标注为淘汰池"
            if mv:
                reason += f"，当前市值约 {mv:,.0f} 元"
            reason += "，建议清仓回收现金"
            put(r, "P0", "建议清仓", reason, round(mv, 2) if mv else None, None)
        elif loss_hit and (r.get("shares") or 0) > 0:
            pnl_txt = f"{pnl:.1f}%" if pnl is not None else "未知"
            w_txt = f"{w:.2f}%" if w is not None else "未知"
            reason = (
                f"浮亏 {pnl_txt}（≤{RC.STOP_LOSS['loss_pct']:.0f}%）且当前权重 {w_txt}（<{RC.STOP_LOSS['weight_max']:.0f}%），"
                "触发止损规则：自动并入淘汰池，建议清仓回收现金（不占用 P2 补仓）"
            )
            if mv:
                reason += f"；当前市值约 {mv:,.0f} 元"
            put(r, "P0", "建议清仓（止损）", reason, round(mv, 2) if mv else None, None)

    # ---------------- P1 相关性>0.9 的重复配置 -> 留哪只/清哪只（依据：权重 -> 估值 -> 费率） ----------------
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
        pairs.append((corr, a, b))
    pairs.sort(key=lambda x: -x[0])
    dropped: set[str] = set()
    keep_notes: dict[str, list[str]] = {}
    for corr, a, b in pairs:
        ca, cb = a["code"], b["code"]
        # 其中一只已被 P0/P1 处置：另一只保留，并记录结论（保证每对都有「留/清」结论）
        if ca in assigned or cb in assigned:
            kept, gone = (b, a) if ca in assigned else (a, b)
            keep_notes.setdefault(kept["code"], []).append(
                f"与 {gone.get('name')}({gone['code']}) 相关性 {corr:.2f} > {C.CORR_WARN} → 保留本只"
                f"（{gone['code']} 已由 {assigned[gone['code']]['priority']} 处置）"
            )
            continue

        # ---- 保护规则（不参与自动 P1 清仓）：人工保护名单 + 角色保护（成长矛不与宽基互清）----
        protect_reasons: list[str] = []
        if ca in RC.PROTECT_CODES or cb in RC.PROTECT_CODES:
            protect_reasons.append(f"人工保护名单（{'/'.join(RC.PROTECT_CODES)}）")
        a_g, b_g = ca in RC.ROLE_GROWTH, cb in RC.ROLE_GROWTH
        a_b, b_b = ca in RC.ROLE_BROAD, cb in RC.ROLE_BROAD
        if (a_g and b_b) or (b_g and a_b):
            protect_reasons.append("角色保护（成长矛不与宽基互清）")
        if protect_reasons:
            for x, y in ((a, b), (b, a)):
                keep_notes.setdefault(x["code"], []).append(
                    f"与 {y.get('name')}({y['code']}) 相关性 {corr:.2f} > {C.CORR_WARN} → "
                    f"{' + '.join(protect_reasons)}，跳过 P1，持有观察"
                )
            continue

        keep, drop, basis = _pick_keep(a, b, has_targets, has_holdings)
        dpnl = _num(drop.get("pnl_pct"))
        mv = mkt_value(drop)
        dropped.add(drop["code"])
        # ---- 盈利止盈优先：重复项浮盈 >20% -> P5 止盈减半（不清仓）；浮盈 0~20% -> P1 重复+盈利止盈 ----
        if dpnl is not None and dpnl > RC.PROFIT_TAKE_PCT:
            sh = _num(drop.get("shares")) or 0.0
            half = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
            amt = round(half * (_num(drop.get("price")) or 0.0), 2) if half else None
            reason = (
                f"与 {keep.get('name')}({keep['code']}) 相关性 {corr:.2f} > {C.CORR_WARN}，属重复配置；"
                f"浮盈 {dpnl:+.1f}% > {RC.PROFIT_TAKE_PCT:.0f}%，按「盈利止盈优先」处理：不清仓，"
                f"建议止盈减半（约 {half:,} 份），保留 {keep.get('name')}({keep['code']})；依据：{basis}"
            )
            put(drop, "P5", "止盈减半（重复+盈利止盈）", reason, amt, half or None)
            keep_notes.setdefault(keep["code"], []).append(
                f"与 {drop.get('name')}({drop['code']}) 相关性 {corr:.2f} > {C.CORR_WARN} → "
                f"{drop['code']} 浮盈 {dpnl:+.1f}% > {RC.PROFIT_TAKE_PCT:.0f}%，走 P5 止盈减半（不清仓），保留本只"
            )
        elif dpnl is not None and dpnl > 0:
            put(
                drop, "P1", "建议合并（重复+盈利止盈）",
                f"与 {keep.get('name')}({keep['code']}) 相关性 {corr:.2f} > {C.CORR_WARN}，属重复配置；"
                f"浮盈 {dpnl:+.1f}%（≤{RC.PROFIT_TAKE_PCT:.0f}%），按「重复+盈利止盈」处理 → "
                f"保留 {keep.get('name')}({keep['code']})，止盈清仓 {drop.get('name')}({drop['code']})；依据：{basis}",
                round(mv, 2) if mv else None, None,
            )
            keep_notes.setdefault(keep["code"], []).append(
                f"与 {drop.get('name')}({drop['code']}) 相关性 {corr:.2f} > {C.CORR_WARN} → "
                f"保留本只，止盈清仓 {drop['code']}（重复+盈利止盈，依据：{basis}）"
            )
        else:
            put(
                drop, "P1", "建议合并（清仓重复项）",
                f"与 {keep.get('name')}({keep['code']}) 相关性 {corr:.2f} > {C.CORR_WARN}，属重复配置 → "
                f"保留 {keep.get('name')}({keep['code']})，清仓 {drop.get('name')}({drop['code']})；依据：{basis}",
                round(mv, 2) if mv else None, None,
            )
            keep_notes.setdefault(keep["code"], []).append(
                f"与 {drop.get('name')}({drop['code']}) 相关性 {corr:.2f} > {C.CORR_WARN} → 保留本只，清仓 {drop['code']}（依据：{basis}）"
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
                # QDII 分批计划信息（供 execution_batches 建批次：plan_batches=3、batch_amount=计划金额/3）
                if r.get("is_qdii") and shares > 0:
                    gate = RC.QDII_BUY_GATE
                    plan = round(min(gap, max(cash, 0.0)), 2)
                    assigned[r["code"]]["plan_batches"] = gate["batches"]
                    assigned[r["code"]]["plan_amount"] = plan
                    assigned[r["code"]]["batch_amount"] = round(plan / gate["batches"], 2)
            elif dev >= C.DEVIATION_WARN:
                amt = dev / 100.0 * total_assets
                if price and price > 0:
                    shares = int(amt // (price * 100) * 100)
                    if shares == 0:
                        shares = int(amt // price)
                    actual = round(shares * price, 2)
                else:
                    shares, actual = 0, round(amt, 2)
                if tgt <= 0:
                    action = "建议清仓（目标权重 0%）"
                    reason = f"当前权重 {cur:.1f}%，目标 0.0%，超配 {dev:+.1f} 个百分点（目标权重为 0）→ 建议清仓"
                else:
                    action = "建议减仓"
                    reason = f"当前权重 {cur:.1f}%，目标 {tgt:.1f}%，超配 {dev:+.1f} 个百分点，建议减仓"
                if rebalance_window:
                    reason += "；当前处于季度再平衡检查窗口（3/6/9/12月）"
                put(r, "P3", action, reason, actual, shares)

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
        kn = keep_notes.get(r["code"])
        if kn:
            reason = f"{reason}；重复配置结论：{'；'.join(kn)}"
        put(r, "P6", "持有/观察", reason)

    out = sorted(assigned.values(), key=lambda s: (s["priority"], str(s["code"])))
    return out
