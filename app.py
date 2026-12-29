"""ETF 核心卫星配置与监控工具（自用版 v0.1）

运行：streamlit run app.py
"""

from __future__ import annotations

import json
from datetime import datetime

import pandas as pd
import streamlit as st

from etf_monitor import config as C
from etf_monitor import grid as G
from etf_monitor import metrics as M
from etf_monitor import portfolio as P
from etf_monitor import report as RP
from etf_monitor import rules_config as RC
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
    rsi6 = row.get("rsi6")
    if rsi6 is not None and not pd.isna(rsi6):
        rsi_txt = ""
        if float(rsi6) > RC.RSI["alert"]:
            rsi_txt = f"（>{RC.RSI['alert']:.0f} 标红，辅助止盈提示，不生成卖出指令）"
        elif float(rsi6) > RC.RSI["warn"]:
            rsi_txt = f"（>{RC.RSI['warn']:.0f} 标黄，辅助止盈提示，不生成卖出指令）"
        lines.append(f"- RSI6：{float(rsi6):.2f}{rsi_txt}")
    else:
        lines.append("- RSI6：数据缺失")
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
        lines.append(
            f"- 跨境溢价三档：{row.get('premium_grade') or '数据缺失'}（<8% 优选 / 8%~10% 观望 / >=10% 放弃）"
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
        f"跟踪误差 {_fmt_num(row.get('tracking_error'), 3, '%')}｜跟踪差异 {_fmt_num(row.get('tracking_difference'), 3, '%')}"
        f"（年化日均收益差，负值代表跑输指数）｜评级「{row.get('quality_grade') or '数据缺失'}」"
        + (f"（{row.get('quality_note')}）" if row.get("quality_note") else "")
    )
    if row.get("fee_rate") is not None and not pd.isna(row.get("fee_rate")):
        fee_line = f"- 综合费率（管理费+托管费）：{float(row.get('fee_rate')):.2f}%"
        if row.get("fee_tip"):
            fee_line += f"；{row.get('fee_tip')}"
        lines.append(fee_line)
    if row.get("stop_loss"):
        lines.append(
            f"- 止损规则：浮亏 {_fmt_num(row.get('pnl_pct'), 1, '%')}（≤{RC.STOP_LOSS['loss_pct']:.0f}%）且当前权重 "
            f"{_fmt_num(row.get('current_weight'), 2, '%')}（<{RC.STOP_LOSS['weight_max']:.0f}%）→ 自动并入淘汰池（P0），不占用 P2"
        )
    if row.get("grid_up_pct") or row.get("grid_down_pct"):
        lines.append(
            f"- 网格覆盖：上沿 {_fmt_num(row.get('grid_up_pct'), 1, '%') if row.get('grid_up_pct') else '继承全局'} / "
            f"下沿 {_fmt_num(row.get('grid_down_pct'), 1, '%') if row.get('grid_down_pct') else '继承全局'}"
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
    g_up = r.get("grid_up_pct")
    g_up = float(g_up) if g_up is not None and pd.notna(g_up) and float(g_up) > 0 else 0.0
    g_down = r.get("grid_down_pct")
    g_down = float(g_down) if g_down is not None and pd.notna(g_down) and float(g_down) > 0 else 0.0
    cfg_rows.append({
        "代码": r["code"],
        "名称": r["name"],
        "类型": C.TYPE_LABELS.get(r["type"], "未分类"),
        "目标权重%": float(r["target_weight"] or 0.0),
        "跟踪指数": r["index_code"] or "",
        "股息率覆盖%": override,
        "网格上沿%": g_up,
        "网格下沿%": g_down,
        "池类型": str(r.get("pool_type") or "core"),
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
            "网格上沿%": st.column_config.NumberColumn(
                "网格上沿%", min_value=0.0, max_value=50.0, step=0.5, format="%.1f",
                help="可选：单只网格基准价上方百分比，0=继承全局（±20%）；创业板/科创等可设 8%",
            ),
            "网格下沿%": st.column_config.NumberColumn(
                "网格下沿%", min_value=0.0, max_value=50.0, step=0.5, format="%.1f",
                help="可选：单只网格基准价下方百分比，0=继承全局（±20%）；红利/中证500 等可设 5%",
            ),
            "池类型": st.column_config.SelectboxColumn(
                "池类型", options=list(RC.POOL_TYPES), width="small",
                help="core 核心 / satellite 卫星（进入 P7 卫星轮动） / cash 现金 / excluded 排除",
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
        g_up = r.get("网格上沿%")
        g_up = float(g_up) if g_up is not None and pd.notna(g_up) and float(g_up) > 0 else None
        g_down = r.get("网格下沿%")
        g_down = float(g_down) if g_down is not None and pd.notna(g_down) and float(g_down) > 0 else None
        inst_rows.append({
            "code": code,
            "name": r["名称"],
            "type": C.LABEL_TO_TYPE.get(r["类型"], C.TYPE_UNCLASSIFIED),
            "target_weight": float(r["目标权重%"] or 0.0),
            "index_code": str(r["跟踪指数"] or "").strip(),
            "dividend_yield_override": override,
            "grid_up_pct": g_up,
            "grid_down_pct": g_down,
            "pool_type": r.get("池类型") or "core",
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
    # 用户已在页面保存过配置：目标权重种子不再覆盖
    S.set_config("targets_user_saved", "1")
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
snap_d = str(S.get_config("snapshot_date", "") or "")
mkt_d = str(S.get_config("market_data_date", "") or "")
if snap_d and mkt_d and snap_d != mkt_d:
    st.caption(
        f"口径提示：快照日期 {snap_d} 晚于行情日期 {mkt_d}，价格/盈亏/权重按行情日收盘计算，口径可能滞后。"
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
    m3.metric("持仓数量", f"{ps['held_count']} 只")
    m4.metric("前三大集中度", _fmt_num(ps["top3_pct"], 1, "%"))
    m5.metric("重复配置", f"{ps['dup_pairs']} 对")
    m6.metric("浮动盈亏", f"{ps['pnl_amount']:,.0f} 元" if ps["pnl_amount"] else "—")
    if alerts:
        for a in alerts:
            st.markdown(f"- {a}")
    else:
        st.caption("组合层面无明显告警。")
    win_txt = "是" if ps.get("rebalance_window") else "否"
    cash_tgt_txt = f"；现金目标 {ps['target_cash_pct']:.1f}%" if ps.get("target_cash_pct") else ""
    st.caption(
        f"口径：总市值/浮动盈亏/持仓只数统一以最新持仓快照为准{cash_tgt_txt}。"
        f"再平衡规则：偏离目标权重 >{ps['deviation_pp']:.0f}pp 触发补仓/减仓（P2/P3）；"
        f"季度检查窗口 {'/'.join(str(m) for m in ps['rebalance_months'])} 月；本期是否在窗口：{win_txt}"
    )

# ---------------------------------------------------------------------------
# 市场状态（三势战法 · 上证指数）
# ---------------------------------------------------------------------------
ms_raw = S.get_config("market_state")
ms = None
if ms_raw:
    try:
        ms = json.loads(ms_raw) if isinstance(ms_raw, str) else ms_raw
    except Exception:
        ms = None
with st.container(border=True):
    st.markdown("**市场状态（三势战法 · 上证指数）**")
    if ms and ms.get("ok"):
        s1, s2, s3, s4 = st.columns([1.3, 1.0, 1.0, 1.0])
        s1.metric("状态", ms.get("label"))
        s2.metric("30日涨幅", f"{ms.get('ret30', 0):+.2f}%")
        s3.metric("30日振幅", f"{ms.get('amp30', 0):.2f}%")
        s4.metric("60日跌幅", f"{ms.get('ret60', 0):+.2f}%")
        st.markdown(f"- 建议：{ms.get('advice')}　（{ms.get('note')}）")
        st.caption(
            f"指数数据日期 {ms.get('date')} · 收盘 {ms.get('close')} · 规则：30日涨幅≥{RC.MARKET_STATE['ret30_min']:.0f}%→上涨趋势；"
            f"30日振幅≤{RC.MARKET_STATE['amp30_max']:.0f}%→震荡趋势；60日跌幅≤{RC.MARKET_STATE['ret60_max']:.0f}%→下跌趋势"
        )
    else:
        st.info("暂无市场状态数据，点击「刷新数据」后生成。")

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
        "pe", "pe_pct", "dividend_yield", "erp", "erp_pct", "max_drawdown_250d", "rsi6",
        "corr_60d", "corr_250d", "premium_rate", "premium_grade", "anchor_name", "anchor_value", "anchor_judge",
        "anchor_state",
        "fund_scale", "avg_amount_20d", "tracking_error", "tracking_difference",
        "quality_grade", "fee_rate", "fee_tip",
        "status_tag", "tags_str", "data_date",
    ]

    def _rsi_style(v):
        z = M.rsi_zone(v)
        if z == "red":
            return "background-color: #f8d7da; color: #842029; font-weight: 700"
        if z == "yellow":
            return "background-color: #fff3cd; color: #664d03; font-weight: 700"
        return ""

    styled = view[show_cols].style.map(_rsi_style, subset=["rsi6"])
    st.dataframe(
        styled,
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
            "rsi6": st.column_config.NumberColumn(
                "RSI6", format="%.1f", help="RSI6：>80 标黄、>90 标红，仅作辅助止盈提示，不自动生成卖出指令"
            ),
            "corr_60d": st.column_config.NumberColumn("60日相关性", format="%.2f"),
            "corr_250d": st.column_config.NumberColumn("250日相关性", format="%.2f"),
            "premium_rate": st.column_config.NumberColumn("QDII溢价率%", format="%.2f"),
            "premium_grade": st.column_config.TextColumn(
                "溢价档位", width="small", help="跨境ETF三档：<8% 优选 / 8%~10% 观望 / >=10% 放弃"
            ),
            "anchor_name": st.column_config.TextColumn("替代锚名称", width="medium"),
            "anchor_value": st.column_config.TextColumn("替代锚数值", width="medium"),
            "anchor_judge": st.column_config.TextColumn("替代锚判断", width="large"),
            "anchor_state": st.column_config.TextColumn("替代锚状态", width="small"),
            "fund_scale": st.column_config.NumberColumn("规模(亿)", format="%.1f"),
            "avg_amount_20d": st.column_config.NumberColumn("20日均成交额(亿)", format="%.2f"),
            "tracking_error": st.column_config.NumberColumn("跟踪误差%", format="%.3f"),
            "tracking_difference": st.column_config.NumberColumn(
                "跟踪差异%", format="%.3f", help="年化日均收益差 = mean(ETF日收益率 − 指数日收益率) × 250，负值代表跑输指数"
            ),
            "quality_grade": st.column_config.TextColumn("质量评级", width="small"),
            "fee_rate": st.column_config.NumberColumn("综合费率%", format="%.2f"),
            "fee_tip": st.column_config.TextColumn("费率提示", width="medium"),
            "status_tag": st.column_config.TextColumn("状态", width="small"),
            "tags_str": st.column_config.TextColumn("附加标签", width="small"),
            "data_date": st.column_config.TextColumn("数据日期", width="small"),
        },
    )
    st.caption(
        f"RSI6：>{RC.RSI['warn']:.0f} 标黄、>{RC.RSI['alert']:.0f} 标红，仅作辅助止盈提示，不自动生成卖出指令。"
        "跨境ETF溢价三档：<8% 优选 / 8%~10% 观望 / >=10% 放弃。"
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
# 网格参考（参数化：基准价 ±20%、10 份，可配置）
# ---------------------------------------------------------------------------
with st.expander(f"网格参考（基准价 ±{RC.GRID['range_pct']:.0f}% · {RC.GRID['levels']} 份，可调整）", expanded=False):
    g1, g2, g3 = st.columns([1.0, 1.0, 3.0])
    grid_range = g1.number_input("基准价 ±%", min_value=5.0, max_value=50.0, value=float(RC.GRID["range_pct"]), step=1.0, key="grid_range")
    grid_levels = g2.number_input("份数（格数）", min_value=2, max_value=50, value=int(RC.GRID["levels"]), step=1, key="grid_levels")
    reset_base = g3.button("重置网格基准（按最新价重设）", key="grid_reset_base")
    bases = G.resolve_base_prices(diag, reset=reset_base)
    if reset_base:
        st.success("网格基准价已按最新价重置；之后刷新不再自动漂移。")
    g3.caption(
        f"基准价已固化（首次启用写入配置，之后不随行情漂移；需点左侧按钮显式重置）。"
        f"每份份数 = 持仓份数 ÷ {int(grid_levels)}（向下取整到 100 份，最低 100 份）。"
        "单只可在配置表填写「网格上沿%/网格下沿%」覆盖全局（如创业板/科创 8%、红利/500 5%，0=继承）。仅生成参考价位，不自动生成买卖指令。"
    )
    grid_df = G.build_grid(diag, range_pct=grid_range, levels=grid_levels, bases=bases)
    excluded = G.high_price_excluded(diag)
    if excluded:
        ex_txt = "、".join(f"{e['code']} {e['name']}（{e['price']:.2f} 元，一手 {e['lot_amount']:,.0f} 元）" for e in excluded)
        st.caption(
            f"已排除（单价 >{RC.GRID['max_price']:.0f} 元，一手金额 >1 万，默认不参与网格；该品种单价高，网格不适用/需手工调整）：{ex_txt}"
        )
    if grid_df.empty:
        st.info("暂无可生成网格的标的（缺最新价）。")
    else:
        st.dataframe(grid_df, hide_index=True, width="stretch")

# ---------------------------------------------------------------------------
# 批次跟踪（R-63：分批执行批次记录）
# ---------------------------------------------------------------------------
with st.expander("批次跟踪（分批执行记录）", expanded=False):
    batches = S.list_batches()
    if batches.empty:
        st.info("暂无批次记录：刷新数据后按行动清单自动生成，也可在下方手工新增（如换仓记录）。")
    else:
        show_b = batches[[
            "id", "code", "name", "action_type", "plan_batches", "batch_amount",
            "executed_batches", "executed_amount", "remaining_batches", "status",
            "last_exec_date", "last_exec_price", "note",
        ]].copy()
        show_b.columns = [
            "ID", "代码", "名称", "动作类型", "计划批数", "每批金额", "已执行批数", "已执行金额",
            "剩余批数", "状态", "最近执行日", "最近执行价", "备注",
        ]
        st.dataframe(show_b, hide_index=True, width="stretch")

    b1, b2, b3 = st.columns([1.4, 1.0, 1.0])
    with b1:
        open_df = batches[batches["status"].isin(list(S.BATCH_ACTIVE_STATUSES))] if not batches.empty else batches
        if not open_df.empty:
            opts = {
                int(r["id"]): f"#{int(r['id'])} {r['code']} {r['name']} · {r['action_type']}（{int(r['executed_batches'] or 0)}/{int(r['plan_batches'] or 0)}）"
                for r in open_df.to_dict("records")
            }
            bid = st.selectbox("选择批次", list(opts.keys()), format_func=lambda x: opts[x], key="batch_pick")
            sel = open_df[open_df["id"] == bid].iloc[0]
            default_price = price_map.get(str(sel["code"])) or sel.get("last_exec_price") or 0.0
            exec_price = st.number_input(
                "本次执行价（可选）", min_value=0.0, value=float(default_price or 0.0),
                step=0.001, format="%.3f", key="batch_exec_price",
            )
            if st.button("标记本批已执行", key="batch_mark"):
                S.mark_batch_executed(bid, price=exec_price if exec_price > 0 else None)
                st.success(f"批次 #{bid} 已标记执行 1 批")
                st.rerun()
            if st.button("取消批次", key="batch_cancel"):
                S.cancel_batch(bid)
                st.success(f"批次 #{bid} 已取消")
                st.rerun()
        else:
            st.caption("没有待执行/进行中的批次。")
    with b2:
        with st.form("batch_add_form"):
            st.markdown("**新增批次**")
            new_code = st.text_input("代码", value="", max_chars=6, key="batch_new_code")
            new_name = st.text_input("名称", value="", key="batch_new_name")
            new_type = st.selectbox(
                "动作类型", ["QDII分批", "P2补仓", "P3减仓", "P5止盈", "P0清仓", "P1合并", "手工换仓"],
                key="batch_new_type",
            )
            new_plan = st.number_input("计划批数", min_value=1, max_value=20, value=3, step=1, key="batch_new_plan")
            new_amt = st.number_input("每批金额(元)", min_value=0.0, value=0.0, step=100.0, key="batch_new_amt")
            new_note = st.text_input("备注", value="", key="batch_new_note")
            add_ok = st.form_submit_button("新增批次")
        if add_ok:
            digits = "".join(ch for ch in new_code if ch.isdigit())
            if len(digits) != 6:
                st.error("请输入 6 位代码")
            else:
                S.create_batch(digits, new_name or digits, new_type, int(new_plan),
                               float(new_amt) if new_amt > 0 else None, new_note)
                st.success("已新增批次")
                st.rerun()
    with b3:
        st.caption(
            "说明：刷新数据时按行动清单自动建批次（同标的同动作类型不重复建）；"
            "QDII 分批默认 3 批、每批 ≤ 计划金额 1/3；标记执行后自动重算剩余批数与状态（待执行→进行中→已完成）。"
        )

# ---------------------------------------------------------------------------
# 卫星轮动参考（独立 P7 分支，月度调仓；不覆盖核心仓 P0–P6）
# ---------------------------------------------------------------------------
with st.expander("卫星轮动（月度调仓参考 · P7）", expanded=False):
    st.caption(
        f"定位：小仓位、强规则、慢频率。卫星总仓 ≤{RC.SATELLITE_ROTATION['max_satellite_weight_pct']:.0f}%、"
        f"单行业 ≤{RC.SATELLITE_ROTATION['max_single_industry_pct']:.0f}%；"
        f"入场至少满足 {RC.SATELLITE_ROTATION['entry_min_conditions']} 条（估值分位<{RC.SATELLITE_ROTATION['pe_pct_entry']:.0f}% / "
        f"20日均成交额≥{RC.SATELLITE_ROTATION['liquidity_min_amount_yi']:.1f}亿 / 60日超额>0或20日涨幅前{int(RC.SATELLITE_ROTATION['top_n_trend'])}）；"
        f"出场：估值分位>{RC.SATELLITE_ROTATION['pe_pct_exit']:.0f}%、跌破20日均线或20日涨幅≤{RC.SATELLITE_ROTATION['ret20_exit_pct']:.0f}%、浮盈>{RC.SATELLITE_ROTATION['exit_profit_pct']:.0f}%止盈半仓。"
    )
    cur_pool = S.get_config("satellite_pool", None)
    if not isinstance(cur_pool, list):
        cur_pool = [p["code"] for p in RC.SATELLITE_POOL]
    with st.form("sat_pool_form"):
        pool_txt = st.text_input(
            "卫星池代码（逗号分隔，8~12 只行业 ETF；保存后点「刷新数据」重算）",
            value=",".join(str(c) for c in cur_pool),
            key="sat_pool_text",
        )
        sat_save = st.form_submit_button("保存卫星池")
    if sat_save:
        new_pool = parse_codes(pool_txt)
        S.set_config("satellite_pool", new_pool)
        st.success(f"卫星池已保存（{len(new_pool)} 只），请点击「刷新数据」重新生成卫星轮动参考。")
    sat_raw_app = S.get_config("satellite_rotation")
    sat_app = None
    if sat_raw_app:
        try:
            sat_app = json.loads(sat_raw_app) if isinstance(sat_raw_app, str) else sat_raw_app
        except Exception:
            sat_app = None
    if not sat_app or not sat_app.get("enabled"):
        st.info("未启用卫星轮动或卫星池无候选：请先配置卫星池 / 将持仓池类型标为 satellite，然后刷新数据。")
    else:
        sc1, sc2, sc3 = st.columns(3)
        sc1.metric("卫星总仓", f"{sat_app.get('total_weight_pct', 0.0):.1f}% / {sat_app.get('total_limit_pct', 0.0):.0f}%")
        sc2.metric("单行业上限", f"{sat_app.get('single_industry_limit_pct', 0.0):.0f}%")
        sc3.metric("本月 P7 信号", f"{len(sat_app.get('signals') or [])} 条")
        st.caption(f"{sat_app.get('monthly_note') or '本月卫星轮动参考（月度调仓，非日频信号）'}；P7 不混入核心仓 §4 行动清单。")
        if sat_app.get("industry_exposure"):
            st.markdown(
                "**单行业占比**：" + "、".join(
                    f"{x.get('industry')} {x.get('weight_pct', 0.0):.1f}%"
                    + ("（超限）" if x.get("over") else "")
                    for x in sat_app.get("industry_exposure") or []
                )
            )
        sigs7 = sat_app.get("signals") or []
        if not sigs7:
            st.caption("本月无候选 / 无调出。")
        for s in sigs7:
            st.markdown(f"**P7 · {s.get('code')} {s.get('name')} — {s.get('action')}**")
            st.write(s.get("reason") or "")
            if s.get("suggested_amount"):
                extra = f"建议金额约 {s.get('suggested_amount'):,.0f} 元"
                if s.get("suggested_shares"):
                    extra += f"（约 {int(s.get('suggested_shares'))} 份）"
                st.caption(extra)
        rows7 = sat_app.get("rows") or []
        if rows7:
            df7 = pd.DataFrame([{
                "代码": r.get("code"), "名称": r.get("name"), "行业": r.get("industry"),
                "持仓": "是" if r.get("held") else "否", "权重%": r.get("weight_pct"),
                "PE分位%": r.get("pe_pct"), "20日均成交额(亿)": r.get("avg_amount_20d"),
                "20日涨幅%": r.get("ret_20d"), "60日超额(pp)": r.get("excess_60d"),
                "20日排名": r.get("rank_ret20"), "入场条件数": r.get("entry_count"),
                "出场触发": "；".join(r.get("exit_reasons") or []) or "—",
            } for r in rows7])
            st.dataframe(df7, hide_index=True, width="stretch")
        if sat_app.get("missing_notes"):
            st.warning("卫星池数据缺失：" + "；".join(sat_app.get("missing_notes") or []))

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
