"""ETF 核心卫星配置与监控工具（自用版 v0.2）

运行：streamlit run app.py

页面章节与 Markdown 日报保持一致：
§1 报告摘要 → §2 市场状态 → §3 账户概况 → §4 行动清单 → §5 持仓诊断
→ §6 买卖点框架 → §7 网格参考 → §8 卫星轮动 → §9 数据口径与日报导出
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
PRIORITY_ORDER = ["P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7"]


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


def _num(v):
    try:
        if v is None or pd.isna(v):
            return None
        return float(v)
    except Exception:
        return None


def _d(v, nd=2, suffix=""):
    n = _num(v)
    return "—" if n is None else f"{n:.{nd}f}{suffix}"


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
# 顶部：标题 + 输入区 + 刷新
# ---------------------------------------------------------------------------
st.title("ETF 核心卫星配置与监控工具 · 自用版 v0.2")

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
# 可编辑配置表（折叠在「配置与持仓」里，保持首屏结论先行）
# ---------------------------------------------------------------------------
price_map: dict[str, float] = {}
diag_state: pd.DataFrame = st.session_state.diag
if diag_state is not None and not diag_state.empty:
    price_map = {r["code"]: r["price"] for r in diag_state.to_dict("records")}

with st.expander("配置与持仓（标的配置表 · 保存后刷新数据生效）", expanded=False):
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

if diag is None or diag.empty:
    st.info("还没有数据。请先填写配置表并保存，然后点击「刷新数据」。")
    st.stop()

# ---------------------------------------------------------------------------
# 日期基准（与日报顶部一致）
# ---------------------------------------------------------------------------
data_date = str(diag["data_date"].dropna().max()) if diag["data_date"].notna().any() else "未知"
snapshot_date = str(S.get_config("snapshot_date", "") or st.session_state.get("snapshot_date") or data_date)
market_data_date = str(S.get_config("market_data_date", "") or data_date)
generated_at = st.session_state.get("refreshed_at") or str(S.get_config("last_refresh_at", "") or "") or snapshot_date
total_mv = float(pd.to_numeric(diag["market_value"], errors="coerce").fillna(0).sum()) if "market_value" in diag.columns else 0.0
position = (total_mv / total_assets * 100.0) if total_assets and total_assets > 0 else None
ms = RP._load_market_state()

st.markdown(
    f"> **报告生成**　{generated_at} {RP._weekday(str(generated_at)[:10])}　｜　"
    f"**行情基准**　{RP._date_wd(market_data_date)}收盘　｜　"
    f"**持仓快照**　{RP._date_wd(snapshot_date)}"
)
if snapshot_date and market_data_date and snapshot_date != market_data_date:
    st.caption(
        f"⚠️ 日期口径：价格 / 净值 / 技术指标取 {market_data_date} 收盘；持仓与权重取 {snapshot_date} 快照；"
        f"市场状态、主力资金、盘中快照为 {snapshot_date} 最新可得。跨日数据在表内单独标注，不跨日混算。"
    )

ps = P.summarize(diag, float(total_assets), float(cash))
alerts = P.health_alerts(ps)
bs = S.batch_stats()
fw_rows = RP._framework_overview(diag, signals)

# ---------------------------------------------------------------------------
# §1 报告摘要
# ---------------------------------------------------------------------------
st.subheader("§1 报告摘要")
prio_counts: dict[str, int] = {}
for s in signals:
    p = str(s.get("priority") or "")
    if p and p != "P6":
        prio_counts[p] = prio_counts.get(p, 0) + 1
watch_n = sum(1 for s in signals if str(s.get("priority")) == "P6")
act_txt = " ｜ ".join(f"{p} ×{prio_counts[p]}" for p in sorted(prio_counts))
if watch_n:
    act_txt = (act_txt + f" ｜ 另 P6 观察 ×{watch_n}") if act_txt else f"P6 观察 ×{watch_n}"
fw_ok = [x for x in fw_rows if x["buy"] is True]

k1, k2, k3, k4, k5, k6 = st.columns(6)
k1.metric("市场状态", (ms or {}).get("label") or "缺失")
k2.metric("总资产", f"{total_assets:,.0f} 元")
k3.metric("总仓位", _d(position, 1, "%"))
k4.metric("现金比例", _d(ps.get("cash_pct"), 1, "%"))
k5.metric("待执行动作", f"{sum(prio_counts.values())} 条")
k6.metric("框架买点满足", f"{len(fw_ok)} / {len(fw_rows)}")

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
urgent = [s for s in signals if str(s.get("priority")) in ("P0", "P1")]
rebal = [s for s in signals if str(s.get("priority")) == "P3"]
top_parts: list[str] = []
if urgent:
    top_parts.append("；".join(f"{u.get('priority')} {u.get('code')} {u.get('action')}" for u in urgent[:2]))
if rebal:
    top_parts.append("P3 目标权重归零清仓：" + "、".join(str(u.get("code")) for u in rebal))
if ms and ms.get("ok"):
    ms_txt = f"{RP._state_icon(ms)} **{ms.get('label')}** ｜ 30日 {ms.get('ret30', 0):+.2f}% · 60日 {ms.get('ret60', 0):+.2f}% → {ms.get('advice')}"
else:
    ms_txt = "数据缺失（刷新数据后生成）"
if fw_rows:
    if fw_ok:
        ok_txt = "、".join(f"{x['code']} {x['label']}" for x in fw_ok)
        fw_txt = f"{len(fw_rows)} 只框架标的：{len(fw_ok)} 只条件满足（{ok_txt}）｜ 其余 {len(fw_rows) - len(fw_ok)} 只未满足"
    else:
        fw_txt = f"{len(fw_rows)} 只框架标的：买点均未满足"
else:
    fw_txt = "—"
summary_rows = [
    ("市场状态", ms_txt),
    ("账户仓位", f"总资产 {total_assets:,.2f} 元 ｜ 仓位 {_fmt_num(position, 1, '%')} ｜ 现金 {cash:,.2f} 元（{_fmt_num(ps.get('cash_pct'), 1, '%')}）｜ 浮动盈亏 {ps['pnl_amount']:,.2f} 元（{_fmt_num(ps.get('pnl_pct'), 2, '%')}）"),
    ("待执行动作", f"{act_txt or '无'}（明细见 §4）"),
    ("买点机会", f"{fw_txt}（明细见 §6.1）"),
    ("主要风险", "；".join(risk_parts) if risk_parts else "未触发组合风险提示"),
    ("数据完整性", f"关键估值缺失 {ps.get('missing_count', 0)} 只 ｜ 主锚降级 {ps.get('degraded_count', 0)} 只"
                   + (f"（另有 {len(ps.get('framework_covered_codes') or [])} 只主锚已由框架接管，见 §5.2）" if ps.get("framework_covered_codes") else "")
                   + f" ｜ 数据源告警 {len(warnings)} 条（见 §9）"),
]
if top_parts:
    summary_rows.insert(2, ("首要动作", " ｜ ".join(top_parts)))
st.dataframe(pd.DataFrame(summary_rows, columns=["维度", "结论"]), hide_index=True, width="stretch")

# ---------------------------------------------------------------------------
# §2 市场状态
# ---------------------------------------------------------------------------
st.subheader("§2 市场状态")
with st.container(border=True):
    if ms and ms.get("ok"):
        s1, s2, s3, s4, s5, s6 = st.columns(6)
        s1.metric("状态", f"{RP._state_icon(ms)} {ms.get('label') or '未知'}")
        s2.metric("30日涨幅", f"{float(ms.get('ret30') or 0):+.2f}%")
        s3.metric("30日振幅", f"{float(ms.get('amp30') or 0):.2f}%")
        s4.metric("60日涨幅", f"{float(ms.get('ret60') or 0):+.2f}%")
        s5.metric("下跌权重占比", f"{float(ms.get('down_weight_share') or 0) * 100:.0f}%")
        s6.metric("连续下跌天数", f"{ms.get('down_days', '—')}")
        st.markdown(
            f"**策略建议**：{ms.get('advice') or '—'}　（{ms.get('note') or '仅作配置提示，不构成买卖指令'}）"
            f"　·　三势战法（{ms.get('index_name') or '多指数加权'}），数据日期 {ms.get('date') or snapshot_date}"
        )
        comps = ms.get("components") or []
        if comps:
            comp_df = pd.DataFrame([{
                "成分指数": c.get("name") or "—",
                "权重": f"{float(c.get('weight') or 0) * 100:.0f}%",
                "收盘（日期）": f"{float(c.get('close') or 0):,.2f}（{c.get('date') or '—'}）",
                "30日": f"{float(c.get('ret30') or 0):+.2f}%",
                "60日": f"{float(c.get('ret60') or 0):+.2f}%",
                "状态": "🔴 下跌" if c.get("down") else "正常",
            } for c in comps])
            st.dataframe(comp_df, hide_index=True, width="stretch")
            dates_map: dict[str, list[str]] = {}
            for c in comps:
                dates_map.setdefault(str(c.get("date") or "—"), []).append(str(c.get("name") or "—"))
            if len(dates_map) > 1:
                dt_txt = "；".join(f"{'/'.join(v)} {k}" for k, v in sorted(dates_map.items()))
                st.caption(f"注：成分指数更新日期不一致（{dt_txt}），各自取最新可得收盘计算，未做对齐插值。")
        if ms.get("missing"):
            st.caption("数据缺失成分：" + "、".join(str(x) for x in ms.get("missing") or []))
    else:
        st.info("暂无市场状态数据，点击「刷新数据」后生成。")

# ---------------------------------------------------------------------------
# §3 账户概况与组合体检
# ---------------------------------------------------------------------------
st.subheader("§3 账户概况与组合体检")
with st.container(border=True):
    a1, a2, a3, a4, a5, a6 = st.columns(6)
    a1.metric("持仓市值", f"{total_mv:,.0f} 元")
    a2.metric("可用现金", f"{cash:,.0f} 元")
    a3.metric("浮动盈亏", f"{ps['pnl_amount']:,.0f} 元" if ps["pnl_amount"] else "—",
              _fmt_num(ps.get("pnl_pct"), 2, "%") if ps.get("pnl_pct") is not None else None)
    a4.metric("前三大集中度", _fmt_num(ps.get("top3_pct"), 1, "%"))
    a5.metric("重复配置", f"{ps.get('dup_pairs', 0)} 对")
    a6.metric("进行中批次", f"{bs['active_count']} 条")
    cash_tgt_txt = f"；现金目标 {ps['target_cash_pct']:.1f}%" if ps.get("target_cash_pct") else ""
    win_txt = "是" if ps.get("rebalance_window") else "否"
    st.caption(
        f"口径：持仓 {ps['held_count']} 只，总市值/浮动盈亏/持仓只数以最新持仓快照为准{cash_tgt_txt}。"
        f"再平衡规则：偏离目标权重 >{ps['deviation_pp']:.0f}pp 触发补仓/减仓（P2/P3）；"
        f"季度检查窗口 {'/'.join(str(m) for m in ps['rebalance_months'])} 月；本期在窗口：{win_txt}。"
        f"批次：待执行 {bs['pending_count']} / 进行中 {bs['running_count']}，已完成 {bs['done_count']}，累计已执行 {bs['executed_amount']:,.2f} 元。"
    )
    if alerts:
        st.markdown("**组合体检提示**")
        for a in alerts:
            st.markdown(f"- ⚠️ {a}")
    else:
        st.caption("组合层面无明显告警。")

# ---------------------------------------------------------------------------
# §4 行动清单（按优先级，结论先行）
# ---------------------------------------------------------------------------
st.subheader("§4 行动清单（按优先级）")
_p3_notes = RP._p3_override_notes(diag, signals)
if _p3_notes:
    st.warning("\n".join(_p3_notes))
if not signals:
    st.info("暂无行动建议。")
else:
    for s in sorted(signals, key=lambda x: PRIORITY_ORDER.index(str(x.get("priority"))) if str(x.get("priority")) in PRIORITY_ORDER else 99):
        amt = s.get("suggested_amount")
        sh = s.get("suggested_shares")
        exec_txt = "—"
        if amt:
            exec_txt = f"{amt:,.0f} 元"
            if sh:
                exec_txt += f"（约 {int(sh)} 份）"
        with st.container(border=True):
            st.markdown(f"**[{s.get('priority')}] {s.get('code')} {s.get('name')} · {s.get('action')}**")
            st.markdown(f"理由：{s.get('reason') or '—'}")
            st.caption(f"执行：{exec_txt} ｜ 批次：{S.batch_status_text(s)}")

# ---------------------------------------------------------------------------
# §5 持仓诊断（拆表：总览 / 主锚 / 规模费率 / 盘中快照 / 分标的说明）
# ---------------------------------------------------------------------------
st.subheader("§5 持仓诊断")
recs = diag.to_dict("records")
recs_sorted = sorted(recs, key=lambda r: -(_num(r.get("current_weight")) or 0.0))

tab51, tab52, tab53, tab54, tab55 = st.tabs(["5.1 持仓总览", "5.2 主锚 / 替代锚", "5.3 规模·流动性·费率", "5.4 盘中快照", "分标的说明"])

with tab51:
    rows51 = []
    for r in recs_sorted:
        cur, tgt, dev = (_num(r.get(k)) for k in ("current_weight", "target_weight", "deviation"))
        pnl, pe, pep = _num(r.get("pnl_pct")), _num(r.get("pe")), _num(r.get("pe_pct"))
        rsi6, rsi14, prem = _num(r.get("rsi6")), _num(r.get("rsi14")), _num(r.get("premium_rate"))
        div = _num(r.get("dividend_yield"))
        w_txt = f"{cur:.1f}% / {tgt:.1f}%" if cur is not None and tgt is not None else "—"
        pe_txt = f"{pe:.2f} / {pep:.1f}%" if pe is not None and pep is not None else "—"
        if prem is None:
            prem_txt = "—"
        else:
            prem_txt = f"{prem:.3f}%" if abs(prem) < 0.05 else f"{prem:.2f}%"
            grade = r.get("premium_grade")
            rank = _num(r.get("premium_rank_1y"))
            if grade:
                prem_txt += f"（{grade}" + (f"·{rank:.1f}%分位）" if rank is not None else "）")
        rows51.append({
            "代码": r.get("code"), "名称": r.get("name"),
            "权重 / 目标": w_txt,
            "偏离": f"{dev:+.1f}pp" if dev is not None else "—",
            "盈亏": f"{pnl:+.2f}%" if pnl is not None else "—",
            "PE / 分位": pe_txt,
            "股息率": f"{div:.2f}%" if div is not None else "—",
            "溢价率": prem_txt,
            "RSI6 / 14": f"{rsi6:.1f} / {rsi14:.1f}" if rsi6 is not None and rsi14 is not None else "—",
            "状态": r.get("status_tag") or "—",
            "标签": "、".join(r.get("tags") or []) or "—",
        })
    st.dataframe(pd.DataFrame(rows51), hide_index=True, width="stretch")
    st.caption(
        "权重按总资产计算，偏离 = 当前权重 − 目标权重；溢价率对类现金 ETF 保留 3 位小数；"
        "RSI6 仅作辅助止盈提示（>80 警示、>90 高风险），不自动生成卖出指令；跨境 ETF 溢价三档：<8% 优选 / 8%~10% 观望 / ≥10% 放弃。"
    )

with tab52:
    anchor_recs = [r for r in recs_sorted if r.get("anchor_name")]
    if not anchor_recs:
        st.info("暂无替代锚数据。")
    else:
        rows52 = []
        for r in anchor_recs:
            code = str(r.get("code"))
            judge = r.get("anchor_judge") or "—"
            if code in RC.FRAMEWORK_TAKEOVER_ANCHORS:
                state_txt = f"✅ 已接管（{RC.FRAMEWORK_SECTION_BY_CODE.get(code, '§6')}）"
                from etf_monitor import anchors as _A
                judge = (_A.ANCHOR_RULES.get(code) or {}).get("fallback_note", judge)
            else:
                state_txt = ("⚠️ " + str(r.get("anchor_state"))) if r.get("anchor_state") == "降级" else (r.get("anchor_state") or "—")
            rows52.append({
                "代码": r.get("code"), "名称": r.get("name"),
                "主锚 / 替代锚": r.get("anchor_name") or "—",
                "当前读数": r.get("anchor_value") or "—",
                "判断": judge,
                "状态": state_txt,
            })
        st.dataframe(pd.DataFrame(rows52), hide_index=True, width="stretch")
        covered52 = [r for r in anchor_recs if str(r.get("code")) in RC.FRAMEWORK_TAKEOVER_ANCHORS]
        if covered52:
            st.caption(
                "说明：" + "、".join(f"{r.get('code')} {r.get('name')}" for r in covered52)
                + " 估值主锚虽不可得，但已由对应 §6 买卖点框架接管，不再计入「主锚降级 / 需人工确认」清单。"
            )

with tab53:
    rows53 = [{
        "代码": r.get("code"), "名称": r.get("name"),
        "规模(亿)": _d(r.get("fund_scale"), 1),
        "20日均额(亿)": _d(r.get("avg_amount_20d"), 2),
        "跟踪误差%": _d(r.get("tracking_error"), 3),
        "跟踪差异%": _d(r.get("tracking_difference"), 3),
        "质量评级": r.get("quality_grade") or "—",
        "年费率": _d(r.get("fee_rate"), 2, "%"),
        "费率提示": ("⚠️ " + str(r.get("fee_tip"))) if r.get("fee_tip") else "—",
    } for r in recs_sorted]
    st.dataframe(pd.DataFrame(rows53), hide_index=True, width="stretch")
    st.caption("规模按最新份额 × 单位净值；跟踪误差 / 差异为价格指数口径（不含股息再投资）；年费率 = 管理费 + 托管费。")

with tab54:
    snap_recs = [r for r in recs_sorted if _num(r.get("ths_snapshot_price")) is not None]
    if not snap_recs:
        st.info("暂无同花顺盘中快照（刷新数据后生成）。")
    else:
        times = sorted({str(r.get("ths_snapshot_time")) for r in snap_recs if r.get("ths_snapshot_time")})
        if times:
            st.caption(f"快照时间：{'、'.join(times)}；快照价仅作盘中参考，不参与买卖点决策（决策价取行情日收盘）。")
        rows54 = []
        for r in snap_recs:
            price, snap, nav = (_num(r.get(k)) for k in ("price", "ths_snapshot_price", "nav"))
            chg = (snap / price - 1) * 100 if price and snap else None
            rel = (snap / nav - 1) * 100 if nav and snap else None
            navd = str(r.get("nav_date") or "")[5:10] or "—"
            chg_txt = ("0.00%" if abs(chg) < 0.005 else f"{chg:+.2f}%") if chg is not None else "—"
            rel_txt = ((("0.00%" if abs(rel) < 0.005 else f"{rel:+.2f}%") + f"（{navd}）") if rel is not None else "—")
            rows54.append({
                "代码": r.get("code"), "名称": r.get("name"),
                "行情日收盘": _d(price, 3), "同花顺快照价": _d(snap, 3),
                "较收盘": chg_txt, "相对最新净值（净值日）": rel_txt,
            })
        st.dataframe(pd.DataFrame(rows54), hide_index=True, width="stretch")

with tab55:
    st.caption("点开下方标的查看指标数值与判定依据：")
    for r in recs_sorted:
        title = f"{r.get('code')} {r.get('name')} · {r.get('status_tag')}" + (
            f" · {'、'.join(r.get('tags'))}" if r.get("tags") else ""
        )
        with st.expander(title):
            st.markdown(_explain(r))

# ---------------------------------------------------------------------------
# §6 买卖点框架
# ---------------------------------------------------------------------------
st.subheader("§6 买卖点框架")
st.markdown("**6.1 买卖点状态总览**")
if not fw_rows:
    st.info("暂无框架标的。")
else:
    rows61 = [{
        "代码": x["code"], "名称": x["name"], "框架": x["label"],
        "买点判定": "✅ 全满足" if x["buy"] is True else ("❌ 未满足" if x["buy"] is False else "—"),
        "卖点判定": f"⚠️ {x['exit']}" if x["exit"] else "—",
        "行动清单结论": x["action"],
    } for x in fw_rows]
    st.dataframe(pd.DataFrame(rows61), hide_index=True, width="stretch")
    st.caption(
        "买点 = 框架条件同时满足（部分框架另加估值否决；类现金 ETF 指折溢价与 carry 条件满足、可作现金配置）；"
        "卖点 = 任一触发；最终动作以 §4 行动清单为准。"
    )
    if _p3_notes:
        st.warning("\n".join(_p3_notes))

cross_rows = [r for r in recs if r.get("fx_code")]
if cross_rows:
    with st.expander("6.2 跨境 ETF 汇率与实时 IOPV 估算", expanded=False):
        def _basis_txt(r: dict) -> str:
            if r.get("premium_basis") == "iopv_est":
                return "IOPV实时估算"
            if r.get("iopv_date") and r.get("iopv_date") > r.get("data_date"):
                return "参考IOPV（晚于行情日）"
            if r.get("iopv_date") and r.get("iopv_date") < r.get("data_date"):
                return "IOPV滞后（指数未更新）"
            return "滞后净值"

        rows62 = [{
            "代码": r.get("code"), "名称": r.get("name"),
            "汇率（日期）": f"{r.get('fx_code') or '—'}（{r.get('fx_date') or '—'}）",
            "汇率(CNY/单位)": _d(r.get("fx_rate"), 5),
            "指数 / 汇率日变动": f"{_d(r.get('index_ret_pct'), 2, '%')} / {_d(r.get('fx_ret_pct'), 2, '%')}",
            "基准净值（日期）": f"{_d(r.get('nav'), 4)}（{r.get('nav_date') or '—'}）",
            "估算IOPV（日期）": f"{_d(r.get('iopv_est'), 4)}（{r.get('iopv_date') or '—'}）",
            "行情日市价": _d(r.get("price"), 4),
            "滞后溢价": _d(r.get("premium_lag"), 2, "%"),
            "估算溢价": _d(r.get("premium_iopv"), 2, "%"),
            "决策溢价": _d(r.get("premium_rate"), 2, "%"),
            "溢价口径": _basis_txt(r),
            "申赎状态": f"申{r.get('subscribe_status') or '—'}/赎{r.get('redeem_status') or '—'}",
        } for r in cross_rows]
        st.dataframe(pd.DataFrame(rows62), hide_index=True, width="stretch")
        st.caption(
            "估算口径：IOPV = 最新可得净值 × Π(1 + 同日跟踪指数涨跌) × Π(汇率当日/前日)；"
            "仅当 IOPV 日与行情日一致时估算溢价才进入决策；IOPV 为指数+汇率推算值，非交易所实时 IOPV。"
        )

fw_codes = {code for code, _, _ in RP._FW_OVERVIEW}
fw_notes = [r for r in recs_sorted if str(r.get("code")) in fw_codes and r.get("notes")]
with st.expander("6.3 各框架判定依据（买卖点备注）", expanded=False):
    if not fw_notes:
        st.caption("暂无买卖点备注。")
    for r in fw_notes:
        st.markdown(f"**{r.get('code')} {r.get('name')}**")
        st.write(str(r.get("notes") or "—"))

# ---------------------------------------------------------------------------
# §7 网格参考（参数化：基准价 ±20%、10 份，可配置）
# ---------------------------------------------------------------------------
with st.expander(f"§7 网格参考（基准价 ±{RC.GRID['range_pct']:.0f}% · {RC.GRID['levels']} 份，可调整）", expanded=False):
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
# §8 卫星轮动参考（独立 P7 分支，月度调仓；不覆盖核心仓 P0–P6）
# ---------------------------------------------------------------------------
with st.expander("§8 卫星轮动（月度调仓参考 · P7）", expanded=False):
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
# 批次跟踪（交互式执行记录：§3 的批次摘要在这里操作）
# ---------------------------------------------------------------------------
with st.expander("批次跟踪（分批执行记录 · 交互）", expanded=False):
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
# §9 数据口径、缺失与告警 + 日报导出 + 快照对比
# ---------------------------------------------------------------------------
st.subheader("§9 数据口径、缺失与告警")
with st.container(border=True):
    st.caption(
        "价格/净值/技术指标取行情基准日收盘；持仓与权重取持仓快照日；市场状态、主力资金流、盘中快照取最新可得。"
        "估值分位缺失时不做推断（按缺失处理）；跨境 ETF 溢价仅作参考或按各自框架门禁判定；"
        "本工具仅作个人决策脚手架，所有结论来自本地规则引擎，不构成投资建议。"
    )
    if warnings:
        with st.expander(f"数据源告警（{len(warnings)} 条）", expanded=False):
            for w in warnings:
                st.markdown(f"- {w}")
    else:
        st.caption("本次刷新无数据源告警。")

# 日报导出（文件名按报告生成日 / 持仓快照日，避免与行情日混淆）
report_date = snapshot_date or data_date
e1, e2, e3 = st.columns([1.2, 1.0, 3.0])
with e1:
    if st.button("生成 Markdown 日报"):
        md = RP.build_markdown(diag, signals, float(total_assets), float(cash), warnings)
        path = RP.save_markdown(md, report_date)
        st.session_state["md_text"] = md
        st.session_state["md_path"] = path
        st.session_state["md_date"] = report_date
        st.success(f"已保存：{path}")
if "md_text" in st.session_state:
    with e2:
        st.download_button(
            "下载日报",
            data=st.session_state["md_text"],
            file_name=f"etf_report_{st.session_state.get('md_date') or report_date}.md",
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
