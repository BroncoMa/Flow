"""ETF 核心卫星配置与监控工具（自用版 v0.1）

运行：streamlit run app.py
"""

from __future__ import annotations

import json
from datetime import datetime

import pandas as pd
import streamlit as st

from etf_monitor import config as C
from etf_monitor import portfolio as P
from etf_monitor import report as RP
from etf_monitor import storage as S
from etf_monitor.pipeline import parse_codes, run_refresh

st.set_page_config(page_title=C.APP_NAME, layout="wide", initial_sidebar_state="collapsed")
S.init_db()

TYPE_OPTIONS = [C.TYPE_LABELS[k] for k in (C.TYPE_CORE, C.TYPE_SATELLITE, C.TYPE_ELIMINATE, C.TYPE_UNCLASSIFIED)]
PRIORITY_ORDER = ["P0", "P1", "P2", "P3", "P4", "P5", "P6"]


# ---------------------------------------------------------------------------
# 状态初始化：首次打开时载入最近一次快照
# ---------------------------------------------------------------------------
def _init_state() -> None:
    if "diag" in st.session_state:
        return
    snap = S.load_snapshot()
    st.session_state.diag = snap
    st.session_state.signals = S.load_signals()
    dates = S.list_snapshot_dates()
    st.session_state.snapshot_date = dates[0] if dates else ""
    st.session_state.warnings = []


_init_state()


def _fmt_num(v, nd=2, suffix=""):
    try:
        if v is None or pd.isna(v):
            return "数据缺失"
        return f"{float(v):.{nd}f}{suffix}"
    except Exception:
        return "数据缺失"


