"""Markdown 日报导出（PRD §9）。"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from . import config as C
from . import portfolio as P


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


def build_markdown(diag: pd.DataFrame, signals: list[dict], total_assets: float, cash: float,
                   warnings: list[str] | None = None, refresh_time: str | None = None) -> str:
    warnings = warnings or []
    data_date = str(diag["data_date"].dropna().max()) if not diag.empty and diag["data_date"].notna().any() else "未知"
    refresh_time = refresh_time or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_mv = float(pd.to_numeric(diag.get("market_value"), errors="coerce").fillna(0).sum()) if not diag.empty else 0.0
    position = (total_mv / total_assets * 100.0) if total_assets and total_assets > 0 else None

    out: list[str] = []
    out.append(f"# ETF 核心卫星监控日报（{data_date}）\n")
    out.append("## 1. 数据日期与刷新时间\n")
    out.append(f"- 数据日期：{data_date}")
    out.append(f"- 刷新时间：{refresh_time}\n")

    out.append("## 2. 账户概况与组合体检\n")
    out.append(f"- 账户总资产：{total_assets:,.2f} 元")
    out.append(f"- 可用现金：{cash:,.2f} 元")
    out.append(f"- 持仓市值：{total_mv:,.2f} 元")
    out.append(f"- 总仓位：{_fmt(position, 1, '%')}")
    ps = P.summarize(diag, total_assets, cash)
    out.append(
        f"- 组合体检：持仓 {ps['count']} 只；现金比例 {_fmt(ps['cash_pct'], 1, '%')}；"
        f"前三大集中度 {_fmt(ps['top3_pct'], 1, '%')}；重复配置 {ps['dup_pairs']} 对；"
        f"浮动盈亏 {ps['pnl_amount']:,.2f} 元"
    )
    out.append(
        f"- 再平衡规则：偏离目标权重 >{ps['deviation_pp']:.0f}pp 触发（P2/P3）；"
        f"季度检查窗口 {'/'.join(str(m) for m in ps['rebalance_months'])} 月；本期在窗口：{'是' if ps.get('rebalance_window') else '否'}"
    )
    alerts = P.health_alerts(ps)
    if alerts:
        for a in alerts:
            out.append(f"- 提示：{a}")
    out.append("")

    out.append("## 3. 诊断表\n")
    if diag.empty:
        out.append("（无数据）\n")
    else:
        rows = []
        for r in diag.to_dict("records"):
            rows.append([
                r.get("code"), r.get("name"), C.TYPE_LABELS.get(r.get("type"), r.get("type")),
                _fmt(r.get("current_weight"), 1, "%"), _fmt(r.get("target_weight"), 1, "%"),
                _fmt(r.get("pnl_pct"), 2, "%"),
                _fmt(r.get("deviation"), 1), _fmt(r.get("pe"), 2), _fmt(r.get("pe_pct"), 1, "%"),
                _fmt(r.get("dividend_yield"), 2, "%"), _fmt(r.get("premium_rate"), 2, "%"),
                r.get("anchor_name") or "—", r.get("anchor_value") or "—", r.get("anchor_judge") or "—",
                _fmt(r.get("fund_scale"), 1), _fmt(r.get("avg_amount_20d"), 2), _fmt(r.get("tracking_error"), 3),
                r.get("quality_grade") or "数据缺失",
                r.get("status_tag") or "数据缺失",
                "、".join(r.get("tags") or []) or "—",
            ])
        out.append(_table(
            pd.DataFrame(rows),
            ["代码", "名称", "类型", "当前权重", "目标权重", "盈亏%", "偏离(pp)", "PE", "PE分位", "股息率", "溢价率",
             "替代锚名称", "替代锚数值", "替代锚判断", "规模(亿)", "20日均成交额(亿)", "跟踪误差%", "质量评级",
             "状态", "附加标签"],
        ))
        out.append("")

    out.append("## 4. 行动清单（按优先级）\n")
    if not signals:
        out.append("（无）\n")
    else:
        for s in signals:
            amt = s.get("suggested_amount")
            sh = s.get("suggested_shares")
            tail = ""
            if amt:
                tail = f"；建议金额 {amt:,.0f} 元"
                if sh:
                    tail += f"（约 {int(sh)} 份）"
            out.append(f"- **[{s.get('priority')}] {s.get('code')} {s.get('name')} — {s.get('action')}**  ")
            out.append(f"  理由：{s.get('reason')}{tail}")
        out.append("")

    out.append("## 5. 数据缺失与异常说明\n")
    missing = []
    anchor_rows = [r for r in diag.to_dict("records") if r.get("anchor_name")]
    if anchor_rows:
        missing.append("**替代锚配置状态**")
        for r in anchor_rows:
            state = r.get("anchor_state") or "降级"
            missing.append(
                f"- {r.get('code')} {r.get('name')}：替代锚「{r.get('anchor_name')}」→ {state}；{r.get('anchor_judge') or '—'}"
            )
        missing.append("")
    for r in diag.to_dict("records"):
        if r.get("status_tag") == "数据缺失":
            missing.append(f"- {r.get('code')} {r.get('name')}：关键估值数据缺失（{r.get('notes') or '无估值源'}）")
        elif r.get("notes"):
            missing.append(f"- {r.get('code')} {r.get('name')}：{r.get('notes')}")
    for w in warnings:
        missing.append(f"- 数据源告警：{w}")
    out.append("\n".join(missing) if missing else "- 无")
    out.append("")
    out.append("> 本报告由本地规则引擎生成，仅作为个人决策脚手架，不构成投资建议。")
    return "\n".join(out)


def save_markdown(md: str, data_date: str) -> str:
    C.EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = C.EXPORT_DIR / f"etf_report_{data_date}.md"
    path.write_text(md, encoding="utf-8")
    return str(path)
