"""Markdown 日报导出（PRD §9）。"""

from __future__ import annotations

import json
from datetime import datetime

import pandas as pd

from . import config as C
from . import grid as G
from . import portfolio as P
from . import rules_config as RC
from . import storage as S


def _fmt(v, nd: int = 2, suffix: str = "") -> str:
    if v is None:
        return "数据缺失"
    try:
        if pd.isna(v):
            return "数据缺失"
    except Exception:
        pass
    try:
        return f"{float(v):.{nd}f}{suffix}"
    except Exception:
        return str(v)


def _table(df: pd.DataFrame, headers: list[str]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join(str(x) for x in r.tolist()) + " |")
    return "\n".join(lines)


def _num(v):
    try:
        if v is None or pd.isna(v):
            return None
        return float(v)
    except Exception:
        return None


def _d(v, nd: int = 2, suffix: str = "") -> str:
    n = _num(v)
    return "—" if n is None else f"{n:.{nd}f}{suffix}"


def _mark(ok) -> str:
    return "✅" if ok is True else "❌" if ok is False else "—"


def _weekday(d: str) -> str:
    try:
        return "周" + "一二三四五六日"[datetime.strptime(str(d)[:10], "%Y-%m-%d").weekday()]
    except Exception:
        return ""


def _date_wd(d) -> str:
    s = str(d)[:10]
    w = _weekday(s)
    return f"{s}（{w}）" if w else s


def _state_icon(ms: dict) -> str:
    return {"down": "🔴", "up": "🟢", "range": "🟡", "neutral": "⚪"}.get(
        str(ms.get("state") or ""), "⚪")


def _load_market_state() -> dict | None:
    raw = S.get_config("market_state")
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return None


_FW_OVERVIEW = [
    ("518680", "商品·黄金", "commodity"),
    ("513920", "港股红利·份额流", "flow"),
    ("511360", "类现金·carry", "cash"),
    ("510500", "宽基·中证500", "broad"),
    ("515070", "行业主题·AI", "sector"),
    ("510300", "蓝筹宽基·沪深300", "bluechip"),
    ("159915", "成长宽基·创业板", "growth"),
    ("159920", "港股宽基·恒生", "hangseng"),
]


def _framework_overview(diag: pd.DataFrame, signals: list[dict]) -> list[dict]:
    """买卖点框架一屏总览（复用 rules 中权威判定函数，避免与明细表口径漂移）。"""
    from . import rules as _R

    recs = {str(r.get("code")): r for r in diag.to_dict("records")} if not diag.empty else {}
    sig_map: dict[str, dict] = {}
    for s in signals or []:
        p, c = str(s.get("priority") or ""), str(s.get("code") or "")
        if p in ("P0", "P1", "P2", "P3", "P4", "P5") and c not in sig_map:
            sig_map[c] = s
    out_rows: list[dict] = []
    for code, label, key in _FW_OVERVIEW:
        r = recs.get(code)
        if r is None:
            continue
        buy_ok, exit_v = None, None
        try:
            buy_ok, _ = getattr(_R, f"{key}_buy_gate_verdict")(r)
        except Exception:
            buy_ok = None
        try:
            exit_v = getattr(_R, f"{key}_exit_verdict")(r)
        except Exception:
            exit_v = None
        sg = sig_map.get(code)
        out_rows.append({
            "code": code, "name": r.get("name"), "label": label,
            "buy": buy_ok,
            "exit": (exit_v[0].replace("建议", "", 1) if exit_v else None),
            "action": (f"{sg.get('priority')} {sg.get('action')}" if sg else "持有 / 观察"),
        })
    return out_rows


def _p3_override_notes(diag: pd.DataFrame, signals: list[dict], codes: set[str] | None = None) -> list[str]:
    """P3 目标权重归零清仓对 §6 买卖点框架的覆盖提醒（报告与页面共用）。"""
    names = {str(r.get("code")): r.get("name") for r in diag.to_dict("records")} if not diag.empty else {}
    hit: list[str] = []
    for s in signals or []:
        if str(s.get("priority")) != "P3" or "目标权重 0%" not in str(s.get("action") or ""):
            continue
        code = str(s.get("code"))
        if codes is not None and code not in codes:
            continue
        sec = RC.FRAMEWORK_SECTION_BY_CODE.get(code)
        if sec:
            hit.append(f"{code} {names.get(code, s.get('name') or '')}（{sec}）")
    if not hit:
        return []
    return [
        "> ⚠️ **P3 清仓覆盖提醒**：" + "、".join(hit) + " 的目标权重为 0%，"
        "§4 的「P3 建议清仓（目标权重 0%）」为组合层执行指令，**优先于对应 §6 买卖点框架的全部买点与卖点判定**；"
        "即使框架买点全部满足，也不得据此加仓或暂缓清仓。如需按框架管理现有持仓，"
        "请先在配置表设置目标权重并重新刷新数据。"
    ]