def _explain(row: dict) -> str:
    """把一只标的的指标数值与判定规则展开成可读文本。"""
    lines = []
    pe, pe_pct, pe_win = row.get("pe"), row.get("pe_pct"), row.get("pe_window")
    if pe is not None and not pd.isna(pe):
        pct_txt = f"{pe_pct:.1f}%（{pe_win}）" if pe_pct is not None and not pd.isna(pe_pct) else "分位数据缺失"
        lines.append(f"- PE(TTM)：{pe:.2f}，历史分位 {pct_txt}")
    else:
        lines.append("- PE(TTM)：数据缺失")
    pb, pb_pct, pb_win = row.get("pb"), row.get("pb_pct"), row.get("pb_window")
    if pb is not None and not pd.isna(pb):
        pct_txt = f"{pb_pct:.1f}%（{pb_win}）" if pb_pct is not None and not pd.isna(pb_pct) else "分位数据缺失"
        lines.append(f"- PB：{pb:.2f}，历史分位 {pct_txt}")
    else:
        lines.append("- PB：数据缺失")
    div = row.get("dividend_yield")
    lines.append(f"- 股息率：{_fmt_num(div, 2, '%')}")
    erp, erp_pct = row.get("erp"), row.get("erp_pct")
    if erp is not None and not pd.isna(erp):
        lines.append(f"- ERP（1/PE − 10Y国债）：{erp:.2f}%，历史分位 {_fmt_num(erp_pct, 1, '%')}")
    else:
        lines.append("- ERP：数据缺失")
    lines.append(f"- 近一年最大回撤：{_fmt_num(row.get('max_drawdown_250d'), 2, '%')}")
    if row.get("shares"):
        lines.append(
            f"- 持仓：{row.get('shares'):,.0f} 份，成本价 {_fmt_num(row.get('cost_price'), 3)}，"
            f"浮动盈亏 {_fmt_num(row.get('pnl_amount'), 0)} 元（{_fmt_num(row.get('pnl_pct'), 2, '%')}）"
        )
    lines.append(f"- 与沪深300相关性：60日 {_fmt_num(row.get('corr_60d'), 2)} / 250日 {_fmt_num(row.get('corr_250d'), 2)}")
    if row.get("dup_code"):
        lines.append(f"- 持仓间重复配置：与 {row.get('dup_code')} 相关性 {_fmt_num(row.get('dup_corr'), 2)}（>{C.CORR_WARN}）")
    if row.get("is_qdii"):
        lines.append(
            f"- QDII 溢价率：{_fmt_num(row.get('premium_rate'), 2, '%')}（市价 {_fmt_num(row.get('price'), 3)} / 净值 {_fmt_num(row.get('nav'), 4)}，净值日期 {row.get('nav_date') or '未知'}）"
        )
    # 状态判定依据
    status = row.get("status_tag")
    if row.get("is_commodity"):
        rule = "商品类：不套用 PE 分位，状态记为「规则待定」"
    elif row.get("is_bond"):
        rule = "债券类：不套用 PE 分位" + ("，短融视为现金替代，记为「现金管理」" if status == "现金管理" else "，状态记为「规则待定」")
    elif row.get("is_dividend"):
        rule = f"红利类：股息率 ≥{C.DIV_YIELD_LOW:.0f}% 低估，{C.DIV_YIELD_HIGH:.0f}%~{C.DIV_YIELD_LOW:.0f}% 合理，<{C.DIV_YIELD_HIGH:.0f}% 偏高"
    else:
        rule = f"宽基/行业：PE 分位 <{C.PE_PCT_LOW:.0f}% 低估，{C.PE_PCT_LOW:.0f}%~{C.PE_PCT_HIGH:.0f}% 合理，>{C.PE_PCT_HIGH:.0f}% 偏高，>{C.PE_PCT_EXTREME:.0f}% 高估"
    lines.append(f"- 判定规则：{rule} → 状态「{status}」")
    if row.get("anchor_name"):
        lines.append(
            f"- 替代锚：{row.get('anchor_name')}｜数值：{row.get('anchor_value')}｜判断：{row.get('anchor_judge')}"
            f"（配置状态：{row.get('anchor_state')}）"
        )
    lines.append(
        f"- ETF 质量：规模 {_fmt_num(row.get('fund_scale'), 1, '亿')}｜20日均成交额 {_fmt_num(row.get('avg_amount_20d'), 2, '亿')}｜"
        f"跟踪误差 {_fmt_num(row.get('tracking_error'), 3, '%')}｜评级「{row.get('quality_grade') or '数据缺失'}」"
        + (f"（{row.get('quality_note')}）" if row.get("quality_note") else "")
    )
    if row.get("notes"):
        lines.append(f"- 备注：{row.get('notes')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 顶部输入区
# ---------------------------------------------------------------------------
st.title("ETF 核心卫星配置与监控工具 · 自用版 v0.1")

inst = S.load_instruments()
hold = S.load_holdings()
codes_default = ",".join(inst["code"].tolist()) if not inst.empty else ",".join(p["code"] for p in C.DEFAULT_POOL)
saved_assets = S.get_config("total_assets", 0.0) or 0.0
saved_cash = S.get_config("cash_available", 0.0) or 0.0

with st.container(border=True):
    c1, c2, c3, c4 = st.columns([3.2, 1.2, 1.2, 1.0])
    codes_text = c1.text_input("ETF 代码列表（逗号分隔）", value=codes_default, key="codes_text")
    total_assets = c2.number_input("账户总资产(元)", min_value=0.0, value=float(saved_assets), step=1000.0, format="%.2f")
    cash = c3.number_input("可用现金(元)", min_value=0.0, value=float(saved_cash), step=1000.0, format="%.2f")
    refresh_clicked = c4.button("刷新数据", type="primary", width="stretch")

    st.caption("首次使用请先在下方配置表填写：类型（核心/卫星/淘汰）、目标权重%、持仓份数、成本价，点「保存配置」后再刷新数据。")

# ---------------------------------------------------------------------------
# 可编辑配置表
# ---------------------------------------------------------------------------
price_map: dict[str, float] = {}
diag_state: pd.DataFrame = st.session_state.diag
if diag_state is not None and not diag_state.empty:
    price_map = {r["code"]: r["price"] for r in diag_state.to_dict("records")}

cfg_rows = []
for r in inst.to_dict("records"):
    h = hold[hold["code"] == r["code"]] if not hold.empty else pd.DataFrame()
    shares = float(h["shares"].iloc[0]) if not h.empty and pd.notna(h["shares"].iloc[0]) else 0.0
    cost = float(h["cost_price"].iloc[0]) if not h.empty and pd.notna(h["cost_price"].iloc[0]) else 0.0
    price = price_map.get(r["code"])
    override = r.get("dividend_yield_override")
    override = float(override) if override is not None and pd.notna(override) and float(override) > 0 else 0.0
    cfg_rows.append({
        "代码": r["code"],
        "名称": r["name"],
        "类型": C.TYPE_LABELS.get(r["type"], "未分类"),
        "目标权重%": float(r["target_weight"] or 0.0),
        "跟踪指数": r["index_code"] or "",
        "股息率覆盖%": override,
        "持仓份数": shares,
        "成本价": cost,
        "现价": price,
        "持仓市值": round(shares * price, 2) if price else 0.0,
    })
cfg_df = pd.DataFrame(cfg_rows)

with st.form("cfg_form"):
    st.markdown("**标的配置表**")
    edited = st.data_editor(
        cfg_df,
        hide_index=True,
        width="stretch",
        num_rows="fixed",
        disabled=["代码", "名称", "现价", "持仓市值"],
        column_config={
            "代码": st.column_config.TextColumn("代码", width="small"),
            "名称": st.column_config.TextColumn("名称", width="medium"),
            "类型": st.column_config.SelectboxColumn("类型", options=TYPE_OPTIONS, width="small"),
            "目标权重%": st.column_config.NumberColumn("目标权重%", min_value=0.0, max_value=100.0, step=0.5, format="%.1f"),
            "跟踪指数": st.column_config.TextColumn("跟踪指数（估值用）", width="small", help="中证系指数代码，如 000300 / 000905 / 930713 / 000680；留空则无估值"),
            "股息率覆盖%": st.column_config.NumberColumn(
                "股息率覆盖%", min_value=0.0, max_value=20.0, step=0.1, format="%.2f",
                help="本地无股息率数据源的红利类（如港股红利 513920）可手工填写，0 表示不覆盖",
            ),
            "持仓份数": st.column_config.NumberColumn("持仓份数", min_value=0.0, step=100.0, format="%.0f"),
            "成本价": st.column_config.NumberColumn("成本价", min_value=0.0, step=0.001, format="%.3f"),
            "现价": st.column_config.NumberColumn("现价", format="%.3f"),
            "持仓市值": st.column_config.NumberColumn("持仓市值", format="%.0f"),
        },
        key="cfg_editor",
    )
    f1, f2, f3 = st.columns([1.2, 1.2, 5])
    save_clicked = f1.form_submit_button("保存配置")
    target_sum = float(pd.to_numeric(edited["目标权重%"], errors="coerce").fillna(0).sum()) if not edited.empty else 0.0
    if target_sum > 100.0 + 1e-6:
        f2.warning(f"目标权重合计 {target_sum:.1f}% > 100%")
    else:
        f2.caption(f"目标权重合计 {target_sum:.1f}% · 现金目标 {max(100.0 - target_sum, 0):.1f}%")

if save_clicked:
    inst_rows, hold_rows = [], []
    for r in edited.to_dict("records"):
        code = str(r["代码"]).zfill(6)
        override = r.get("股息率覆盖%")
        override = float(override) if override is not None and pd.notna(override) and float(override) > 0 else None
        inst_rows.append({
            "code": code,
            "name": r["名称"],
            "type": C.LABEL_TO_TYPE.get(r["类型"], C.TYPE_UNCLASSIFIED),
            "target_weight": float(r["目标权重%"] or 0.0),
            "index_code": str(r["跟踪指数"] or "").strip(),
            "dividend_yield_override": override,
        })
        hold_rows.append({"code": code, "shares": float(r["持仓份数"] or 0.0), "cost_price": float(r["成本价"] or 0.0)})
    old = S.load_instruments().set_index("code")
    merged = []
    for row in inst_rows:
        o = old.loc[row["code"]] if row["code"] in old.index else None
        for k in ("is_dividend", "is_qdii", "is_bond", "is_commodity"):
            row[k] = int(o[k]) if o is not None else 0
        merged.append(row)
    S.save_instruments(pd.DataFrame(merged))
    S.save_holdings(pd.DataFrame(hold_rows))
    S.set_config("total_assets", total_assets)
    S.set_config("cash_available", cash)
    st.success("配置已保存。修改持仓/权重后请点击「刷新数据」重新生成诊断与行动清单。")

# ---------------------------------------------------------------------------
# 刷新
# ---------------------------------------------------------------------------
if refresh_clicked:
    codes = parse_codes(codes_text)
    if not codes:
        st.error("未解析到有效的 6 位 ETF 代码。")
    else:
        with st.spinner("正在拉取行情与估值并计算（首次约 20~40 秒，之后有缓存会更快）..."):
            inst_now = S.load_instruments()
            hold_now = S.load_holdings()
            try:
                res = run_refresh(codes, inst_now, hold_now, float(total_assets), float(cash))
                st.session_state.diag = res.diag
                st.session_state.signals = res.signals
                st.session_state.warnings = res.warnings
                st.session_state.snapshot_date = res.snapshot_date
                st.session_state.refreshed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            except Exception as e:  # noqa: BLE001
                st.error(f"刷新失败：{type(e).__name__}: {e}")
                st.session_state.warnings = [f"刷新失败：{e}"]

diag: pd.DataFrame = st.session_state.diag
signals: list[dict] = st.session_state.signals or []
warnings: list[str] = st.session_state.warnings or []

if warnings:
    with st.expander(f"数据源告警（{len(warnings)}）", expanded=False):
        for w in warnings:
            st.write("- " + str(w))

if diag is None or diag.empty:
    st.info("还没有数据。请先填写配置表并保存，然后点击「刷新数据」。")
    st.stop()

data_date = str(diag["data_date"].dropna().max()) if diag["data_date"].notna().any() else "未知"
total_mv = float(pd.to_numeric(diag["market_value"], errors="coerce").fillna(0).sum())
pos_pct = (total_mv / total_assets * 100.0) if total_assets and total_assets > 0 else None
st.markdown(
    f"**数据日期**：{data_date}　|　**账户总资产**：{total_assets:,.0f} 元　|　**可用现金**：{cash:,.0f} 元　|　"
    f"**持仓市值**：{total_mv:,.0f} 元　|　**总仓位**：{_fmt_num(pos_pct, 1, '%')}"
)

# ---------------------------------------------------------------------------
# 组合体检
# ---------------------------------------------------------------------------
ps = P.summarize(diag, float(total_assets), float(cash))
alerts = P.health_alerts(ps)
with st.container(border=True):
    st.markdown("**组合体检**")
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("总仓位", _fmt_num(ps["position_pct"], 1, "%"))
    m2.metric("现金比例", _fmt_num(ps["cash_pct"], 1, "%"))
    m3.metric("持仓数量", f"{ps['count']} 只")
    m4.metric("前三大集中度", _fmt_num(ps["top3_pct"], 1, "%"))
    m5.metric("重复配置", f"{ps['dup_pairs']} 对")
    m6.metric("浮动盈亏", f"{ps['pnl_amount']:,.0f} 元" if ps["pnl_amount"] else "—")
    if alerts:
        for a in alerts:
            st.markdown(f"- {a}")
    else:
        st.caption("组合层面无明显告警。")
    win_txt = "是" if ps.get("rebalance_window") else "否"
    st.caption(
        f"再平衡规则：偏离目标权重 >{ps['deviation_pp']:.0f}pp 触发补仓/减仓（P2/P3）；"
        f"季度检查窗口 {'/'.join(str(m) for m in ps['rebalance_months'])} 月；本期是否在窗口：{win_txt}"
    )

left, right = st.columns([2.15, 1.0])

# ---------------------------------------------------------------------------
# 诊断区
# ---------------------------------------------------------------------------
with left:
    st.subheader("诊断区")
    view = diag.copy()
    view["type_label"] = view["type"].map(lambda t: C.TYPE_LABELS.get(t, t))
    view["tags_str"] = view["tags"].apply(lambda t: "、".join(t) if isinstance(t, (list, tuple)) else (t or ""))
    show_cols = [
        "code", "name", "type_label", "price", "market_value", "pnl_pct", "current_weight", "target_weight", "deviation",
        "pe", "pe_pct", "dividend_yield", "erp", "erp_pct", "max_drawdown_250d",
        "corr_60d", "corr_250d", "premium_rate", "anchor_name", "anchor_value", "anchor_judge",
        "fund_scale", "avg_amount_20d", "tracking_error", "quality_grade",
        "status_tag", "tags_str", "data_date",
    ]
    st.dataframe(
        view[show_cols],
        hide_index=True,
        width="stretch",
        height=min(38 * (len(view) + 1) + 10, 620),
        column_config={
            "code": st.column_config.TextColumn("代码", width="small"),
            "name": st.column_config.TextColumn("名称", width="medium"),
            "type_label": st.column_config.TextColumn("类型", width="small"),
            "price": st.column_config.NumberColumn("最新价", format="%.3f"),
            "market_value": st.column_config.NumberColumn("持仓市值", format="%.0f"),
            "pnl_pct": st.column_config.NumberColumn("盈亏%", format="%+.2f"),
            "current_weight": st.column_config.NumberColumn("当前权重%", format="%.1f"),
            "target_weight": st.column_config.NumberColumn("目标权重%", format="%.1f"),
            "deviation": st.column_config.NumberColumn("偏离(pp)", format="%+.1f"),
            "pe": st.column_config.NumberColumn("PE", format="%.2f"),
            "pe_pct": st.column_config.NumberColumn("PE分位%", format="%.1f"),
            "dividend_yield": st.column_config.NumberColumn("股息率%", format="%.2f"),
            "erp": st.column_config.NumberColumn("ERP%", format="%.2f"),
            "erp_pct": st.column_config.NumberColumn("ERP分位%", format="%.1f"),
            "max_drawdown_250d": st.column_config.NumberColumn("近一年最大回撤%", format="%.1f"),
            "corr_60d": st.column_config.NumberColumn("60日相关性", format="%.2f"),
            "corr_250d": st.column_config.NumberColumn("250日相关性", format="%.2f"),
            "premium_rate": st.column_config.NumberColumn("QDII溢价率%", format="%.2f"),
            "anchor_name": st.column_config.TextColumn("替代锚名称", width="medium"),
            "anchor_value": st.column_config.TextColumn("替代锚数值", width="medium"),
            "anchor_judge": st.column_config.TextColumn("替代锚判断", width="large"),
            "fund_scale": st.column_config.NumberColumn("规模(亿)", format="%.1f"),
            "avg_amount_20d": st.column_config.NumberColumn("20日均成交额(亿)", format="%.2f"),
            "tracking_error": st.column_config.NumberColumn("跟踪误差%", format="%.3f"),
            "quality_grade": st.column_config.TextColumn("质量评级", width="small"),
            "status_tag": st.column_config.TextColumn("状态", width="small"),
            "tags_str": st.column_config.TextColumn("附加标签", width="small"),
            "data_date": st.column_config.TextColumn("数据日期", width="small"),
        },
    )
    st.caption("点开下方标的查看指标数值与判定依据：")
    for r in view.to_dict("records"):
        title = f"{r['code']} {r['name']} · {r['status_tag']}" + (f" · {'、'.join(r['tags'])}" if r.get("tags") else "")
        with st.expander(title):
            st.markdown(_explain(r))

# ---------------------------------------------------------------------------
# 行动区
# ---------------------------------------------------------------------------
with right:
    st.subheader("行动区")
    if not signals:
        st.info("暂无行动建议。")
    else:
        for s in signals:
            amount = s.get("suggested_amount")
            shares = s.get("suggested_shares")
            st.markdown(f"**{s['priority']} · {s['code']} {s['name']}**")
            st.markdown(f"**{s['action']}**")
            st.write(s.get("reason") or "")
            if amount:
                extra = f"建议金额约 {amount:,.0f} 元"
                if shares:
                    extra += f"（约 {int(shares)} 份）"
                st.caption(extra)
            st.divider()

# ---------------------------------------------------------------------------
# 日报导出 + 历史对比
# ---------------------------------------------------------------------------
st.subheader("日报与历史快照")
e1, e2, e3 = st.columns([1.0, 1.0, 3.0])
with e1:
    if st.button("生成 Markdown 日报"):
        md = RP.build_markdown(diag, signals, float(total_assets), float(cash), warnings)
        path = RP.save_markdown(md, data_date)
        st.session_state["md_text"] = md
        st.session_state["md_path"] = path
        st.success(f"已保存：{path}")
if "md_text" in st.session_state:
    with e2:
        st.download_button(
            "下载日报",
            data=st.session_state["md_text"],
            file_name=f"etf_report_{data_date}.md",
            mime="text/markdown",
        )

dates = S.list_snapshot_dates()
if len(dates) >= 2:
    with st.expander("快照对比（上周 vs 本周）", expanded=False):
        prev_date = st.selectbox("选择对比基准日期", dates[1:], index=0, key="cmp_date")
        prev = S.load_snapshot(prev_date)
        cur = diag
        if not prev.empty:
            m = cur.merge(prev, on="code", how="left", suffixes=("", "_old"))
            rows = []
            for r in m.to_dict("records"):
                old_status = r.get("status_tag_old") or "—"
                old_pe = r.get("pe_pct_old")
                old_w = r.get("current_weight_old")
                old_price = r.get("price_old")
                rows.append({
                    "代码": r["code"],
                    "名称": r["name"],
                    "状态（旧→新）": f"{old_status} → {r['status_tag']}",
                    "PE分位（旧→新）": f"{_fmt_num(old_pe, 1, '%')} → {_fmt_num(r.get('pe_pct'), 1, '%')}",
                    "当前权重（旧→新）": f"{_fmt_num(old_w, 1, '%')} → {_fmt_num(r.get('current_weight'), 1, '%')}",
                    "价格变化%": _fmt_num(((r["price"] - old_price) / old_price * 100.0) if r.get("price") and old_price else None, 2, "%"),
                })
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
else:
    st.caption("目前只有一次快照，下一次刷新后即可查看「上周 vs 本周」变化。")

st.caption("本工具仅作个人决策脚手架：所有结论均来自本地规则引擎，不构成投资建议。")
