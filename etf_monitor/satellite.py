"""卫星轮动参考（独立 P7 分支：小仓位、强规则、慢频率，不覆盖核心仓 P0–P6）。

- 候选池 = satellite_pool 中未持仓 + 当前持仓中 pool_type=satellite 的标的
- 入场：
    * 流动性硬门槛（必过，不满足直接排除）：20日均成交额 >= liquidity_min_amount_yi
    * alpha 条件（需至少满足 entry_min_conditions 条，默认 2 即两条都要）：
        a) PE/PB 历史分位 < pe_pct_entry
        b) 近60日相对沪深300超额 > 0 或 20日涨幅排名前 top_n_trend（二选一）
  成交额不再与估值/趋势混算，避免高估值行业 ETF 仅凭流动性+短期动量入场。
- 出场（任一触发）：
    a) 估值分位 > pe_pct_exit -> 止盈
    b) 跌破20日均线 或 20日涨幅 <= ret20_exit_pct -> 止损
    c) 单行业浮盈 > exit_profit_pct -> 止盈半仓（与核心 P5 一致）
- 仓位约束：卫星总仓 <= max_satellite_weight_pct，单行业 <= max_single_industry_pct；
  超限输出「减至上限」建议，不新增买入；不参与核心仓偏离>5pp 再平衡。
- 输出 P7（卫星候选/调出），每只卫星标的最多一条；月度调仓，非日频信号。
"""

from __future__ import annotations

import pandas as pd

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


def _bool(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except Exception:
        pass
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "是")
    return bool(v)


def _industry(row: dict) -> str:
    code = str(row.get("code") or "")
    if code in RC.SATELLITE_INDUSTRY:
        return RC.SATELLITE_INDUSTRY[code]
    name = str(row.get("name") or "")
    for kw, ind in (
        ("消费", "消费"), ("医疗", "医疗"), ("医药", "医疗"), ("半导体", "半导体"), ("芯片", "半导体"),
        ("银行", "银行"), ("煤炭", "能源"), ("能源", "能源"), ("电力", "公用事业"), ("公用", "公用事业"),
        ("证券", "证券"), ("军工", "军工"), ("新能源", "新能源车"), ("光伏", "光伏"), ("人工智能", "AI"),
    ):
        if kw in name:
            return ind
    return "其他"


def _row_base(r: dict) -> dict:
    code = str(r.get("code") or "")
    shares = _num(r.get("shares")) or 0.0
    mv = _num(r.get("market_value")) or 0.0
    price = _num(r.get("price"))
    return {
        "code": code,
        "name": r.get("name") or (RC.SATELLITE_POOL_META.get(code, {}) or {}).get("name") or code,
        "industry": _industry(r),
        "held": shares > 0 or mv > 0,
        "shares": shares,
        "price": price,
        "market_value": mv,
        "current_weight": _num(r.get("current_weight")) or 0.0,
        "pnl_pct": _num(r.get("pnl_pct")),
        "pe_pct": _num(r.get("pe_pct")),
        "pb_pct": _num(r.get("pb_pct")),
        "avg_amount_20d": _num(r.get("avg_amount_20d")),
        "ret_20d": _num(r.get("ret_20d")),
        "ret_60d": _num(r.get("ret_60d")),
        "excess_60d": _num(r.get("excess_60d")),
        "above_ma20": _bool(r.get("above_ma20")),
        "pool_type": r.get("pool_type") or "satellite",
    }


