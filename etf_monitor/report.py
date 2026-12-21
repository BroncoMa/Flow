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
    snapshot_date = str(S.get_config("snapshot_date", "") or refresh_time[:10])
    market_data_date = str(S.get_config("market_data_date", "") or data_date)
    out.append(f"- 行情日期：{market_data_date}（最近交易日收盘价）")
    out.append(f"- 快照日期：{snapshot_date}（本次刷新/持仓录入日）")
    if snapshot_date != market_data_date:
        out.append(f"- 口径提示：快照日期 {snapshot_date} 晚于行情日期 {market_data_date}，价格/盈亏/权重按行情日收盘计算，口径可能滞后")
    else:
        out.append("- 口径提示：快照日期与行情日期一致")
    out.append(f"- 刷新时间：{refresh_time}\n")

    out.append("## 2. 账户概况与组合体检\n")
    ms_raw = S.get_config("market_state")
    ms = None
    if ms_raw:
        try:
            ms = json.loads(ms_raw) if isinstance(ms_raw, str) else ms_raw
        except Exception:
            ms = None
    if ms and ms.get("ok"):
        out.append(
            f"- 市场状态（三势战法 · {ms.get('index_name')}，{ms.get('date')}）：**{ms.get('label')}**；"
            f"30日涨幅 {ms.get('ret30', 0):+.2f}%，30日振幅 {ms.get('amp30', 0):.2f}%，"
            f"60日跌幅 {ms.get('ret60', 0):+.2f}% → 建议：{ms.get('advice')}（{ms.get('note')}）"
        )
    else:
        out.append("- 市场状态：数据缺失（刷新数据后生成）")
    out.append(f"- 账户总资产：{total_assets:,.2f} 元（录入值）")
    out.append(f"- 可用现金：{cash:,.2f} 元")
    out.append(f"- 持仓市值：{total_mv:,.2f} 元（最新持仓快照）")
    out.append(f"- 总仓位：{_fmt(position, 1, '%')}")
    ps = P.summarize(diag, total_assets, cash)
    out.append(
        f"- 组合体检：持仓 {ps['held_count']} 只（以最新持仓快照为准）；现金比例 {_fmt(ps['cash_pct'], 1, '%')}"
        + (f"（目标 {ps['target_cash_pct']:.1f}%）" if ps.get("target_cash_pct") else "")
        + f"；前三大集中度 {_fmt(ps['top3_pct'], 1, '%')}；重复配置 {ps['dup_pairs']} 对；"
        f"浮动盈亏 {ps['pnl_amount']:,.2f} 元（{_fmt(ps.get('pnl_pct'), 2, '%')}）"
    )
    out.append(
        f"- 再平衡规则：偏离目标权重 >{ps['deviation_pp']:.0f}pp 触发（P2/P3）；"
        f"季度检查窗口 {'/'.join(str(m) for m in ps['rebalance_months'])} 月；本期在窗口：{'是' if ps.get('rebalance_window') else '否'}"
    )
    bs = S.batch_stats()
    out.append(
        f"- 批次跟踪：进行中批次 {bs['active_count']} 条（待执行 {bs['pending_count']} / 进行中 {bs['running_count']}，"
        f"已完成 {bs['done_count']}）；累计已执行金额 {bs['executed_amount']:,.2f} 元"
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
                r.get("premium_grade") or "—", _fmt(r.get("rsi6"), 1),
                r.get("anchor_name") or "—", r.get("anchor_value") or "—", r.get("anchor_judge") or "—",
                _fmt(r.get("fund_scale"), 1), _fmt(r.get("avg_amount_20d"), 2), _fmt(r.get("tracking_error"), 3),
                _fmt(r.get("tracking_difference"), 3),
                r.get("quality_grade") or "数据缺失", _fmt(r.get("fee_rate"), 2), r.get("fee_tip") or "—",
                r.get("status_tag") or "数据缺失",
                "、".join(r.get("tags") or []) or "—",
            ])
        out.append(_table(
            pd.DataFrame(rows),
            ["代码", "名称", "类型", "当前权重", "目标权重", "盈亏%", "偏离(pp)", "PE", "PE分位", "股息率", "溢价率",
             "溢价档位", "RSI6", "替代锚名称", "替代锚数值", "替代锚判断", "规模(亿)", "20日均成交额(亿)", "跟踪误差%",
             "跟踪差异%", "质量评级", "费率%", "费率提示", "状态", "附加标签"],
        ))
        out.append(
            f"\n> RSI6（{RC.RSI['period']}日）仅作辅助止盈提示：>{RC.RSI['warn']:.0f} 标黄、>{RC.RSI['alert']:.0f} 标红，不自动生成卖出指令；"
            "跨境ETF溢价三档：<8% 优选 / 8%~10% 观望 / >=10% 放弃。"
        )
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
            out.append(f"  理由：{s.get('reason')}{tail}  ")
            out.append(f"  批次：{S.batch_status_text(s)}")
        out.append("")

    out.append("## 5. 数据缺失与异常说明\n")
    missing = [
        "- 跟踪差异口径：跟踪差异=年化日均收益差，负值代表跑输指数"
        "（mean(ETF日收益率 − 指数日收益率) × 250）；代理指数（561380/399006）不计，数据不足标「数据缺失」"
    ]
    high_fee_rows = [
        r for r in diag.to_dict("records")
        if r.get("fee_rate") is not None and not pd.isna(r.get("fee_rate"))
        and float(r.get("fee_rate")) >= RC.FEE_DRAG["warn_fee"]
    ]
    if high_fee_rows:
        fee_txt = "、".join(
            f"{r.get('code')} {r.get('name')} {float(r.get('fee_rate')):.2f}%" for r in high_fee_rows
        )
        missing.append(
            f"- 高费率品种（年费率 ≥{RC.FEE_DRAG['warn_fee']:.2f}%，持有{RC.FEE_DRAG['years']}年相对"
            f"{RC.FEE_DRAG['base_fee']:.2f}%基准损耗更大）：{fee_txt}"
        )
    anchor_rows = [r for r in diag.to_dict("records") if r.get("anchor_name")]
    if anchor_rows:
        missing.append("")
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
    sat_raw = S.get_config("satellite_rotation")
    sat = None
    if sat_raw:
        try:
            sat = json.loads(sat_raw) if isinstance(sat_raw, str) else sat_raw
        except Exception:
            sat = None
    if sat and sat.get("missing_notes"):
        for m in sat.get("missing_notes") or []:
            missing.append(f"- 卫星池数据缺失：{m}")
    out.append("\n".join(missing) if missing else "- 无")
    out.append("")

    out.append(f"## 6. 网格参考（基准价 ±{RC.GRID['range_pct']:.0f}% · {RC.GRID['levels']} 份，可配置）\n")
    grid_df = G.build_grid(diag)
    excluded = G.high_price_excluded(diag)
    if excluded:
        ex_txt = "、".join(
            f"{e['code']} {e['name']}（{e['price']:.2f} 元，一手 {e['lot_amount']:,.0f} 元）" for e in excluded
        )
        out.append(
            f"> 已排除（单价 >{RC.GRID['max_price']:.0f} 元，一手金额 >1 万，默认不参与 ±{RC.GRID['range_pct']:.0f}%/{RC.GRID['levels']} 份网格，"
            f"该品种单价高、网格不适用/需手工调整）：{ex_txt}"
        )
        out.append("")
    if grid_df.empty:
        out.append("（无）\n")
    else:
        g_rows = [[
            r.get("代码"), r.get("名称"), _fmt(r.get("基准价"), 3), _fmt(r.get("下沿"), 3), _fmt(r.get("上沿"), 3),
            _fmt(r.get("上沿%"), 1, "%"), _fmt(r.get("下沿%"), 1, "%"),
            _fmt(r.get("每格步长%"), 2, "%"), r.get("当前档位"), _fmt(r.get("下一买入价"), 3),
            _fmt(r.get("下一卖出价"), 3), r.get("每份份数"), _fmt(r.get("每份金额"), 0), r.get("说明") or "—",
        ] for r in grid_df.to_dict("records")]
        out.append(_table(
            pd.DataFrame(g_rows),
            ["代码", "名称", "基准价", "下沿", "上沿", "上沿%", "下沿%", "每格步长%", "当前档位",
             "下一买入价", "下一卖出价", "每份份数", "每份金额", "说明"],
        ))
        out.append("")
    out.append("## 7. 卫星轮动参考（月度调仓）\n")
    if not sat or not sat.get("enabled"):
        out.append("- 未启用卫星轮动（未配置卫星池或卫星池无持仓/无候选）")
    else:
        out.append(f"- 提示：{sat.get('monthly_note') or '本月卫星轮动参考（月度调仓，非日频信号）'}；P7 独立于核心仓 P0–P6，不混入 §4")
        out.append(
            f"- 卫星总仓：{sat.get('total_weight_pct', 0.0):.1f}% / 上限 {sat.get('total_limit_pct', 0.0):.0f}%；"
            f"单行业上限 {sat.get('single_industry_limit_pct', 0.0):.0f}%"
        )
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
        out.append("**本月候选 / 调出清单**")
        if not sigs7:
            out.append("- 无候选 / 无调出")
        else:
            for s in sigs7:
                amt = s.get("suggested_amount")
                sh = s.get("suggested_shares")
                tail = ""
                if amt:
                    tail = f"；建议金额 {amt:,.0f} 元"
                    if sh:
                        tail += f"（约 {int(sh)} 份）"
                out.append(f"- **[P7] {s.get('code')} {s.get('name')} — {s.get('action')}**  ")
                out.append(f"  理由：{s.get('reason')}{tail}")
        rows7 = sat.get("rows") or []
        if rows7:
            out.append("")
            out.append("**卫星池评估明细**")
            t_rows = []
            for r in rows7:
                cond = r.get("entry_conditions") or {}
                cond_txt = "、".join(f"{k}{'✓' if v else '✗'}" for k, v in cond.items())
                exit_txt = "；".join(r.get("exit_reasons") or []) or "—"
                t_rows.append([
                    r.get("code"), r.get("name"), r.get("industry"), "是" if r.get("held") else "否",
                    _fmt(r.get("weight_pct"), 1, "%"), _fmt(r.get("pe_pct"), 1, "%"), _fmt(r.get("avg_amount_20d"), 2),
                    _fmt(r.get("ret_20d"), 2, "%"), _fmt(r.get("excess_60d"), 2), r.get("rank_ret20") or "—",
                    f"{r.get('entry_count', 0)}/3（{cond_txt}）", exit_txt,
                ])
            out.append(_table(
                pd.DataFrame(t_rows),
                ["代码", "名称", "行业", "持仓", "权重", "PE分位", "20日均成交额(亿)", "20日涨幅",
                 "60日超额(pp)", "20日排名", "入场条件", "出场触发"],
            ))
        if sat.get("missing_notes"):
            out.append("")
            out.append("> 卫星池数据缺失：" + "；".join(sat.get("missing_notes")))
    out.append("")
    out.append("> 本报告由本地规则引擎生成，仅作为个人决策脚手架，不构成投资建议。")
    return "\n".join(out)


def save_markdown(md: str, data_date: str) -> str:
    C.EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = C.EXPORT_DIR / f"etf_report_{data_date}.md"
    path.write_text(md, encoding="utf-8")
    return str(path)