def build_markdown(diag: pd.DataFrame, signals: list[dict], total_assets: float, cash: float,
                   warnings: list[str] | None = None, refresh_time: str | None = None) -> str:
    warnings = warnings or []
    data_date = str(diag["data_date"].dropna().max()) if not diag.empty and diag["data_date"].notna().any() else "未知"
    refresh_time = refresh_time or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mv_col = diag["market_value"] if "market_value" in diag.columns else pd.Series([0.0] * len(diag))
    total_mv = float(pd.to_numeric(mv_col, errors="coerce").fillna(0).sum()) if not diag.empty else 0.0
    position = (total_mv / total_assets * 100.0) if total_assets and total_assets > 0 else None

    out: list[str] = []
    snapshot_date = str(S.get_config("snapshot_date", "") or refresh_time[:10])
    market_data_date = str(S.get_config("market_data_date", "") or data_date)
    ms = _load_market_state()
    ps = P.summarize(diag, total_assets, cash)
    bs = S.batch_stats()
    alerts = P.health_alerts(ps)
    fw_rows = _framework_overview(diag, signals)

    # ---------------- 标题与日期口径 ----------------
    out.append("# ETF 核心卫星监控日报\n")
    out.append(
        f"> **报告生成**　{refresh_time} {_weekday(refresh_time[:10])}　｜　"
        f"**行情基准**　{_date_wd(market_data_date)}收盘　｜　"
        f"**持仓快照**　{_date_wd(snapshot_date)}"
    )
    if snapshot_date != market_data_date:
        out.append(
            f">\n> ⚠️ **日期口径**：价格 / 净值 / 技术指标取 {market_data_date} 收盘；"
            f"持仓与权重取 {snapshot_date} 快照；市场状态、主力资金、盘中快照为 {snapshot_date} 最新可得。"
            "跨日数据在表内单独标注日期，不跨日混算。"
        )
    else:
        out.append(">\n> 日期口径：行情、快照与报告生成日一致。")
    out.append("")

    # ---------------- 1. 报告摘要 ----------------
    out.append("## 1. 报告摘要\n")
    if ms and ms.get("ok"):
        ms_txt = (f"{_state_icon(ms)} **{ms.get('label')}** ｜ 30日 {ms.get('ret30', 0):+.2f}% · "
                  f"60日 {ms.get('ret60', 0):+.2f}% → {ms.get('advice')}")
    else:
        ms_txt = "数据缺失（刷新数据后生成）"
    prio_counts: dict[str, int] = {}
    for s in signals or []:
        p = str(s.get("priority") or "")
        if p and p != "P6":
            prio_counts[p] = prio_counts.get(p, 0) + 1
    watch_n = sum(1 for s in signals or [] if str(s.get("priority")) == "P6")
    act_txt = " ｜ ".join(f"{p} ×{prio_counts[p]}" for p in sorted(prio_counts))
    if watch_n:
        act_txt = (act_txt + f" ｜ 另 P6 观察 ×{watch_n}") if act_txt else f"P6 观察 ×{watch_n}"
    fw_ok = [x for x in fw_rows if x["buy"] is True]
    if fw_rows:
        if fw_ok:
            ok_txt = "、".join(f"{x['code']} {x['label']}" for x in fw_ok)
            fw_txt = (f"{len(fw_rows)} 只框架标的：{len(fw_ok)} 只条件满足（{ok_txt}）"
                      f"｜ 其余 {len(fw_rows) - len(fw_ok)} 只未满足")
        else:
            fw_txt = f"{len(fw_rows)} 只框架标的：买点均未满足"
    else:
        fw_txt = "—"
    risk_parts: list[str] = []
    if position is not None and position > 90:
        risk_parts.append(f"仓位 {position:.1f}% 接近满仓")
    if ps.get("cash_pct") is not None and ps.get("target_cash_pct"):
        gap = ps["cash_pct"] - ps["target_cash_pct"]
        if gap < 0:
            risk_parts.append(f"现金低于目标 {abs(gap):.1f}pp")
    if ps.get("count", 0) > 8:
        risk_parts.append(f"持仓 {ps['count']} 只偏多")
    if ps.get("missing_count", 0) > 0:
        risk_parts.append(f"{ps['missing_count']} 只关键估值缺失")
    out.append("| 维度 | 结论 |")
    out.append("|---|---|")
    out.append(f"| 市场状态 | {ms_txt} |")
    out.append(
        f"| 账户仓位 | 总资产 {total_assets:,.2f} 元 ｜ 仓位 {_fmt(position, 1, '%')} ｜ "
        f"现金 {cash:,.2f} 元（{_fmt(ps.get('cash_pct'), 1, '%')}）｜ "
        f"浮动盈亏 {ps['pnl_amount']:,.2f} 元（{_fmt(ps.get('pnl_pct'), 2, '%')}） |"
    )
    out.append(f"| 待执行动作 | {act_txt or '无'}（明细见 §4） |")
    urgent = [s for s in (signals or []) if str(s.get("priority")) in ("P0", "P1")]
    rebal = [s for s in (signals or []) if str(s.get("priority")) == "P3"]
    top_parts: list[str] = []
    if urgent:
        top_parts.append("；".join(f"{u.get('priority')} {u.get('code')} {u.get('action')}" for u in urgent[:2]))
    if rebal:
        top_parts.append("P3 目标权重归零清仓：" + "、".join(str(u.get("code")) for u in rebal))
    if top_parts:
        out.append("| 首要动作 | " + " ｜ ".join(top_parts) + " |")
    out.append(f"| 买点机会 | {fw_txt}（明细见 §6.1） |")
    out.append(f"| 主要风险 | {'；'.join(risk_parts) if risk_parts else '未触发组合风险提示'} |")
    out.append(f"| 数据完整性 | 关键估值缺失 {ps.get('missing_count', 0)} 只 ｜ 主锚降级 {ps.get('degraded_count', 0)} 只（见 §9） |")
    out.append("")

    # ---------------- 2. 市场状态 ----------------
    out.append("## 2. 市场状态\n")
    if ms and ms.get("ok"):
        out.append(
            f"> {_state_icon(ms)} **{ms.get('label') or '未知'}**　·　三势战法（{ms.get('index_name') or '多指数加权'}）"
            f"　·　数据日期 {ms.get('date') or snapshot_date}\n>\n"
            f"> **策略建议**：{ms.get('advice') or '—'}　（{ms.get('note') or '仅作配置提示，不构成买卖指令'}）"
        )
        out.append("")
        out.append("| 30日涨幅 | 30日振幅 | 60日涨幅 | 下跌权重占比 | 连续下跌天数 |")
        out.append("|---:|---:|---:|---:|---:|")
        out.append(
            f"| {float(ms.get('ret30') or 0):+.2f}% | {float(ms.get('amp30') or 0):.2f}% | "
            f"{float(ms.get('ret60') or 0):+.2f}% | {float(ms.get('down_weight_share') or 0) * 100:.0f}% | "
            f"{ms.get('down_days', '—')} |"
        )
        comps = ms.get("components") or []
        if comps:
            out.append("")
            out.append("| 成分指数 | 权重 | 收盘（日期） | 30日 | 60日 | 状态 |")
            out.append("|---|---:|---:|---:|---:|---|")
            for c in comps:
                out.append(
                    f"| {c.get('name') or '—'} | {float(c.get('weight') or 0) * 100:.0f}% | "
                    f"{float(c.get('close') or 0):,.2f}（{c.get('date') or '—'}） | "
                    f"{float(c.get('ret30') or 0):+.2f}% | {float(c.get('ret60') or 0):+.2f}% | "
                    f"{'🔴 下跌' if c.get('down') else '正常'} |"
                )
            dates: dict[str, list[str]] = {}
            for c in comps:
                dates.setdefault(str(c.get("date") or "—"), []).append(str(c.get("name") or "—"))
            if len(dates) > 1:
                dt_txt = "；".join(f"{'/'.join(v)} {k}" for k, v in sorted(dates.items()))
                out.append("")
                out.append(f"> 注：成分指数更新日期不一致（{dt_txt}），各自取最新可得收盘计算，未做对齐插值。")
        if ms.get("missing"):
            out.append("")
            out.append("> 数据缺失成分：" + "、".join(str(x) for x in ms.get("missing") or []))
    else:
        out.append("> 市场状态数据缺失（刷新数据后生成）。")
    out.append("")

    # ---------------- 3. 账户概况与组合体检 ----------------
    out.append("## 3. 账户概况与组合体检\n")
    out.append("| 项目 | 数值 | 说明 |")
    out.append("|---|---:|---|")
    out.append(f"| 账户总资产 | {total_assets:,.2f} 元 | 录入值 |")
    out.append(f"| 持仓市值 | {total_mv:,.2f} 元 | 最新持仓快照，持仓 {ps['held_count']} 只 |")
    cash_note = f"占总资产 {_fmt(ps.get('cash_pct'), 1, '%')}"
    if ps.get("target_cash_pct"):
        cash_note += f"，目标 {ps['target_cash_pct']:.1f}%"
    out.append(f"| 可用现金 | {cash:,.2f} 元 | {cash_note} |")
    out.append(f"| 总仓位 | {_fmt(position, 1, '%')} | 持仓市值 / 总资产 |")
    out.append(
        f"| 浮动盈亏 | {ps['pnl_amount']:,.2f} 元 | {_fmt(ps.get('pnl_pct'), 2, '%')}；"
        f"前三大集中度 {_fmt(ps.get('top3_pct'), 1, '%')}；重复配置 {ps.get('dup_pairs', 0)} 对 |"
    )
    out.append(
        f"| 再平衡 | 偏离目标 >{ps['deviation_pp']:.0f}pp 触发 | "
        f"季度窗口 {'/'.join(str(m) for m in ps['rebalance_months'])} 月；"
        f"本期在窗口：{'是' if ps.get('rebalance_window') else '否'} |"
    )
    out.append("")
    out.append(
        f"- 批次跟踪：进行中批次 {bs['active_count']} 条（待执行 {bs['pending_count']} / 进行中 {bs['running_count']}，"
        f"已完成 {bs['done_count']}）；累计已执行金额 {bs['executed_amount']:,.2f} 元"
    )
    if alerts:
        out.append("")
        out.append("**组合体检提示**")
        out.append("")
        for a in alerts:
            out.append(f"- ⚠️ {a}")
    out.append("")

    # ---------------- 4. 行动清单 ----------------
    out.append("## 4. 行动清单（按优先级）\n")
    out.extend(_p3_override_notes(diag, signals))
    if signals:
        out.append("")
    if not signals:
        out.append("（无）\n")
    else:
        order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "P4": 4, "P5": 5, "P6": 6, "P7": 7}
        for s in sorted(signals, key=lambda x: order.get(str(x.get("priority")), 9)):
            amt = s.get("suggested_amount")
            sh = s.get("suggested_shares")
            exec_txt = "—"
            if amt:
                exec_txt = f"{amt:,.0f} 元"
                if sh:
                    exec_txt += f"（约 {int(sh)} 份）"
            out.append(f"- **[{s.get('priority')}] {s.get('code')} {s.get('name')} · {s.get('action')}**")
            out.append(f"    - 理由：{s.get('reason')}")
            out.append(f"    - 执行：{exec_txt} ｜ 批次：{S.batch_status_text(s)}")
        out.append("")

    # ---------------- 5. 持仓诊断 ----------------
    out.append("## 5. 持仓诊断\n")
    if diag.empty:
        out.append("（无数据）\n")
    else:
        recs = diag.to_dict("records")
        recs_sorted = sorted(recs, key=lambda r: -(_num(r.get("current_weight")) or 0.0))

        out.append("### 5.1 持仓总览\n")
        out.append("| 代码 | 名称 | 权重 / 目标 | 偏离 | 盈亏 | PE / 分位 | 股息率 | 溢价率 | RSI6 / 14 | 状态 | 标签 |")
        out.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|")
        for r in recs_sorted:
            cur, tgt, dev = (_num(r.get(k)) for k in ("current_weight", "target_weight", "deviation"))
            pnl, pe, pep = _num(r.get("pnl_pct")), _num(r.get("pe")), _num(r.get("pe_pct"))
            rsi6, rsi14, prem = _num(r.get("rsi6")), _num(r.get("rsi14")), _num(r.get("premium_rate"))
            div = _num(r.get("dividend_yield"))
            w_txt = f"{cur:.1f}% / {tgt:.1f}%" if cur is not None and tgt is not None else "—"
            dev_txt = f"{dev:+.1f}pp" if dev is not None else "—"
            pnl_txt = f"{pnl:+.2f}%" if pnl is not None else "—"
            pe_txt = f"{pe:.2f} / {pep:.1f}%" if pe is not None and pep is not None else "—"
            div_txt = f"{div:.2f}%" if div is not None else "—"
            if prem is None:
                prem_txt = "—"
            else:
                prem_txt = f"{prem:.3f}%" if abs(prem) < 0.05 else f"{prem:.2f}%"
                grade = r.get("premium_grade")
                rank = _num(r.get("premium_rank_1y"))
                if grade:
                    prem_txt += f"（{grade}" + (f"·{rank:.1f}%分位）" if rank is not None else "）")
            rsi_txt = f"{rsi6:.1f} / {rsi14:.1f}" if rsi6 is not None and rsi14 is not None else "—"
            tags_txt = "、".join(r.get("tags") or []) or "—"
            out.append(
                f"| {r.get('code')} | {r.get('name')} | {w_txt} | {dev_txt} | {pnl_txt} | {pe_txt} | "
                f"{div_txt} | {prem_txt} | {rsi_txt} | {r.get('status_tag') or '—'} | {tags_txt} |"
            )
        out.append("")
        out.append(
            "> 权重按总资产计算，偏离 = 当前权重 − 目标权重；溢价率对类现金 ETF 保留 3 位小数；"
            "RSI6 仅作辅助止盈提示（>80 警示、>90 高风险），不自动生成卖出指令；"
            "跨境 ETF 溢价三档：<8% 优选 / 8%~10% 观望 / ≥10% 放弃。"
        )
        out.append("")

        anchor_recs = [r for r in recs_sorted if r.get("anchor_name")]
        if anchor_recs:
            out.append("### 5.2 主锚 / 替代锚\n")
            out.append("| 代码 | 名称 | 主锚 / 替代锚 | 当前读数 | 判断 | 状态 |")
            out.append("|---|---|---|---|---|---|")
            for r in anchor_recs:
                code = str(r.get("code"))
                state = r.get("anchor_state") or "—"
                judge = r.get("anchor_judge") or "—"
                if code in RC.FRAMEWORK_TAKEOVER_ANCHORS:
                    state_txt = f"✅ 已接管（{RC.FRAMEWORK_SECTION_BY_CODE.get(code, '§6')}）"
                    from . import anchors as _A
                    judge = (_A.ANCHOR_RULES.get(code) or {}).get("fallback_note", judge)
                else:
                    state_txt = f"⚠️ {state}" if state == "降级" else state
                out.append(
                    f"| {r.get('code')} | {r.get('name')} | {r.get('anchor_name') or '—'} | "
                    f"{r.get('anchor_value') or '—'} | {judge} | {state_txt} |"
                )
            out.append("")
            covered = [r for r in anchor_recs if str(r.get("code")) in RC.FRAMEWORK_TAKEOVER_ANCHORS]
            if covered:
                out.append(
                    "> 说明：" + "、".join(f"{r.get('code')} {r.get('name')}" for r in covered)
                    + " 估值主锚虽不可得，但已由对应 §6 买卖点框架接管，不再计入「主锚降级 / 需人工确认」清单。"
                )
                out.append("")

        out.append("### 5.3 规模、流动性与费率\n")
        out.append("| 代码 | 名称 | 规模(亿) | 20日均额(亿) | 跟踪误差% | 跟踪差异% | 质量评级 | 年费率 | 费率提示 |")
        out.append("|---|---|---:|---:|---:|---:|---|---:|---|")
        for r in recs_sorted:
            fee = _num(r.get("fee_rate"))
            fee_txt = f"{fee:.2f}%" if fee is not None else "—"
            warn = "⚠️" if r.get("fee_tip") else "—"
            out.append(
                f"| {r.get('code')} | {r.get('name')} | {_d(r.get('fund_scale'), 1)} | {_d(r.get('avg_amount_20d'), 2)} | "
                f"{_d(r.get('tracking_error'), 3)} | {_d(r.get('tracking_difference'), 3)} | "
                f"{r.get('quality_grade') or '—'} | {fee_txt} | {warn} |"
            )
        out.append("")
        out.append(
            "> 规模按最新份额 × 单位净值；跟踪误差 / 差异为价格指数口径（不含股息再投资），口径说明见 §9.1；"
            "年费率 = 管理费 + 托管费，⚠️ 表示长期持有成本偏高（详见 §9.1）。"
        )
        out.append("")

        snap_recs = [r for r in recs_sorted if _num(r.get("ths_snapshot_price")) is not None]
        if snap_recs:
            times = sorted({str(r.get("ths_snapshot_time")) for r in snap_recs if r.get("ths_snapshot_time")})
            out.append("### 5.4 盘中快照（同花顺，仅参考）\n")
            if times:
                out.append(f"> 快照时间：{'、'.join(times)}；快照价仅作盘中参考，不参与买卖点决策（决策价取行情日收盘）。")
                out.append("")
            out.append("| 代码 | 名称 | 行情日收盘 | 同花顺快照价 | 较收盘 | 相对最新净值*（净值日） |")
            out.append("|---|---|---:|---:|---:|---:|")
            for r in snap_recs:
                price, snap, nav = (_num(r.get(k)) for k in ("price", "ths_snapshot_price", "nav"))
                chg = (snap / price - 1) * 100 if price and snap else None
                rel = (snap / nav - 1) * 100 if nav and snap else None
                navd = str(r.get("nav_date") or "")[5:10] or "—"
                chg_txt = ("0.00%" if abs(chg) < 0.005 else f"{chg:+.2f}%") if chg is not None else "—"
                rel_txt = ((("0.00%" if abs(rel) < 0.005 else f"{rel:+.2f}%") + f"（{navd}）")
                           if rel is not None else "—")
                out.append(
                    f"| {r.get('code')} | {r.get('name')} | {_d(price, 3)} | {_d(snap, 3)} | {chg_txt} | {rel_txt} |"
                )
            out.append("")
            out.append("> *相对最新净值 = 快照价 / 该标的最近可得单位净值 − 1；净值日期见括号。")
            out.append("")

    # ---------------- 6. 买卖点框架 ----------------
    out.append("## 6. 买卖点框架\n")
    out.append("### 6.1 买卖点状态总览\n")
    if not fw_rows:
        out.append("（无框架标的）\n")
    else:
        out.append("| 代码 | 名称 | 框架 | 买点判定 | 卖点判定 | 行动清单结论 |")
        out.append("|---|---|---|---|---|---|")
        for x in fw_rows:
            buy_txt = "✅ 全满足" if x["buy"] is True else ("❌ 未满足" if x["buy"] is False else "—")
            exit_txt = f"⚠️ {x['exit']}" if x["exit"] else "—"
            out.append(
                f"| {x['code']} | {x['name']} | {x['label']} | {buy_txt} | {exit_txt} | {x['action']} |"
            )
        out.append("")
        out.append("> 买点 = 框架条件同时满足（部分框架另加估值否决；类现金 ETF 指折溢价与 carry 条件满足、可作现金配置）；"
                   "卖点 = 任一触发；判定细则见 §6.3–§6.10 各节脚注，最终动作以 §4 行动清单为准。")
        out.append("")
        p3_notes = _p3_override_notes(diag, signals)
        if p3_notes:
            out.extend(p3_notes)
            out.append("")

    cross_rows = [r for r in diag.to_dict("records") if r.get("fx_code")]
    if cross_rows:
        def _f(v, nd=2, suf=""):
            if v is None:
                return "—"
            try:
                if pd.isna(v):
                    return "—"
            except Exception:
                pass
            return _fmt(v, nd, suf)

        out.append("### 6.2 跨境 ETF 汇率与实时 IOPV 估算\n")
        rows = []
        for r in cross_rows:
            rows.append([
                r.get("code"), r.get("name"),
                f"{r.get('fx_code') or '—'}（{r.get('fx_date') or '—'}）",
                _f(r.get("fx_rate"), 5),
                f"{_f(r.get('index_ret_pct'), 2, '%')} / {_f(r.get('fx_ret_pct'), 2, '%')}",
                f"{_f(r.get('nav'), 4)}（{r.get('nav_date') or '—'}）",
                f"{_f(r.get('iopv_est'), 4)}（{r.get('iopv_date') or '—'}）",
                _f(r.get("price"), 4),
                _f(r.get("premium_lag"), 2, "%"), _f(r.get("premium_iopv"), 2, "%"),
                _f(r.get("premium_rate"), 2, "%"),
                ("IOPV实时估算" if r.get("premium_basis") == "iopv_est"
                 else "参考IOPV（晚于行情日）" if (r.get("iopv_date") and r.get("iopv_date") > r.get("data_date"))
                 else "IOPV滞后（指数未更新）" if (r.get("iopv_date") and r.get("iopv_date") < r.get("data_date"))
                 else "滞后净值"),
                f"申{r.get('subscribe_status') or '—'}/赎{r.get('redeem_status') or '—'}",
            ])
        out.append(_table(pd.DataFrame(rows), [
            "代码", "名称", "汇率（日期）", "汇率(CNY/单位)", "指数 / 汇率日变动",
            "基准净值（日期）", "估算IOPV（日期）", "行情日市价",
            "滞后溢价", "估算溢价", "决策溢价", "溢价口径", "申赎状态",
        ]))
        out.append(
            "\n> 估算口径：IOPV = 最新可得净值 × Π(1 + 同日跟踪指数涨跌) × Π(汇率当日/前日)；"
            "经本地 250 日实证，四只跨境标的净值增长率与同日人民币折算指数收益相关系数 0.93~0.99（lag=0）。"
            "外管局中间价单位为每 100 外币兑人民币（表中已折算为元/单位）；"
            "仅当 IOPV 日与行情日一致时，估算溢价才进入决策；IOPV 日晚于行情日时仅作盘前/盘中参考、不与旧市价错配计算溢价，"
            "早于行情日时说明跟踪指数尚未更新、决策溢价仍用滞后净值。"
            "IOPV 为指数+汇率推算值，非交易所发布的实时 IOPV，高溢价决策仍需以盘口买一/卖一复核。"
            "申赎状态可作为 QDII 额度线索，不直接等价于额度余额。"
            "同花顺 REST 增强仅补充官方单位净值/净值日期与盘中快照价；"
            "其公开接口未提供交易所实时 IOPV、盘口五档、盘中汇率或海外指数行情，"
            "故快照价晚于行情日时仅作盘中参考、不参与决策溢价。"
        )
        out.append("")

    commodity_rows = [r for r in diag.to_dict("records")
                      if str(r.get("code")) in [str(c) for c in RC.COMMODITY_FRAMEWORK["codes"]]]
    if commodity_rows:
        cf = RC.COMMODITY_FRAMEWORK

        def _cnum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _cf(v, nd=2, suf=""):
            n = _cnum(v)
            return "—" if n is None else _fmt(n, nd, suf)

        def _mark(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.3 商品 ETF 买卖点框架（518680 金 ETF）\n")
        rows = []
        for r in commodity_rows:
            prem, nav, nma20, slope = (_cnum(r.get(k)) for k in
                                       ("premium_rate", "nav", "nav_ma20", "nav_ma20_slope_pct"))
            price, ma50, low60, vr = (_cnum(r.get(k)) for k in
                                      ("price", "ma50", "low_60d", "volume_ratio_20d"))
            au_chg, au_vr = _cnum(r.get("au_daily_chg_pct")), _cnum(r.get("au_volume_ratio"))
            stab, au_drop = r.get("au_stabilized"), bool(r.get("au_big_drop_volume"))
            b1 = prem is not None and prem <= float(cf["premium_buy_max"])
            b2 = (nav is not None and nma20 is not None and slope is not None
                  and nav >= nma20 and abs(slope) <= float(cf["nav_ma_flat_pct"]))
            b3 = stab is not None and bool(stab)
            s1 = (price is not None and ma50 is not None and ma50 > 0
                  and abs(price - ma50) / ma50 <= float(cf["ma50_band_pct"]) / 100.0
                  and (vr is None or vr < float(cf["ma50_volume_ratio"])))
            s2 = price is not None and low60 is not None and price < low60
            s3 = au_drop
            rows.append([
                r.get("code"), r.get("name"),
                _cf(prem, 2, "%"), _mark(b1),
                f"{_cf(nav, 4)} / {_cf(nma20, 4)}（{_cf(slope, 2, '%')}）", _mark(b2),
                _cf(au_chg, 2, "%") + (f"，量比{au_vr:.2f}" if au_vr is not None else ""), _mark(b3),
                _mark(all((b1, b2, b3))),
                f"{_cf(price, 4)} / {_cf(ma50, 4)}" + (f"，量比{_cf(vr, 2)}" if vr is not None else ""),
                _mark(s1), _cf(low60, 4), _mark(s2), _mark(s3), _mark(any((s1, s2, s3))),
            ])
        out.append(_table(pd.DataFrame(rows), [
            "代码", "名称", "溢价", "①溢价≤0.5%", "净值 / MA20(斜率)", "②站上且走平",
            "AU0日变动", "③金价企稳", "买点(全满足)", "价格 / MA50(量比)", "①MA50阻力",
            "60日前低", "②破前低", "③金价放量跌", "卖点(任一)",
        ]))
        out.append(
            "\n> 买入需①②③同时满足（缺失不推断、按未满足处理）；出场触发任一即执行。"
            "溢价基于最新可得净值（滞后口径，非交易所实时 IOPV）；"
            "金价以 AU0 上期所黄金主力连续（元/克）映射上海金 Au99.99，放量以 AU0 量比确认，"
            "MA50 阻力以 ETF 量比确认。中期下行趋势中，反弹至 MA50 未放量视为下跌中继而非底部确认。"
        )
        out.append("")

    flow_rows = [r for r in diag.to_dict("records")
                 if str(r.get("code")) in [str(c) for c in RC.ETF_FLOW_FRAMEWORK["codes"]]]
    if flow_rows:
        ff = RC.ETF_FLOW_FRAMEWORK

        def _fnum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _ff2(v, nd=2, suf=""):
            n = _fnum(v)
            return "—" if n is None else f"{n:.{nd}f}{suf}"

        def _fm2(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.4 港股红利 ETF 买卖点框架（513920，份额资金流约束）\n")
        buy_rows, sell_rows = [], []
        for r in flow_rows:
            prem, nav, nma20, slope = (_fnum(r.get(k)) for k in
                                       ("premium_rate", "nav", "nav_ma20", "nav_ma20_slope_pct"))
            f1, f5, f20 = (_fnum(r.get(k)) for k in ("flow_1d_wan", "flow_5d_wan", "flow_20d_wan"))
            eased, accel = r.get("flow_eased"), r.get("flow_accel")
            b1 = prem is not None and prem <= float(ff["premium_buy_max"])
            b2 = (nav is not None and nma20 is not None and slope is not None
                  and nav >= nma20 and abs(slope) <= float(ff["nav_ma_flat_pct"]))
            b3 = eased is not None and bool(eased)
            buy_rows.append([
                r.get("code"), r.get("name"), _ff2(prem, 2, "%"), _fm2(b1),
                f"{_ff2(nav, 4)} / {_ff2(nma20, 4)}（{_ff2(slope, 2, '%')}）", _fm2(b2),
                ("—" if f1 is None else f"{f1:+,.0f}") + (f" / {f5:+,.0f}" if f5 is not None else " / —"),
                _fm2(b3), _fm2(all((b1, b2, b3))),
            ])
            price, high, rsi14 = (_fnum(r.get(k)) for k in ("price", "high_120d", "rsi14"))
            vr = _fnum(r.get("volume_ratio_20d"))
            s1 = (price is not None and high is not None and high > 0
                  and abs(high - price) / high <= float(ff["high_band_pct"]) / 100.0
                  and (vr is None or vr < float(ff["high_volume_ratio"])))
            s2 = rsi14 is not None and rsi14 > float(ff["rsi_overbought"])
            s3 = accel is not None and bool(accel)
            sh = _fnum(r.get("share_latest"))
            ytd = _fnum(r.get("share_ytd_chg_pct"))
            sell_rows.append([
                r.get("code"), r.get("name"),
                f"{_ff2(price, 4)} / {_ff2(high, 4)}" + (f"，量比{vr:.2f}" if vr is not None else ""),
                _fm2(s1), _ff2(rsi14, 1), _fm2(s2),
                (("净流入" if f1 > 0 else ("净流出" if f1 < 0 else "持平")) if f1 is not None else "—")
                + (f"（单日 {f1:+,.0f} 万，近5日 {f5:+,.0f} 万）" if f1 is not None and f5 is not None else ""),
                _fm2(s3), _fm2(any((s1, s2, s3))),
                (f"{sh / 1e8:.2f} 亿份" if sh is not None else "—")
                + (f"（年内 {ytd:+.2f}%）" if ytd is not None else ""),
                _ff2(f20, 0, " 万"),
                r.get("flow_date") or "—",
            ])
        out.append(_table(pd.DataFrame(buy_rows), [
            "代码", "名称", "溢价", "①溢价≤0.5%", "净值 / MA20(斜率)", "②站稳且平缓",
            "单日 / 近5日净申赎(万元)", "③资金流出放缓", "买点(全满足)",
        ]))
        out.append("")
        out.append(_table(pd.DataFrame(sell_rows), [
            "代码", "名称", "价格 / 120日前高(量比)", "①前高滞涨", "RSI14", "②RSI>70",
            "资金流", "③流出加速", "卖点(任一)", "最新份额(年内变化)", "近20日累计", "份额日期",
        ]))
        out.append(
            "\n> 买入需①②③同时满足（缺失不推断、按未满足处理）；出场触发任一即执行。"
            "份额来自上交所日频披露（ak.fund_etf_scale_sse），金额 ≈ Δ份额 × 最新单位净值（近似值，未含分红再投/折算），"
            "披露存在 1 个交易日时滞；溢价基于最新可得净值/IOPV 估算（非交易所实时 IOPV）。"
            "前高取近120日最高收盘价（原框架 MA200≈1.546 已被现价突破，改用数据口径前高）；"
            "资金流阈值：流出放缓 = 单日净赎回 ≤1000万元或连续2日净申购；"
            "流出加速 = 单日净赎回 >5000万元或近5日净流出较前5日扩大。"
        )
        out.append("")

    cash_rows = [r for r in diag.to_dict("records")
                 if str(r.get("code")) in [str(c) for c in RC.CASH_FRAMEWORK["codes"]]]
    if cash_rows:
        cfw = RC.CASH_FRAMEWORK

        def _knum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _kfmt(v, nd=2, suf=""):
            n = _knum(v)
            return "—" if n is None else f"{n:.{nd}f}{suf}"

        def _kmark(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.5 类现金 ETF 检查表（511360 短融）\n")
        krows = []
        for r in cash_rows:
            prem = _knum(r.get("premium_rate"))
            y_s, y_l, y_y = (_knum(r.get(k)) for k in
                             ("cash_yield_short_ann", "cash_yield_long_ann", "cash_yield_year_ann"))
            rr, sp = _knum(r.get("cash_repo_rate")), _knum(r.get("cash_repo_spread_bp"))
            wd, wdate = _knum(r.get("cash_worst_day_pct")), r.get("cash_worst_day_date")
            shock = r.get("cash_credit_shock")
            shock_b = bool(shock) if shock is not None else None
            b1 = (prem is not None and prem <= float(cfw["premium_buy_max"])
                  and not (sp is not None and sp < float(cfw["carry_hurdle_bp"])))
            s1 = prem is not None and prem >= float(cfw["premium_trim"])
            s2 = shock_b is True
            if s2:
                concl = "⚠信用/流动性冲击：减仓并核查底仓信用事件"
            elif s1:
                concl = "溢价窗口：卖出/切换逆回购或货基"
            elif prem is not None and prem <= float(cfw["discount_arb_min"]):
                concl = "折价套利窗口：避免二级杀跌，等待收敛或一级赎回"
            else:
                concl = "现金管理正常：折溢价/carry/信用均未触发"
            krows.append([
                r.get("code"), r.get("name"), _kfmt(prem, 3, "%"), _kmark(b1),
                _kfmt(y_s, 2, "%"), _kfmt(y_l, 2, "%"), _kfmt(y_y, 2, "%"),
                _kfmt(rr, 2, "%"), ("—" if sp is None else f"{sp:+.0f}"),
                (_kfmt(wd, 3, "%") + (f"（{wdate}）" if wdate else "")) if wd is not None else "—",
                _kfmt(r.get("max_drawdown_250d"), 2, "%"),
                ("是" if shock_b else "否") if shock_b is not None else "—",
                _kmark(s1), _kmark(s2), _kfmt(r.get("avg_amount_20d"), 1), concl,
            ])
        out.append(_table(pd.DataFrame(krows), [
            "代码", "名称", "折溢价", "买①≤+0.02%且carry不劣", "20日年化", "60日年化", "250日年化",
            "基准FDR007", "利差bp", "近250日最差单日", "250日最大回撤", "信用冲击",
            "卖①溢价≥+0.05%", "卖②信用冲击", "20日均额(亿)", "结论",
        ]))
        out.append(
            "\n> 类现金 ETF 定位为现金替代品，不做估值择时；买点用于闲置资金/低配时配置，"
            "卖点仅覆盖溢价窗口与信用/流动性冲击。"
            "折溢价基于最新可得净值（滞后口径，非交易所实时 IOPV）；年化收益按净值序列 (末/初)^(250/窗口)-1 计算；"
            f"机会成本基准为 {cfw['repo_name']}；信用冲击阈值 = 单日净值跌幅 ≤ {float(cfw['credit_shock_daily_pct']):+.2f}%。"
            "折价 ≤-0.05% 不作为卖出信号（避免二级恐慌杀跌），优先等待收敛或一级赎回；"
            "新股申购日历未接入，打新期折价/申购结束溢价窗口按折溢价阈值近似，需人工复核。"
        )
        out.append("")

    broad_rows = [r for r in diag.to_dict("records")
                  if str(r.get("code")) in [str(c) for c in RC.BROAD_FLOW_FRAMEWORK["codes"]]]
    if broad_rows:
        bf = RC.BROAD_FLOW_FRAMEWORK

        def _bnum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _bfmt(v, nd=2, suf=""):
            n = _bnum(v)
            return "—" if n is None else f"{n:.{nd}f}{suf}"

        def _bmark(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.6 宽基 ETF 买卖点框架（510500，资金流 + 估值约束）\n")
        brow, srow = [], []
        for r in broad_rows:
            f1, f5, f20 = (_bnum(r.get(k)) for k in ("flow_1d_wan", "flow_5d_wan", "flow_20d_wan"))
            eased, accel = r.get("flow_eased"), r.get("flow_accel")
            nav, nma20, slope = (_bnum(r.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
            low_prev, pe_pct = _bnum(r.get("nav_low_20d")), _bnum(r.get("pe_pct"))
            b1 = eased is not None and bool(eased)
            b2 = (nav is not None and nma20 is not None and slope is not None and low_prev is not None
                  and nav >= nma20 and slope >= float(bf["nav_ma_min_slope_pct"]) and nav > low_prev)
            b3 = pe_pct is not None and pe_pct < float(bf["pe_pct_max"])
            brow.append([
                r.get("code"), r.get("name"),
                ("—" if f1 is None else f"{f1 / 1e4:+.2f}")
                + (f" / {f5 / 1e4:+.2f}" if f5 is not None else " / —"),
                _bmark(b1),
                f"{_bfmt(nav, 4)} / {_bfmt(nma20, 4)}（{_bfmt(slope, 2, '%')}）",
                _bfmt(low_prev, 4), _bmark(b2),
                _bfmt(pe_pct, 1, "%"), _bmark(b3),
                _bmark(all((b1, b2, b3))),
            ])
            price, ma50 = _bnum(r.get("price")), _bnum(r.get("ma50"))
            vr = _bnum(r.get("volume_ratio_20d"))
            s1 = (price is not None and ma50 is not None and ma50 > 0
                  and abs(price - ma50) / ma50 <= float(bf["resist_band_pct"]) / 100.0
                  and (vr is None or vr < float(bf["resist_volume_ratio"])))
            s2 = accel is not None and bool(accel)
            s3 = nav is not None and low_prev is not None and nav < low_prev
            sh = _bnum(r.get("share_latest"))
            ytd = _bnum(r.get("share_ytd_chg_pct"))
            srow.append([
                r.get("code"), r.get("name"),
                f"{_bfmt(price, 4)} / {_bfmt(ma50, 4)}" + (f"，量比{vr:.2f}" if vr is not None else ""),
                _bmark(s1),
                (("净流入" if f1 > 0 else ("净流出" if f1 < 0 else "持平")) if f1 is not None else "—")
                + (f"（单日 {f1 / 1e4:+.2f} 亿，近5日 {f5 / 1e4:+.2f} 亿）"
                   if f1 is not None and f5 is not None else ""),
                _bmark(s2),
                f"{_bfmt(nav, 4)} / {_bfmt(low_prev, 4)}", _bmark(s3),
                _bmark(any((s1, s2, s3))),
                (f"{sh / 1e8:.2f} 亿份" if sh is not None else "—")
                + (f"（年内 {ytd:+.2f}%）" if ytd is not None else ""),
                _bfmt(r.get("fund_scale"), 1), r.get("flow_date") or "—",
            ])
        out.append(_table(pd.DataFrame(brow), [
            "代码", "名称", "单日 / 近5日净申赎(亿元)", "①资金流出放缓/转正",
            "净值 / MA20(斜率)", "近20日前低(净值)", "②站稳MA20且不创新低",
            "PE分位", "③PE<40%", "买点(全满足)",
        ]))
        out.append("")
        out.append(_table(pd.DataFrame(srow), [
            "代码", "名称", "价格 / MA50(量比)", "①阻力区滞涨", "资金流", "②流出加速",
            "净值 / 近期前低", "③跌破前低", "卖点(任一)", "最新份额(年内变化)", "规模(亿)", "份额日期",
        ]))
        out.append(
            "\n> 买入需①②③同时满足（缺失不推断、按未满足处理）；出场触发任一即减半。"
            "份额来自上交所日频披露（ak.fund_etf_scale_sse），金额 ≈ Δ份额 × 最新单位净值（近似值），"
            "披露存在 1 个交易日时滞；宽基规模比港股红利大一个量级，资金流阈值按亿元计："
            f"流出放缓 = 单日净赎回 ≤{bf['flow_ease_wan'] / 1e4:.0f}亿元或连续2日净申购；"
            f"流出加速 = 单日净赎回 >{bf['flow_accel_wan'] / 1e4:.0f}亿元或近5日净流出较前5日扩大。"
            "PE 分位取项目既有中证指数估值链路（近5年）；"
            f"「不再创新低 / 跌破近期低点」用近{int(bf['low_window'])}日最低净值（不含最新一日）为前低；"
            f"阻力区 = MA50 ±{float(bf['resist_band_pct']):.1f}%（≈前期密集成交区 6.5~6.6 一带），"
            f"量比 ≥{float(bf['resist_volume_ratio']):.1f} 视为放量突破、不触发滞涨减仓；"
            "宽基折溢价极小，仅作参考、不设溢价门禁。"
        )
        out.append("")

    sector_rows = [r for r in diag.to_dict("records")
                   if str(r.get("code")) in [str(c) for c in RC.SECTOR_FRAMEWORK["codes"]]]
    if sector_rows:
        sf = RC.SECTOR_FRAMEWORK

        def _snum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _sfmt(v, nd=2, suf=""):
            n = _snum(v)
            return "—" if n is None else f"{n:.{nd}f}{suf}"

        def _smark(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.7 行业主题 ETF 买卖点框架（515070，超卖修复 + 资金流确认）\n")
        s_buy, s_sell = [], []
        for r in sector_rows:
            rsi, prev, rmin = (_snum(r.get(k)) for k in ("rsi14", "rsi14_prev", "rsi14_recent_min"))
            b1 = (rsi is not None and prev is not None and rsi >= float(sf["rsi_rebound"])
                  and rsi > prev and rmin is not None and rmin < float(sf["rsi_oversold"]))
            nav, nma20, slope = (_snum(r.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
            b2 = (nav is not None and nma20 is not None and slope is not None
                  and nav >= nma20 and slope >= float(sf["nav_ma_min_slope_pct"]))
            streak = _snum(r.get("flow_inflow_streak"))
            f1, f5, f5p, f20 = (_snum(r.get(k)) for k in
                                ("flow_1d_wan", "flow_5d_wan", "flow_prev5_wan", "flow_20d_wan"))
            b3 = (streak is not None and int(streak) >= int(sf["flow_inflow_streak_min"])
                  and f5 is not None and f5 >= float(sf["flow_5d_min_wan"])
                  and (not bool(sf["flow_5d_widen"]) or f5p is None or f5 > f5p))
            s_buy.append([
                r.get("code"), r.get("name"),
                f"{_sfmt(rsi, 1)}（{_sfmt(prev, 1)} / {_sfmt(rmin, 1)}）", _smark(b1),
                f"{_sfmt(nav, 4)} / {_sfmt(nma20, 4)}（{_sfmt(slope, 2, '%')}）", _smark(b2),
                (f"{int(streak)}日" if streak is not None else "—")
                + " / " + ("—" if f5 is None else f"{f5:+,.0f}")
                + " / " + ("—" if f5p is None else f"{f5p:+,.0f}"),
                _smark(b3), _smark(all((b1, b2, b3))),
            ])
            price, vr, chg = (_snum(r.get(k)) for k in ("price", "volume_ratio_20d", "daily_chg_pct"))
            fade_b = _snum(r.get("rsi14_fade"))
            s1 = (price is not None and nma20 is not None and nma20 > 0
                  and abs(price - nma20) / nma20 <= float(sf["ma20_band_pct"]) / 100.0
                  and vr is not None and vr >= float(sf["ma20_volume_ratio"])
                  and chg is not None and chg < float(sf["stall_chg_pct"]))
            s2 = fade_b is not None and bool(fade_b)
            s3 = f1 is not None and f1 <= -float(sf["flow_outflow_wan"])
            sh = _snum(r.get("share_latest"))
            ytd = _snum(r.get("share_ytd_chg_pct"))
            s_sell.append([
                r.get("code"), r.get("name"),
                f"{_sfmt(price, 4)} / {_sfmt(nma20, 4)}"
                + (f"，量比{vr:.2f}" if vr is not None else "")
                + (f"，日涨跌{chg:+.2f}%" if chg is not None else ""),
                _smark(s1),
                f"{_sfmt(rsi, 1)}（{_sfmt(prev, 1)}）", _smark(s2),
                "—" if f1 is None else f"{f1:+,.0f}",
                _smark(s3), _smark(any((s1, s2, s3))),
                (f"{sh / 1e8:.2f} 亿份" if sh is not None else "—")
                + (f"（年内 {ytd:+.2f}%）" if ytd is not None else ""),
                _sfmt(r.get("fund_scale"), 1), r.get("flow_date") or "—",
            ])
        out.append(_table(pd.DataFrame(s_buy), [
            "代码", "名称", "RSI14(前值/近期低)", "①RSI回升≥40", "净值 / MA20(斜率)", "②站稳且走平",
            "连续净申购(日) / 近5日 / 前5日(万元)", "③净流入持续扩大", "买点(全满足)",
        ]))
        out.append("")
        out.append(_table(pd.DataFrame(s_sell), [
            "代码", "名称", "价格 / MA20(量比/日涨跌)", "①MA20阻力滞涨", "RSI14(前值)", "②50~60后拐头",
            "单日净申赎(万元)", "③单日净流出≥1亿", "卖点(任一)", "最新份额(年内变化)", "规模(亿)", "份额日期",
        ]))
        out.append(
            "\n> 买入需①②③同时满足（缺失不推断、按未满足处理）；出场触发任一即减半。"
            "份额来自上交所日频披露（ak.fund_etf_scale_sse），金额 ≈ Δ份额 × 最新单位净值（近似值），"
            "披露存在 1 个交易日时滞；行业主题框架资金流阈值按中小规模品种设定："
            f"资金净流入持续扩大 = 连续净申购 ≥{int(sf['flow_inflow_streak_min'])} 日、"
            f"近5日净流入 ≥{float(sf['flow_5d_min_wan']):.0f}万元且大于前5日；"
            f"单日净流出 ≥{float(sf['flow_outflow_wan']) / 1e4:.0f}亿元触发减半。"
            "RSI14 采用项目统一口径（通达信 SMA，价格收盘序列），与 Investing/TradingView 等第三方 RSI 数值可能存在差异；"
            "MA20 使用净值均线，与买入②同一口径；"
            f"卖①要求量比 ≥{float(sf['ma20_volume_ratio']):.1f} 且当日涨幅 <{float(sf['stall_chg_pct']):.1f}%；"
            f"卖②为 RSI 回升至 {float(sf['rsi_fade_zone_low']):.0f}~{float(sf['rsi_fade_zone_high']):.0f} 后 "
            f"{int(sf['rsi_fade_max_days'])} 个交易日内跌破 50 并低于前值；"
            "行业主题 ETF 折溢价仅作参考、不设溢价门禁。"
        )
        out.append("")

    bluechip_rows = [r for r in diag.to_dict("records")
                     if str(r.get("code")) in [str(c) for c in RC.BLUECHIP_FRAMEWORK["codes"]]]
    if bluechip_rows:
        bcf = RC.BLUECHIP_FRAMEWORK

        def _cnum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _cfmt(v, nd=2, suf=""):
            n = _cnum(v)
            return "—" if n is None else f"{n:.{nd}f}{suf}"

        def _cmark(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.8 蓝筹宽基 ETF 买卖点框架（510300，资金托底 + 超卖修复）\n")
        if any((_cnum(r.get("target_weight")) or 0.0) <= 0 for r in bluechip_rows):
            out.extend(_p3_override_notes(diag, signals, codes={"510300"}))
            out.append("")
        c_buy, c_sell = [], []
        for r in bluechip_rows:
            f1, f5, f20 = (_cnum(r.get(k)) for k in ("flow_1d_wan", "flow_5d_wan", "flow_20d_wan"))
            b1 = (f5 is not None and f20 is not None
                  and f5 > float(bcf["flow_5d_min_wan"]) and f20 > float(bcf["flow_20d_min_wan"]))
            nav, nma20, slope = (_cnum(r.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
            b2 = (nav is not None and nma20 is not None and slope is not None
                  and nav >= nma20 and slope >= float(bcf["nav_ma_min_slope_pct"]))
            rsi, prev, rmin = (_cnum(r.get(k)) for k in ("rsi14", "rsi14_prev", "rsi14_recent_min"))
            b3 = (rsi is not None and prev is not None and rmin is not None
                  and rsi >= float(bcf["rsi_rebound"]) and rsi > prev
                  and rmin < float(bcf["rsi_oversold"]))
            pe_pct = _cnum(r.get("pe_pct"))
            vok = None if pe_pct is None else pe_pct < float(bcf["pe_pct_veto"])
            c_buy.append([
                r.get("code"), r.get("name"),
                ("—" if f1 is None else f"{f1 / 1e4:+.2f}")
                + " / " + ("—" if f5 is None else f"{f5 / 1e4:+.2f}")
                + " / " + ("—" if f20 is None else f"{f20 / 1e4:+.2f}"),
                _cmark(b1),
                f"{_cfmt(nav, 4)} / {_cfmt(nma20, 4)}（{_cfmt(slope, 2, '%')}）", _cmark(b2),
                f"{_cfmt(rsi, 1)}（{_cfmt(prev, 1)} / {_cfmt(rmin, 1)}）", _cmark(b3),
                "—" if pe_pct is None else f"{pe_pct:.1f}%", _cmark(vok),
                _cmark(all((b1, b2, b3, vok is not False))),
            ])
            price, ma50 = _cnum(r.get("price")), _cnum(r.get("ma50"))
            vr = _cnum(r.get("volume_ratio_20d"))
            s1 = (price is not None and ma50 is not None and ma50 > 0
                  and abs(price - ma50) / ma50 <= float(bcf["resist_band_pct"]) / 100.0
                  and (vr is None or vr < float(bcf["resist_volume_ratio"])))
            out_streak = _cnum(r.get("flow_outflow_streak"))
            s2 = ((out_streak is not None and int(out_streak) >= int(bcf["flow_redeem_days"]))
                  or (f1 is not None and f1 <= -float(bcf["flow_redeem_1d_wan"])))
            fade_b = _cnum(r.get("rsi14_fade"))
            s3 = fade_b is not None and bool(fade_b)
            sh = _cnum(r.get("share_latest"))
            ytd = _cnum(r.get("share_ytd_chg_pct"))
            c_sell.append([
                r.get("code"), r.get("name"),
                f"{_cfmt(price, 4)} / {_cfmt(ma50, 4)}" + (f"，量比{vr:.2f}" if vr is not None else ""),
                _cmark(s1),
                ("—" if out_streak is None else f"{int(out_streak)}"),
                "—" if f1 is None else f"{f1 / 1e4:+.2f}",
                _cmark(s2),
                f"{_cfmt(rsi, 1)}（{_cfmt(prev, 1)}）", _cmark(s3),
                _cmark(any((s1, s2, s3))),
                (f"{sh / 1e8:.2f} 亿份" if sh is not None else "—")
                + (f"（年内 {ytd:+.2f}%）" if ytd is not None else ""),
                _cfmt(r.get("fund_scale"), 1), r.get("flow_date") or "—",
            ])
        out.append(_table(pd.DataFrame(c_buy), [
            "代码", "名称", "单日 / 近5日 / 近20日净申赎(亿元)", "①净流入持续",
            "净值 / MA20(斜率)", "②站稳MA20且走平", "RSI14(前值 / 近期低)", "③超卖回升≥40",
            "PE分位", "估值否决(≥70%)", "买点(全满足)",
        ]))
        out.append("")
        out.append(_table(pd.DataFrame(c_sell), [
            "代码", "名称", "价格 / MA50(量比)", "①MA50阻力滞涨", "连续净赎回(日)",
            "单日净申赎(亿元)", "②净流入逆转", "RSI14(前值)", "③60~70后拐头", "卖点(任一)",
            "最新份额(年内变化)", "规模(亿)", "份额日期",
        ]))
        out.append(
            "\n> 买入需①②③同时满足且估值否决未触发（①②③缺失不推断、按未满足处理；PE分位缺失时不启用否决）；"
            "出场触发任一即减半。"
            "份额来自上交所日频披露（ak.fund_etf_scale_sse），金额 ≈ Δ份额 × 最新单位净值（近似值），"
            "披露存在 1 个交易日时滞；510300 规模/份额约为 510500 的 3 倍，资金流以「近5日与近20日累计净流入均为正」"
            "判定托底持续性，不套用「流出放缓」阈值；"
            f"净流入趋势逆转 = 连续 ≥{int(bcf['flow_redeem_days'])} 日净赎回 或 单日净赎回 >"
            f"{float(bcf['flow_redeem_1d_wan']) / 1e4:.0f} 亿元；"
            f"阻力区 = MA50 ±{float(bcf['resist_band_pct']):.1f}%，量比 ≥{float(bcf['resist_volume_ratio']):.1f} "
            "视为放量突破、不触发滞涨减仓；"
            f"RSI 超卖回升 = 近{int(bcf['rsi_lookback'])}日曾 <{float(bcf['rsi_oversold']):.0f}、"
            f"当前 ≥{float(bcf['rsi_rebound']):.0f} 且高于前值；"
            f"RSI 拐头 = 近{int(bcf['rsi_fade_max_days'])}日曾进入 "
            f"{float(bcf['rsi_fade_zone_low']):.0f}~{float(bcf['rsi_fade_zone_high']):.0f} 区间，"
            f"现跌破 {float(bcf['rsi_fade_below']):.0f} 且低于前值。"
            "RSI14 采用项目统一口径（通达信 SMA，价格收盘序列）；"
            "PE 分位为 000300 的 PE_TTM 近5年整体法口径，与第三方「中位数法 PE 19.04 倍、历史分位 6.91%」"
            "口径不同（中位数法个股等权），分位不可直接比较；本框架沿用核心估值纪律，"
            f"PE 分位 ≥{float(bcf['pe_pct_veto']):.0f}%（偏高）一票否决、不追高。"
            "蓝筹宽基折溢价极小，仅作参考、不设溢价门禁。"
        )
        out.append("")

    growth_rows = [r for r in diag.to_dict("records")
                   if str(r.get("code")) in [str(c) for c in RC.GROWTH_FRAMEWORK["codes"]]]
    if growth_rows:
        gcf = RC.GROWTH_FRAMEWORK

        def _gnum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _gfmt(v, nd=2, suf=""):
            n = _gnum(v)
            return "—" if n is None else f"{n:.{nd}f}{suf}"

        def _gmark(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.9 成长宽基 ETF 买卖点框架（159915，估值底 + 资金托底 + 超卖修复）\n")
        g_buy, g_sell = [], []
        for r in growth_rows:
            f1, f5, f20 = (_gnum(r.get(k)) for k in ("flow_1d_wan", "flow_5d_wan", "flow_20d_wan"))
            gb1 = (f5 is not None and f20 is not None
                   and f5 > float(gcf["flow_5d_min_wan"]) and f20 > float(gcf["flow_20d_min_wan"]))
            rsi, prev, rmin = (_gnum(r.get(k)) for k in ("rsi14", "rsi14_prev", "rsi14_recent_min"))
            gb2 = (rsi is not None and prev is not None and rmin is not None
                   and rsi >= float(gcf["rsi_rebound"]) and rsi > prev
                   and rmin < float(gcf["rsi_oversold"]))
            nav, nma20, slope = (_gnum(r.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
            gb3 = (nav is not None and nma20 is not None and slope is not None
                   and nav >= nma20 and slope >= float(gcf["nav_ma_min_slope_pct"]))
            pe_pct = _gnum(r.get("pe_pct"))
            gvok = None if pe_pct is None else pe_pct < float(gcf["pe_pct_veto"])
            g_buy.append([
                r.get("code"), r.get("name"),
                ("—" if f1 is None else f"{f1 / 1e4:+.2f}")
                + " / " + ("—" if f5 is None else f"{f5 / 1e4:+.2f}")
                + " / " + ("—" if f20 is None else f"{f20 / 1e4:+.2f}"),
                _gmark(gb1),
                f"{_gfmt(rsi, 1)}（{_gfmt(prev, 1)} / {_gfmt(rmin, 1)}）", _gmark(gb2),
                f"{_gfmt(nav, 4)} / {_gfmt(nma20, 4)}（{_gfmt(slope, 2, '%')}）", _gmark(gb3),
                "—" if pe_pct is None else f"{pe_pct:.1f}%", _gmark(gvok),
                _gmark(all((gb1, gb2, gb3, gvok is not False))),
            ])
            price = _gnum(r.get("price"))
            vr = _gnum(r.get("volume_ratio_20d"))
            gs1 = (price is not None and nma20 is not None and nma20 > 0
                   and abs(price - nma20) / nma20 <= float(gcf["resist_band_pct"]) / 100.0
                   and (vr is None or vr < float(gcf["resist_volume_ratio"])))
            fade_b = _gnum(r.get("rsi14_fade"))
            gs2 = fade_b is not None and bool(fade_b)
            out_streak = _gnum(r.get("flow_outflow_streak"))
            gs3 = ((out_streak is not None and int(out_streak) >= int(gcf["flow_redeem_days"]))
                   or (f1 is not None and f1 <= -float(gcf["flow_redeem_1d_wan"])))
            sh = _gnum(r.get("share_latest"))
            ytd = _gnum(r.get("share_ytd_chg_pct"))
            g_sell.append([
                r.get("code"), r.get("name"),
                f"{_gfmt(price, 4)} / {_gfmt(nma20, 4)}" + (f"，量比{vr:.2f}" if vr is not None else ""),
                _gmark(gs1),
                f"{_gfmt(rsi, 1)}（{_gfmt(prev, 1)}）", _gmark(gs2),
                ("—" if out_streak is None else f"{int(out_streak)}"),
                "—" if f1 is None else f"{f1 / 1e4:+.2f}",
                _gmark(gs3),
                _gmark(any((gs1, gs2, gs3))),
                (f"{sh / 1e8:.2f} 亿份" if sh is not None else "—")
                + (f"（年内 {ytd:+.2f}%）" if ytd is not None else ""),
                _gfmt(r.get("fund_scale"), 1), r.get("flow_date") or "—",
            ])
        out.append(_table(pd.DataFrame(g_buy), [
            "代码", "名称", "单日 / 近5日 / 近20日净申赎(亿元)", "①净流入持续",
            "RSI14(前值 / 近期低)", "②超卖回升≥40",
            "净值 / MA20(斜率)", "③站稳MA20且走平",
            "PE分位", "估值否决(≥70%)", "买点(全满足)",
        ]))
        out.append("")
        out.append(_table(pd.DataFrame(g_sell), [
            "代码", "名称", "价格 / MA20(量比)", "①MA20阻力滞涨",
            "RSI14(前值)", "②50~60后拐头",
            "连续净赎回(日)", "单日净申赎(亿元)", "③净流入逆转", "卖点(任一)",
            "最新份额(年内变化)", "规模(亿)", "份额日期",
        ]))
        out.append(
            "\n> 买入需①②③同时满足且估值否决未触发（①②③缺失不推断、按未满足处理；PE分位缺失时不启用否决）；"
            "出场触发任一即减半。"
            "份额来自深交所日频披露（ak.fund_scale_daily_szse，按窗口分段抓取避免截断），"
            "金额 ≈ Δ份额 × 最新单位净值（近似值），披露存在 1 个交易日时滞；"
            "资金流以「近5日与近20日累计净流入均为正」判定托底持续性；"
            f"净流入趋势逆转 = 连续 ≥{int(gcf['flow_redeem_days'])} 日净赎回 或 单日净赎回 >"
            f"{float(gcf['flow_redeem_1d_wan']) / 1e4:.0f} 亿元；"
            f"阻力区 = 净值MA20 ±{float(gcf['resist_band_pct']):.1f}%，量比 ≥{float(gcf['resist_volume_ratio']):.1f} "
            "视为放量突破、不触发滞涨减仓；"
            f"RSI 超卖回升 = 近{int(gcf['rsi_lookback'])}日曾 <{float(gcf['rsi_oversold']):.0f}、"
            f"当前 ≥{float(gcf['rsi_rebound']):.0f} 且高于前值；"
            f"RSI 拐头 = 近{int(gcf['rsi_fade_max_days'])}日曾进入 "
            f"{float(gcf['rsi_fade_zone_low']):.0f}~{float(gcf['rsi_fade_zone_high']):.0f} 区间，"
            f"现跌破 {float(gcf['rsi_fade_below']):.0f} 且低于前值。"
            "RSI14 采用项目统一口径（通达信 SMA，价格收盘序列），与第三方行情软件口径存在差异；"
            "PE 为创业板50代理指数 + 月度估值序列口径，与第三方「创业板指 PE 25.4 倍、历史分位 2.26%」"
            "口径不同（跟踪指数/加权方式不同），分位不可直接比较，仅沿用核心估值纪律："
            f"PE 分位 ≥{float(gcf['pe_pct_veto']):.0f}%（偏高）一票否决、不追高。"
            "成长宽基折溢价极小，仅作参考、不设溢价门禁。"
        )
        out.append("")

    hangseng_rows = [r for r in diag.to_dict("records")
                     if str(r.get("code")) in [str(c) for c in RC.HANGSENG_FRAMEWORK["codes"]]]
    if hangseng_rows:
        hsf = RC.HANGSENG_FRAMEWORK

        def _hnum(v):
            try:
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except Exception:
                return None

        def _hfmt(v, nd=2, suf=""):
            n = _hnum(v)
            return "—" if n is None else f"{n:.{nd}f}{suf}"

        def _hmark(ok):
            return "✅" if ok is True else "❌" if ok is False else "—"

        out.append("### 6.10 港股宽基 ETF 买卖点框架（159920，底部震荡 + 主力资金流向）\n")
        if any((_hnum(r.get("target_weight")) or 0.0) <= 0 for r in hangseng_rows):
            out.extend(_p3_override_notes(diag, signals, codes={"159920"}))
            out.append("")
        h_buy, h_sell = [], []
        for r in hangseng_rows:
            m1, m5, m5p, m10 = (_hnum(r.get(k)) for k in (
                "main_flow_1d_wan", "main_flow_5d_wan", "main_flow_prev5_wan", "main_flow_10d_wan"))
            streak = _hnum(r.get("main_flow_inflow_streak"))
            tiny = float(hsf["flow_tiny_outflow_wan"])
            hb1 = (m1 is not None
                   and (m1 >= -tiny or (streak is not None and int(streak) >= int(hsf["flow_inflow_streak_min"]))))
            nav, nma20, slope = (_hnum(r.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
            hb2 = (nav is not None and nma20 is not None and slope is not None
                   and nav >= nma20 and slope >= float(hsf["nav_ma_min_slope_pct"]))
            prem = _hnum(r.get("premium_rate"))
            hb3 = (prem is not None and prem <= float(hsf["premium_buy_max"]))
            h_buy.append([
                r.get("code"), r.get("name"),
                ("—" if m1 is None else f"{m1:+,.0f}")
                + " / " + ("—" if m5 is None else f"{m5:+,.0f}")
                + " / " + ("—" if m10 is None else f"{m10:+,.0f}")
                + (f"（连入{int(streak)}日）" if streak is not None else ""),
                _hmark(hb1),
                f"{_hfmt(nav, 4)} / {_hfmt(nma20, 4)}（{_hfmt(slope, 2, '%')}）", _hmark(hb2),
                _hfmt(prem, 2, "%"), _hmark(hb3),
                _hmark(all((hb1, hb2, hb3))),
            ])
            price, vr, chg = (_hnum(r.get(k)) for k in ("price", "volume_ratio_20d", "daily_chg_pct"))
            lo, hi = float(hsf["resist_low"]), float(hsf["resist_high"])
            hs1 = (price is not None and lo <= price <= hi and vr is not None
                   and vr >= float(hsf["resist_volume_ratio"])
                   and chg is not None and chg <= float(hsf["resist_stall_chg_pct"]))
            hs2 = ((m1 is not None and m1 <= -float(hsf["flow_accel_1d_wan"]))
                   or (m5 is not None and m5p is not None and m5 < 0 and m5 < m5p))
            low = _hnum(r.get("prior_low_20d"))
            hs3 = (price is not None and low is not None and price < low)
            h_sell.append([
                r.get("code"), r.get("name"),
                f"{_hfmt(price, 4)} / {lo:.2f}~{hi:.2f}" + (f"，量比{vr:.2f}" if vr is not None else "")
                + (f"，日涨跌{chg:+.2f}%" if chg is not None else ""),
                _hmark(hs1),
                "—" if m1 is None else f"{m1:+,.0f}",
                "—" if m5 is None else f"{m5:+,.0f}",
                "—" if m5p is None else f"{m5p:+,.0f}",
                _hmark(hs2),
                f"{_hfmt(price, 4)} / {_hfmt(low, 4)}", _hmark(hs3),
                _hmark(any((hs1, hs2, hs3))),
                r.get("main_flow_date") or "—",
            ])
        out.append(_table(pd.DataFrame(h_buy), [
            "代码", "名称", "单日 / 近5日 / 近10日主力净流入(万元)", "①流出收窄/转正",
            "净值 / MA20(斜率)", "②站稳MA20且走平", "折溢价率", "③折价≤0%", "买点(全满足)",
        ]))
        out.append("")
        out.append(_table(pd.DataFrame(h_sell), [
            "代码", "名称", "价格 / 阻力区(量比/日涨跌)", "①阻力区放量滞涨",
            "单日主力(万元)", "近5日(万元)", "前5日(万元)", "②流出加速",
            "收盘 / 近20日低点", "③跌破近期低点", "卖点(任一)", "资金流日期",
        ]))
        out.append(
            "\n> 买入需①②③同时满足（①②③缺失不推断、按未满足处理）；出场触发任一即减半。"
            "主力资金流来自东财（ak.stock_individual_fund_flow，超大单+大单净买入，单位换算为万元），"
            "属二级市场订单流口径，与上/深交所日频份额推算的申赎资金流口径不同，不可混用；"
            "第三方展示值因快照时点/统计窗口不同可能有差异。"
            f"买① = 单日主力净流出收窄至 ≤{float(hsf['flow_tiny_outflow_wan']):,.0f} 万元（含净流入），"
            f"或连续 ≥{int(hsf['flow_inflow_streak_min'])} 日净流入；"
            f"买② = 净值 ≥ 净值MA20 且近5日斜率 ≥{float(hsf['nav_ma_min_slope_pct']):.1f}%；"
            f"买③ = 折溢价率 ≤{float(hsf['premium_buy_max']):.0f}%（折价/平价，无溢价损耗）；"
            f"卖① = 价格进入前期阻力区 {float(hsf['resist_low']):.2f}~{float(hsf['resist_high']):.2f} 且 "
            f"量比 ≥{float(hsf['resist_volume_ratio']):.1f}、当日涨幅 ≤{float(hsf['resist_stall_chg_pct']):.1f}%（放量滞涨）；"
            f"卖② = 单日主力净流出 >{float(hsf['flow_accel_1d_wan']):,.0f} 万元，"
            "或近5日净流出较前5日重新扩大；"
            f"卖③ = 收盘价跌破近{int(hsf['low_window'])}日回调低点。"
            "折溢价为 IOPV 估算口径（指数+汇率推算，非交易所实时盘口），折价小幅波动属正常。"
            "优化：买入闸门由本框架接管（折价 ≤0% 替代 QDII 分层门槛 min(1%, 近1年20分位≈-0.99%)，"
            "后者对常态折价的 159920 过严）；QDII 高溢价减仓/清仓（溢价分位 ≥80% 且 ≥2%）仍作为兜底保留。"
        )
        # 港股敞口重叠 + 费率提示（用户关注：与 513130/513920 同属港股敞口，不宜同时重仓）
        hk_codes = ("159920", "513920", "513130")
        hk_rows = [r for r in diag.to_dict("records") if str(r.get("code")) in hk_codes]
        hk_w = sum((_hnum(r.get("current_weight")) or 0.0) for r in hk_rows)
        if hk_w > 0:
            parts = [
                f"{r.get('code')} {r.get('name')} {(_hnum(r.get('current_weight')) or 0.0):.1f}%"
                for r in hk_rows if (_hnum(r.get("current_weight")) or 0.0) > 0
            ]
            out.append(
                f"> 港股敞口：当前持仓合计 {hk_w:.1f}%（{'、'.join(parts)}）；"
                "159920（恒指，金融权重约30%）波动更低但弹性弱于恒生科技（513130），两者同属港股敞口、不宜同时重仓。"
            )
        fee_h = _hnum(hangseng_rows[0].get("fee_rate"))
        if fee_h is not None and fee_h >= 0.5:
            out.append(
                f"> 费率提示：159920 综合费率 {fee_h:.2f}%/年，在港股 ETF 中偏高（同类低费率约 0.15%~0.50%），"
                "长期持有持续侵蚀收益，属持有成本约束而非买卖点触发条件。"
            )
        out.append("")

    # ---------------- 7. 网格参考 ----------------
    out.append(
        f"## 7. 网格参考（基准价 ±{RC.GRID['range_pct']:.0f}% · {RC.GRID['levels']} 份）\n"
    )
    grid_df = G.build_grid(diag)
    excluded = G.high_price_excluded(diag)
    if excluded:
        ex_txt = "、".join(
            f"{e['code']} {e['name']}（{e['price']:.2f} 元，一手 {e['lot_amount']:,.0f} 元）" for e in excluded
        )
        out.append(
            f"> 已排除：单价 >{RC.GRID['max_price']:.0f} 元（一手金额 >1 万），"
            f"不参与 ±{RC.GRID['range_pct']:.0f}%/{RC.GRID['levels']} 份网格 —— {ex_txt}。"
        )
        out.append("")
    if grid_df.empty:
        out.append("（无）\n")
    else:
        g_rows = []
        for r in grid_df.to_dict("records"):
            base = _d(r.get("基准价"), 3)
            setd = r.get("基准设定日") or "—"
            lo, hi = _d(r.get("下沿"), 3), _d(r.get("上沿"), 3)
            band = f"{lo} ~ {hi}"
            up, dn = _num(r.get("上沿%")), _num(r.get("下沿%"))
            if up is not None and dn is not None:
                band += f"（±{max(up, dn):.0f}%）" if abs(up - dn) < 0.05 else f"（+{up:.0f}% / -{dn:.0f}%）"
            lot = r.get("每份份数")
            amt = _d(r.get("每份金额"), 0)
            g_rows.append([
                r.get("代码"), r.get("名称"), f"{base}（{setd}）", band,
                _d(r.get("每格步长%"), 2, "%"), r.get("当前档位") or "—",
                _d(r.get("下一买入价"), 3), _d(r.get("下一卖出价"), 3),
                f"{lot} 份 ≈ {amt} 元" if lot is not None else "—",
            ])
        out.append(_table(
            pd.DataFrame(g_rows),
            ["代码", "名称", "基准价（设定日）", "网格区间（下沿 ~ 上沿）", "每格", "当前档位",
             "下一买入价", "下一卖出价", "每份金额"],
        ))
        out.append(
            "\n> 基准价首次启用即固化，不随行情刷新漂移（需在页面显式「重置基准」才更新）；"
            "网格仅为价位参考，不自动生成买卖指令，实际执行以 §4 为准。"
        )
        out.append("")
    # ---------------- 8. 卫星轮动参考 ----------------
    out.append("## 8. 卫星轮动参考（月度调仓）\n")
    sat_raw = S.get_config("satellite_rotation")
    sat = None
    if sat_raw:
        try:
            sat = json.loads(sat_raw) if isinstance(sat_raw, str) else sat_raw
        except Exception:
            sat = None
    if not sat or not sat.get("enabled"):
        out.append("- 未启用卫星轮动（未配置卫星池或卫星池无持仓/无候选）\n")
    else:
        out.append(
            f"> {sat.get('monthly_note') or '本月卫星轮动参考（月度调仓，非日频信号）'}；P7 独立于核心仓 P0–P6，不进入 §4 行动清单。\n"
            f"> 卫星总仓 **{sat.get('total_weight_pct', 0.0):.1f}%** / 上限 {sat.get('total_limit_pct', 0.0):.0f}%　·　"
            f"单行业上限 {sat.get('single_industry_limit_pct', 0.0):.0f}%\n"
            "> 入场门槛：20日均成交额为流动性硬门槛（不达标直接排除）；alpha 条件 = 估值分位 + 趋势确认，需同时满足。"
        )
        out.append("")
        ind_rows = sat.get("industry_exposure") or []
        if ind_rows:
            out.append(
                "- 单行业占比：" + "、".join(
                    f"{x.get('industry')} {x.get('weight_pct', 0.0):.1f}%"
                    + ("（超限）" if x.get("over") else "")
                    for x in ind_rows
                )
            )
        else:
            out.append("- 单行业占比：无卫星持仓")
        sigs7 = sat.get("signals") or []
        out.append("")
        out.append("### 8.1 本月调仓清单\n")
        if not sigs7:
            out.append("- 无候选 / 无调出")
        else:
            exits7 = [s for s in sigs7 if str(s.get("satellite_kind") or "").startswith(("exit", "reduce"))]
            entries7 = [s for s in sigs7 if s.get("satellite_kind") == "entry"]
            blocked7 = [s for s in sigs7 if str(s.get("satellite_kind") or "").startswith("entry_blocked")]
            rejected7 = [s for s in sigs7 if s not in exits7 and s not in entries7 and s not in blocked7]

            def _sig_lines(s: dict) -> list[str]:
                amt, sh = s.get("suggested_amount"), s.get("suggested_shares")
                amt_txt = ""
                if amt:
                    amt_txt = f"（建议 {amt:,.0f} 元" + (f"，约 {int(sh)} 份）" if sh else "）")
                lines_ = [f"- **{s.get('code')} {s.get('name')} · {s.get('action')}**{amt_txt}"]
                if s.get("reason"):
                    lines_.append(f"    - 理由：{s.get('reason')}")
                return lines_

            for title, items in (("调出 / 止盈止损", exits7), ("新增入场", entries7), ("暂缓 / 受限", blocked7)):
                if not items:
                    continue
                out.append(f"**{title}（{len(items)}）**\n")
                for s in items:
                    out.extend(_sig_lines(s))
                out.append("")
            if rejected7:
                out.append(f"**未通过门槛（{len(rejected7)}）**\n")
                out.append(
                    "- " + "、".join(f"{s.get('code')} {s.get('name')}" for s in rejected7)
                    + "：估值 / 趋势仅满足 1 条（单边信号），不满足「估值 + 趋势」双条件，不入场（明细见 §8.2）。"
                )
                out.append("")
        rows7 = sat.get("rows") or []
        if rows7:
            out.append("### 8.2 卫星池评估明细\n")
            denom = int((sat.get("cfg") or {}).get("entry_min_conditions", 2) or 2)
            t_rows = []
            for r in rows7:
                cond = r.get("entry_conditions") or {}
                cond_txt = "、".join(
                    f"{k}{'✓' if v else '✗'}" for k, v in cond.items() if k != "20日均成交额"
                )
                exit_txt = "；".join(r.get("exit_reasons") or []) or "—"
                held_txt = "是" if r.get("held") else "否"
                if r.get("held") and r.get("weight_pct") is not None:
                    held_txt += f"（{_fmt(r.get('weight_pct'), 1, '%')}）"
                t_rows.append([
                    r.get("code"), r.get("name"), r.get("industry"), held_txt,
                    _fmt(r.get("pe_pct"), 1, "%"), _fmt(r.get("avg_amount_20d"), 2),
                    _fmt(r.get("ret_20d"), 2, "%"), _fmt(r.get("excess_60d"), 2), r.get("rank_ret20") or "—",
                    f"{r.get('entry_count', 0)}/{denom}（{cond_txt}）",
                    "通过" if r.get("liquidity_gate") else "不达标",
                    exit_txt,
                ])
            out.append(_table(
                pd.DataFrame(t_rows),
                ["代码", "名称", "行业", "持仓（权重）", "PE分位", "20日均额(亿)", "20日涨幅",
                 "60日超额(pp)", "20日排名", "alpha 条件（估值+趋势）", "流动性门槛", "出场触发"],
            ))
            out.append("")
        if sat.get("missing_notes"):
            out.append("> 卫星池数据缺失：" + "；".join(sat.get("missing_notes")))
            out.append("")

    # ---------------- 9. 数据口径、缺失与告警 ----------------
    out.append("## 9. 数据口径、缺失与告警\n")
    out.append("### 9.1 口径说明\n")
    out.append(
        f"- **跟踪误差**：index_type=\"{RC.TE_CALIBER_PRICE}\"，用价格指数（不含股息再投资）计算，"
        f"系统性高于全收益口径；质量评级已按该口径放宽阈值 ×{RC.TE_PRICE_RELAX:g}，避免误判降级。"
    )
    out.append(
        "- **跟踪差异**：年化日均收益差 = mean(ETF 日收益率 − 指数日收益率) × 250，负值代表跑输指数；"
        "代理指数（561380 / 399006）不计，数据不足标「—」。"
    )
    high_fee_rows = [
        r for r in diag.to_dict("records")
        if _num(r.get("fee_rate")) is not None and float(r.get("fee_rate")) >= RC.FEE_DRAG["warn_fee"]
    ]
    if high_fee_rows:
        fee_txt = "、".join(
            f"{r.get('code')} {r.get('name')} {float(r.get('fee_rate')):.2f}%" for r in high_fee_rows
        )
        out.append(
            f"- **高费率品种**（年费率 ≥{RC.FEE_DRAG['warn_fee']:.2f}%，持有 {RC.FEE_DRAG['years']} 年相对 "
            f"{RC.FEE_DRAG['base_fee']:.2f}% 基准损耗更大）：{fee_txt}。"
        )
    out.append("")

    out.append("### 9.2 分标的备注\n")
    note_lines = []
    for r in diag.to_dict("records"):
        segs = []
        for seg in str(r.get("notes") or "").split("；"):
            s = seg.strip()
            if not s:
                continue
            if ("买点待" in s) or ("卖点盯" in s) or s.startswith("同花顺盘中快照") \
                    or (s.startswith("相对 ") and "盘中参考" in s):
                continue
            if "折价扩大时避免二级恐慌卖出" in s or s.startswith("新股申购日历未接入"):
                continue
            segs.append(s)
        if not segs:
            continue
        flags_ = []
        if r.get("status_tag") == "数据缺失":
            flags_.append("关键估值数据缺失")
        if str(r.get("anchor_state") or "") == "降级":
            flags_.append("主锚已由框架接管" if str(r.get("code")) in RC.FRAMEWORK_TAKEOVER_ANCHORS else "主锚降级")
        flag_txt = f"（{'、'.join(flags_)}）" if flags_ else ""
        note_lines.append(f"- **{r.get('code')} {r.get('name')}**{flag_txt}：{'；'.join(segs)}")
    if note_lines:
        out.extend(note_lines)
    else:
        out.append("- 无")
    out.append("")

    out.append("### 9.3 数据质量与告警\n")
    recs_q = diag.to_dict("records")
    degraded = [r for r in recs_q
                if str(r.get("anchor_state") or "") == "降级"
                and str(r.get("code")) not in RC.FRAMEWORK_TAKEOVER_ANCHORS]
    covered = [r for r in recs_q if str(r.get("code")) in RC.FRAMEWORK_TAKEOVER_ANCHORS]
    q_lines: list[str] = []
    if degraded:
        q_lines.append(
            "- 主锚降级（数据缺失，使用替代锚 / 需人工确认）："
            + "、".join(f"{r.get('code')} {r.get('name')}" for r in degraded)
            + "（判断依据见 §5.2）"
        )
    for r in covered:
        q_lines.append(
            f"- {r.get('code')} {r.get('name')}：主锚估值数据缺失，"
            f"已由 {RC.FRAMEWORK_TAKEOVER_ANCHORS.get(str(r.get('code')))} 接管，"
            "不再计入「主锚降级 / 需人工确认」（判断依据见 §5.2）"
        )
    for w in warnings:
        q_lines.append(f"- ⚠️ 数据源告警：{w}")
    if sat and sat.get("missing_notes"):
        for m in sat.get("missing_notes") or []:
            q_lines.append(f"- 卫星池数据缺失：{m}")
    if q_lines:
        out.extend(q_lines)
    else:
        out.append("- 无")
    out.append("")
    out.append("> 本报告由本地规则引擎生成，仅作为个人决策脚手架，不构成投资建议。")
    return "\n".join(out)


def save_markdown(md: str, report_date: str | None = None) -> str:
    """保存日报，文件名按『报告生成日 / 持仓快照日』命名，避免与行情日混淆。

    报告正文顶部已标明「报告生成 / 行情基准 / 持仓快照」三元组；
    文件名只用报告日，保证每次刷新都能对应到当天生成的文件。
    """
    date_str = str(
        report_date or S.get_config("snapshot_date") or datetime.now().strftime("%Y-%m-%d")
    )[:10]
    C.EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = C.EXPORT_DIR / f"etf_report_{date_str}.md"
    path.write_text(md, encoding="utf-8")
    return str(path)