def evaluate(diag: pd.DataFrame | None, candidates: pd.DataFrame | None,
             total_assets: float, pool_codes: list[str] | None = None,
             cfg: dict | None = None, cash: float | None = None) -> dict:
    """计算卫星轮动参考（P7）。返回结构化结果（可直接 JSON 序列化存 config）。

    cash: 当前可用现金。给定后，入场建议总额不超过可用现金（不假设未执行的卖出已成交），
    现金不足以买入 1 手时明确标注「暂缓入场」；None 时保持旧行为（仅校验仓位上限）。
    """
    cfg = dict(RC.SATELLITE_ROTATION if cfg is None else cfg)
    total = _num(total_assets) or 0.0
    avail_cash = max(_num(cash) or 0.0, 0.0) if cash is not None else None
    pool_codes = [str(c) for c in (pool_codes if pool_codes is not None else [])]

    # 合并候选池：未持仓（candidates）+ 持仓中 pool_type=satellite 的标的
    universe: dict[str, dict] = {}
    if candidates is not None and not candidates.empty:
        for r in candidates.to_dict("records"):
            code = str(r.get("code") or "")
            if code:
                universe[code] = _row_base(r)
    if diag is not None and not diag.empty:
        for r in diag.to_dict("records"):
            code = str(r.get("code") or "")
            if not code:
                continue
            if str(r.get("pool_type") or "") == "satellite" or code in pool_codes:
                base = _row_base(r)
                # 仅把持仓的 satellite 标的纳入（未持仓的由 candidates 提供）
                if base["held"]:
                    base["pool_type"] = "satellite"
                    universe[code] = base

    rows = list(universe.values())
    # 20日涨幅排名（仅在候选池内排名；缺失不参与）
    ranked = sorted([r for r in rows if r["ret_20d"] is not None], key=lambda x: -x["ret_20d"])
    rank_map = {r["code"]: i + 1 for i, r in enumerate(ranked)}

    # 卫星持仓行业暴露与总仓
    held_rows = [r for r in rows if r["held"]]
    sat_total_weight = round(sum(r["market_value"] for r in held_rows) / total * 100.0, 2) if total > 0 else 0.0
    ind_weight: dict[str, float] = {}
    for r in held_rows:
        ind_weight[r["industry"]] = round(ind_weight.get(r["industry"], 0.0) + (r["market_value"] / total * 100.0 if total > 0 else 0.0), 2)
    max_total = float(cfg["max_satellite_weight_pct"])
    max_ind = float(cfg["max_single_industry_pct"])

    signals: list[dict] = []
    assigned: set[str] = set()
    entry_candidates: list[dict] = []

    def add_signal(r: dict, action: str, reason: str, amount: float | None = None,
                   shares: float | None = None, kind: str = "") -> None:
        if r["code"] in assigned:
            return
        assigned.add(r["code"])
        signals.append({
            "code": r["code"], "name": r["name"], "priority": "P7",
            "action": action, "reason": reason,
            "suggested_amount": round(amount, 2) if amount else None,
            "suggested_shares": int(shares) if shares else None,
            "industry": r["industry"], "satellite_kind": kind,
        })

    # 1) 逐只评估出场 / 入场
    for r in rows:
        val_pct = r["pe_pct"] if r["pe_pct"] is not None else r["pb_pct"]
        a_ok = val_pct is not None and val_pct < float(cfg["pe_pct_entry"])
        # 成交额是流动性硬门槛（不满足直接排除），不与估值/趋势混算成 alpha 条件
        b_ok = r["avg_amount_20d"] is not None and r["avg_amount_20d"] >= float(cfg["liquidity_min_amount_yi"])
        rank = rank_map.get(r["code"])
        c_ok = (r["excess_60d"] is not None and r["excess_60d"] > 0) or (
            rank is not None and rank <= int(cfg["top_n_trend"])
        )
        r["rank_ret20"] = rank
        r["entry_conditions"] = {
            "估值分位": a_ok, "20日均成交额": b_ok, "趋势确认": c_ok,
        }
        # entry_count 只统计 alpha 条件（估值 + 趋势）；成交额单列为硬门槛
        alpha_count = int(a_ok) + int(c_ok)
        min_cond = int(cfg["entry_min_conditions"])
        r["entry_count"] = alpha_count
        r["liquidity_gate"] = b_ok
        r["entry_ok"] = bool(b_ok and alpha_count >= min_cond)
        r["single_side"] = bool(b_ok and alpha_count == 1 and min_cond >= 2)

        exits: list[str] = []
        if r["held"]:
            if val_pct is not None and val_pct > float(cfg["pe_pct_exit"]):
                exits.append(f"估值止盈：PE/PB分位 {val_pct:.1f}% > {float(cfg['pe_pct_exit']):.0f}%")
            if r["above_ma20"] is False or (r["ret_20d"] is not None and r["ret_20d"] <= float(cfg["ret20_exit_pct"])):
                parts = []
                if r["above_ma20"] is False:
                    parts.append(f"跌破{int(cfg['ma_window'])}日均线")
                if r["ret_20d"] is not None and r["ret_20d"] <= float(cfg["ret20_exit_pct"]):
                    parts.append(f"20日涨幅 {r['ret_20d']:+.2f}% ≤ {float(cfg['ret20_exit_pct']):.0f}%")
                exits.append("止损：" + "，".join(parts))
            if r["pnl_pct"] is not None and r["pnl_pct"] <= float(cfg["exit_loss_pct"]):
                exits.append(f"止损：浮亏 {r['pnl_pct']:.1f}% ≤ {float(cfg['exit_loss_pct']):.0f}%")
            if r["pnl_pct"] is not None and r["pnl_pct"] > float(cfg["exit_profit_pct"]):
                exits.append(f"止盈半仓：浮盈 {r['pnl_pct']:+.1f}% > {float(cfg['exit_profit_pct']):.0f}%")
        r["exit_reasons"] = exits

        if r["held"] and exits:
            stop_like = any(x.startswith("止损") for x in exits)
            val_like = any(x.startswith("估值止盈") for x in exits)
            profit_like = any(x.startswith("止盈半仓") for x in exits)
            half_sh = (int(r["shares"] // 2 // 100 * 100) if r["shares"] >= 200
                       else int(r["shares"] // 2))
            # 大幅浮盈 + 趋势破位：按「锁定收益」处理，止盈半仓而非全仓止损，
            # 避免动作叫「止损」、理由却写「止盈半仓」且份数不一致。
            if val_like:
                action, kind = "止盈（估值分位过高）", "exit_valuation"
                sh = r["shares"]
                reason = "；".join(exits)
            elif profit_like and stop_like:
                action, kind = "止盈半仓（趋势破位，锁定收益）", "exit_profit_trend"
                sh = half_sh
                reason = "；".join(exits) + "；浮盈已超过止盈线，按半仓锁定收益，不清仓"
            elif stop_like:
                action, kind = "止损（卫星调出）", "exit_stop"
                sh = r["shares"]
                reason = "；".join(exits)
            else:
                action, kind = "止盈半仓（浮盈>20%）", "exit_profit"
                sh = half_sh
                reason = "；".join(exits)
            amt = round(sh * r["price"], 2) if (sh and r["price"]) else None
            add_signal(r, action, reason, amt, sh, kind)
        elif (not r["held"]) and r.get("entry_ok"):
            entry_candidates.append(r)

    # 1.5) 入场候选按条件数/20日排名/超额排序，逐个分配剩余卫星总仓预算（总仓 ≤15%，单行业 ≤5%）
    entry_candidates.sort(
        key=lambda x: (-x["entry_count"], x.get("rank_ret20") if x.get("rank_ret20") is not None else 999,
                       -(x["excess_60d"] if x["excess_60d"] is not None else -999))
    )
    used_total_weight = sat_total_weight
    used_ind_weight = dict(ind_weight)
    used_entry_cash = 0.0
    for r in entry_candidates:
        rem_total_amt = max(max_total - used_total_weight, 0.0) / 100.0 * total
        ind_now = used_ind_weight.get(r["industry"], 0.0)
        rem_ind_amt = max(max_ind - ind_now, 0.0) / 100.0 * total
        rem_cash_amt = (max(avail_cash - used_entry_cash, 0.0)
                        if avail_cash is not None else None)
        amt = min(rem_total_amt, rem_ind_amt)
        if rem_cash_amt is not None:
            amt = min(amt, rem_cash_amt)
        cond_txt = "、".join(
            k for k, v in r["entry_conditions"].items() if v and k != "20日均成交额"
        )
        val_pct = r["pe_pct"] if r["pe_pct"] is not None else r["pb_pct"]
        lot_amt = (r["price"] or 0.0) * 100.0
        sh = int(amt // (r["price"] * 100) * 100) if (r["price"] and r["price"] > 0) else 0
        # 剩余预算不足 0.5pp 视为已达上限，避免碎仓；现金不足 1 手时明确暂缓
        if (amt > 0 and sh > 0 and total > 0
                and (max_total - used_total_weight) >= 0.5 and (max_ind - ind_now) >= 0.5):
            actual = round(sh * r["price"], 2)
            reason = (
                f"流动性硬门槛通过（20日均成交额 {r['avg_amount_20d']:.2f}亿 ≥ {float(cfg['liquidity_min_amount_yi']):.2f}亿），"
                f"alpha 条件满足 {r['entry_count']}/{int(cfg['entry_min_conditions'])} 条（{cond_txt}）；"
                f"估值分位 {val_pct if val_pct is not None else '数据缺失'}，"
                f"20日涨幅 {r['ret_20d'] if r['ret_20d'] is not None else '数据缺失'}%，"
                f"60日超额 {r['excess_60d'] if r['excess_60d'] is not None else '数据缺失'}pp；"
                f"仓位约束：卫星总仓 {used_total_weight:.1f}%/{max_total:.0f}%，{r['industry']}行业 {ind_now:.1f}%/{max_ind:.0f}%"
            )
            if rem_cash_amt is not None:
                reason += f"；可用现金约束：总额 {avail_cash:,.0f} 元，本次入场前剩余 {rem_cash_amt:,.0f} 元"
            add_signal(r, "卫星候选（入场）", reason, actual, sh, "entry")
            used_entry_cash += actual
            add_w = actual / total * 100.0 if total > 0 else 0.0
            used_total_weight += add_w
            used_ind_weight[r["industry"]] = round(used_ind_weight.get(r["industry"], 0.0) + add_w, 2)
        else:
            cash_short = (rem_cash_amt is not None and rem_cash_amt < lot_amt)
            if cash_short:
                blocked = (
                    f"可用现金 {rem_cash_amt:,.0f} 元（初始 {avail_cash:,.0f} 元）不足买入 1 手"
                    f"（约 {lot_amt:,.0f} 元），不新增买入（不假设尚未执行的卖出已成交）"
                )
            else:
                blocked = (
                    f"卫星总仓 {used_total_weight:.1f}%/{max_total:.0f}% "
                    f"或 {r['industry']} 行业 {ind_now:.1f}%/{max_ind:.0f}% 已达上限，不新增买入"
                )
            add_signal(
                r, "卫星候选（暂缓入场）",
                f"alpha 条件满足 {r['entry_count']}/{int(cfg['entry_min_conditions'])} 条（{cond_txt}），但{blocked}",
                None, None, "entry_blocked_cash" if cash_short else "entry_blocked",
            )

    # 1.6) 未通过门槛的显式说明（流动性硬门槛 / 单边信号 / 数据缺失，不做乐观推断）
    for r in rows:
        if r["held"] or r["code"] in assigned:
            continue
        if r.get("entry_ok") or not r.get("entry_count"):
            continue
        if r["avg_amount_20d"] is None:
            why = "20日均成交额数据缺失，流动性硬门槛无法确认，不入场（不推断）"
        elif not r.get("liquidity_gate"):
            why = (
                f"20日均成交额 {r['avg_amount_20d']:.2f}亿 < 硬门槛 "
                f"{float(cfg['liquidity_min_amount_yi']):.2f}亿，流动性不达标，直接排除"
            )
        else:
            why = (
                f"估值/趋势仅满足 1 条（单边信号），按「估值+趋势」双条件门槛不入场"
                f"（alpha 条件 {r['entry_count']}/{int(cfg['entry_min_conditions'])}）"
            )
        add_signal(r, "卫星候选（未通过门槛）", why, None, None, "entry_rejected")

    # 2) 仓位超限：总仓 > 上限 或 单行业 > 上限 -> 减至上限（仅对尚未分配 P7 的持仓标的）
    if total > 0 and held_rows:
        excess_total_amt = max(sat_total_weight - max_total, 0.0) / 100.0 * total
        if excess_total_amt > 0:
            for r in sorted(held_rows, key=lambda x: -x["market_value"]):
                if excess_total_amt <= 0:
                    break
                if r["code"] in assigned:
                    continue
                cut = min(r["market_value"], excess_total_amt)
                sh = int(cut // r["price"] / 100 * 100) if r["price"] and r["price"] > 0 else 0
                add_signal(
                    r, "减至上限（卫星总仓超限）",
                    f"卫星总仓 {sat_total_weight:.1f}% > 上限 {max_total:.0f}%，需减仓约 {cut:,.0f} 元至上限，不新增买入",
                    cut, sh or None, "reduce_total",
                )
                excess_total_amt -= cut
        for ind, w in ind_weight.items():
            if w <= max_ind:
                continue
            excess_amt = (w - max_ind) / 100.0 * total
            for r in sorted([x for x in held_rows if x["industry"] == ind], key=lambda x: -x["market_value"]):
                if excess_amt <= 0:
                    break
                if r["code"] in assigned:
                    continue
                cut = min(r["market_value"], excess_amt)
                sh = int(cut // r["price"] / 100 * 100) if r["price"] and r["price"] > 0 else 0
                add_signal(
                    r, "减至上限（单行业超限）",
                    f"{ind} 行业卫星仓 {w:.1f}% > 单行业上限 {max_ind:.0f}%，需减仓约 {cut:,.0f} 元至上限，不新增买入",
                    cut, sh or None, "reduce_industry",
                )
                excess_amt -= cut

    # 3) 缺失提示（§5）
    missing_notes: list[str] = []
    for r in rows:
        miss = []
        if r["pe_pct"] is None and r["pb_pct"] is None:
            miss.append("PE/PB分位缺失")
        if r["avg_amount_20d"] is None:
            miss.append("20日均成交额缺失")
        if r["ret_20d"] is None:
            miss.append("20日涨幅缺失")
        if miss:
            missing_notes.append(f"{r['code']} {r['name']}：{'、'.join(miss)}，数据缺失，不据此推断")

    rows_out = []
    for r in rows:
        rows_out.append({
            "code": r["code"], "name": r["name"], "industry": r["industry"], "held": r["held"],
            "weight_pct": round(r["market_value"] / total * 100.0, 2) if total > 0 else 0.0,
            "pnl_pct": r["pnl_pct"], "pe_pct": r["pe_pct"], "pb_pct": r["pb_pct"],
            "avg_amount_20d": r["avg_amount_20d"], "ret_20d": r["ret_20d"], "ret_60d": r["ret_60d"],
            "excess_60d": r["excess_60d"], "above_ma20": r["above_ma20"],
            "rank_ret20": r.get("rank_ret20"), "entry_count": r["entry_count"],
            "liquidity_gate": r.get("liquidity_gate"), "entry_ok": r.get("entry_ok"),
            "single_side": r.get("single_side"),
            "entry_conditions": r["entry_conditions"], "exit_reasons": r["exit_reasons"],
        })

    industry_rows = [
        {"industry": ind, "weight_pct": w, "limit_pct": max_ind, "over": w > max_ind}
        for ind, w in sorted(ind_weight.items(), key=lambda x: -x[1])
    ]
    enabled = bool(rows)
    return {
        "enabled": enabled,
        "frequency": cfg.get("rebalance_frequency", "monthly"),
        "monthly_note": "本月卫星轮动参考（月度调仓，非日频信号）",
        "total_weight_pct": sat_total_weight,
        "total_limit_pct": max_total,
        "single_industry_limit_pct": max_ind,
        "cash_available": avail_cash,
        "entry_cash_used": round(used_entry_cash, 2),
        "industry_exposure": industry_rows,
        "rows": rows_out,
        "signals": signals,
        "missing_notes": missing_notes,
        "cfg": {k: cfg.get(k) for k in (
            "entry_min_conditions", "exit_profit_pct", "exit_loss_pct", "trend_lookback_days",
            "top_n_trend", "liquidity_min_amount_yi", "pe_pct_entry", "pe_pct_exit",
            "ret20_exit_pct", "ma_window", "excess_lookback_days",
        )},
    }
