"""刷新流水线：拉数据 -> 算指标 -> 打标签 -> 生成行动清单 -> 落库。"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd

from . import anchors as A
from . import config as C
from . import market_state as MS
from . import metrics as M
from . import quality as Q
from . import rules as R
from . import rules_config as RC
from . import satellite as SAT
from . import storage as S
from .datasource import DataSource


@dataclass
class RefreshResult:
    diag: pd.DataFrame
    signals: list[dict]
    warnings: list[str] = field(default_factory=list)
    snapshot_date: str = ""
    total_assets: float = 0.0
    cash: float = 0.0
    data_date: str = ""
    rebalance_window: bool = False
    market_state: dict | None = None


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


def parse_codes(text: str) -> list[str]:
    parts = [p.strip() for p in str(text).replace("，", ",").replace("\n", ",").split(",")]
    out: list[str] = []
    for p in parts:
        if not p:
            continue
        digits = "".join(ch for ch in p if ch.isdigit())
        if len(digits) == 6 and digits not in out:
            out.append(digits)
    return out


def _parse_fee_pct(txt) -> float | None:
    """解析「0.50%」类费率文本为数值（%）。"""
    if txt is None:
        return None
    m = re.search(r"([\d.]+)\s*%", str(txt))
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def _auto_flags(name: str, fund_type: str) -> dict:
    name = name or ""
    fund_type = fund_type or ""
    return {
        "is_qdii": int("海外" in fund_type),
        "is_bond": int("固收" in fund_type or any(k in name for k in ("国债", "短融", "债"))),
        "is_commodity": int("其他" in fund_type or any(k in name for k in ("金ETF", "黄金"))),
        "is_dividend": int(any(k in name for k in ("红利", "央企", "股息"))),
    }


def _fetch_index_bundle(ds: DataSource, idx: str) -> dict:
    hist = val = None
    legu_pe = legu_pb = None
    proxy = None
    if idx in C.LEGU_PROXY:
        # 无中证直接数据源的指数（如创业板指）：只用代理指数的月度 PE/PB，避免无效请求
        proxy = C.LEGU_PROXY[idx]
        legu_pe = ds.fetch_legu(proxy, "pe")
        legu_pb = ds.fetch_legu(proxy, "pb")
    else:
        hist = ds.fetch_index_hist(idx)
        val = ds.fetch_index_value(idx)
        if idx in C.LEGU_SYMBOL:
            sym = C.LEGU_SYMBOL[idx]
            legu_pe = ds.fetch_legu(sym, "pe")
            legu_pb = ds.fetch_legu(sym, "pb")
    return {"hist": hist, "value": val, "legu_pe": legu_pe, "legu_pb": legu_pb, "proxy": proxy}


def _build_satellite_candidates(ds: DataSource, pool_codes: list[str], list_map: dict,
                                bench_close, exclude: set[str]) -> pd.DataFrame:
    """为卫星池中未持仓的行业 ETF 构建轻量诊断行（行情/成交额/趋势/估值分位；缺失降级）。"""
    rows: list[dict] = []
    for c in pool_codes:
        if c in exclude:
            continue
        try:
            info = list_map.get(c, {})
            meta_sat = RC.SATELLITE_POOL_META.get(c, {})
            hist = ds.fetch_etf_hist(c)
            close_series = None
            price = None
            data_date = ""
            if hist is not None and not hist.empty and "close" in hist.columns:
                close_series = hist.set_index("date")["close"].astype(float)
                price = float(close_series.iloc[-1])
                data_date = close_series.index.max().strftime("%Y-%m-%d")
            if price is None:
                price = _num(info.get("price"))
            avg_amount_20d = None
            if hist is not None and not hist.empty and {"volume", "close"}.issubset(hist.columns):
                amt = (pd.to_numeric(hist["volume"], errors="coerce") * pd.to_numeric(hist["close"], errors="coerce")).dropna()
                if len(amt) >= 5:
                    avg_amount_20d = round(float(amt.tail(20).mean()) / 1e8, 3)
            pe = pe_pct = pb = pb_pct = None
            idx = C.INDEX_MAP.get(c, "")
            if idx:
                try:
                    d = _fetch_index_bundle(ds, idx)
                    hist_i, val = d.get("hist"), d.get("value")
                    pe_series = None
                    if hist_i is not None and not hist_i.empty and "pe_ttm" in hist_i.columns and hist_i["pe_ttm"].notna().any():
                        pe_series = hist_i.set_index("date")["pe_ttm"].astype(float).dropna()
                        pe = round(float(pe_series.iloc[-1]), 2)
                    legu_pe = d.get("legu_pe")
                    if pe_series is None and legu_pe is not None and not legu_pe.empty:
                        pe_series = legu_pe.set_index("date")["value"].astype(float).dropna()
                        pe = round(float(pe_series.iloc[-1]), 2)
                    if pe_series is not None and not pe_series.empty:
                        pe_pct, _ = M.percentile_of_latest(pe_series)
                    legu_pb = d.get("legu_pb")
                    if legu_pb is not None and not legu_pb.empty:
                        pb_series = legu_pb.set_index("date")["value"].astype(float).dropna()
                        pb = round(float(pb_series.iloc[-1]), 2)
                        pb_pct, _ = M.percentile_of_latest(pb_series)
                    if val and pe is None:
                        pe = _num(val.get("pe1"))
                except Exception:
                    pass
            rows.append({
                "code": c,
                "name": str(info.get("name") or meta_sat.get("name") or c),
                "price": round(price, 4) if price is not None else None,
                "shares": 0.0, "market_value": 0.0, "current_weight": 0.0,
                "pnl_pct": None, "pe": pe, "pe_pct": pe_pct, "pb": pb, "pb_pct": pb_pct,
                "avg_amount_20d": avg_amount_20d,
                "ret_20d": M.period_return(close_series, RC.SATELLITE_ROTATION["trend_lookback_days"]) if close_series is not None else None,
                "ret_60d": M.period_return(close_series, RC.SATELLITE_ROTATION["excess_lookback_days"]) if close_series is not None else None,
                "excess_60d": M.relative_excess(close_series, bench_close, RC.SATELLITE_ROTATION["excess_lookback_days"]) if close_series is not None and bench_close is not None else None,
                "above_ma20": (lambda v: int(v) if v is not None else None)(M.ma_position(close_series, RC.SATELLITE_ROTATION["ma_window"]) if close_series is not None else None),
                "pool_type": "satellite",
                "data_date": data_date,
                "notes": "卫星池候选（未持仓）",
            })
        except Exception:
            continue
    return pd.DataFrame(rows)


def run_refresh(codes: list[str], instruments: pd.DataFrame, holdings: pd.DataFrame,
                total_assets: float, cash: float) -> RefreshResult:
    ds = DataSource()
    codes = [c for c in codes if c]
    S.init_db()
    sat_pool_cfg = S.get_config("satellite_pool", None)
    if not isinstance(sat_pool_cfg, list):
        sat_pool_cfg = [p["code"] for p in RC.SATELLITE_POOL]
    sat_pool_codes = [str(c).zfill(6) for c in sat_pool_cfg if str(c).strip()]

    etf_list = ds.fetch_etf_list()
    list_map: dict = {}
    if etf_list is not None and not etf_list.empty:
        list_map = etf_list.drop_duplicates("code").set_index("code").to_dict("index")

    inst = instruments.set_index("code").to_dict("index") if instruments is not None and not instruments.empty else {}
    hold = holdings.set_index("code").to_dict("index") if holdings is not None and not holdings.empty else {}

    # 1) ETF 行情（顺序拉取：新浪接口内部使用 py_mini_racer 解密，并发会导致 V8 初始化崩溃）
    hists = {c: ds.fetch_etf_hist(c) for c in codes}
    # 1.5) 基金份额规模（质量门槛用，同花顺季度披露，单只请求有缓存兜底）
    fund_infos = {c: ds.fetch_fund_info_ths(c) for c in codes}
    # 1.6) 净值历史（跟踪误差用；日增长率含分红调整；12 小时缓存）
    nav_hists = {c: ds.fetch_etf_nav_hist(c) for c in codes}

    # 2) 基准指数（沪深300）与国债收益率
    bench = ds.fetch_index_hist("000300")
    bench_close = bench.set_index("date")["close"].astype(float) if bench is not None and not bench.empty else None
    bond_hist = ds.fetch_bond_history()

    # 2.5) 替代锚外部数据：30Y 国债收益率分位、COMEX 金价
    cn30y_ctx = None
    if bond_hist is not None and not bond_hist.empty and "cn30y" in bond_hist.columns:
        s30 = bond_hist.dropna(subset=["cn30y"]).set_index("date")["cn30y"].astype(float)
        if not s30.empty:
            cn30y_ctx = {
                "value": float(s30.iloc[-1]),
                "pct_1y": M.window_percentile(s30, 1),
                "pct_3y": M.window_percentile(s30, 3),
            }
    gold = ds.fetch_gold()

    # 2.6) 市场状态（三势战法）：上证指数近 60 日线 -> 30日涨幅/30日振幅/60日跌幅
    market_state = MS.evaluate(ds.fetch_sse_index_hist())

    # 3) 估值数据（按去重后的指数并发）
    index_codes = sorted({
        (inst.get(c, {}).get("index_code") or C.INDEX_MAP.get(c, "")) for c in codes
    } - {""})
    idx_data: dict[str, dict] = {}
    for idx in index_codes:
        idx_data[idx] = _fetch_index_bundle(ds, idx)

    # 3.5) 持仓间两两相关性（用于“重复配置”提示）
    closes = {
        c: hists[c].set_index("date")["close"].astype(float)
        for c in codes if hists.get(c) is not None and not hists[c].empty
    }
    dup: dict[str, tuple[str, float]] = {}
    keys = list(closes)
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            c60 = M.correlation(closes[a], closes[b], 60)
            c250 = M.correlation(closes[a], closes[b], 250)
            corr = max([x for x in (c60, c250) if x is not None], default=None)
            if corr is not None and corr > C.CORR_WARN:
                for x, y in ((a, b), (b, a)):
                    if x not in dup or corr > dup[x][1]:
                        dup[x] = (y, corr)

    # 4) 逐只计算
    rows: list[dict] = []
    new_instruments: list[dict] = []
    for c in codes:
        info = list_map.get(c, {})
        meta = inst.get(c, {})
        official = str(info.get("name") or "").strip()
        configured = str(meta.get("name") or "").strip()
        name = official or configured or c
        notes: list[str] = []

        hist = hists.get(c)
        close_series = None
        price = None
        data_date = ""
        if hist is not None and not hist.empty:
            close_series = hist.set_index("date")["close"].astype(float)
            price = float(close_series.iloc[-1])
            data_date = close_series.index.max().strftime("%Y-%m-%d")
        if price is None:
            price = _num(info.get("price"))
            if price is not None:
                data_date = datetime.now().strftime("%Y-%m-%d")
        if not info:
            notes.append("ETF列表未找到该代码")
        elif not official:
            notes.append("ETF列表无名称")

        nav = _num(info.get("nav"))
        nav_date = str(info.get("nav_date")) if info.get("nav_date") else ""
        # 净值兜底：ETF 列表最新净值缺失（QDII 常滞后/未披露）时，用基金净值历史的最新一条
        if nav is None:
            nh = nav_hists.get(c)
            if nh is not None and not nh.empty and "nav" in nh.columns:
                nh2 = nh.dropna(subset=["nav"])
                if not nh2.empty:
                    nav = _num(nh2["nav"].iloc[-1])
                    nav_date = pd.to_datetime(nh2["date"].iloc[-1]).strftime("%Y-%m-%d")
                    notes.append(f"净值取自基金净值历史（{nav_date}）")

        auto = _auto_flags(official, str(info.get("fund_type") or ""))
        flags = {k: int(meta.get(k) or auto[k]) for k in auto}
        if c in C.PROXY_NOTES:
            notes.append(C.PROXY_NOTES[c])
        div_override = _num(meta.get("dividend_yield_override"))
        grid_up_override = _num(meta.get("grid_up_pct"))
        grid_down_override = _num(meta.get("grid_down_pct"))
        if grid_up_override is not None and grid_up_override <= 0:
            grid_up_override = None
        if grid_down_override is not None and grid_down_override <= 0:
            grid_down_override = None

        # ---- 估值 ----
        idx = str(meta.get("index_code") or C.INDEX_MAP.get(c, "") or "")
        pe = pe_pct = pe_window = pb = pb_pct = pb_window = None
        div_yield = erp = erp_pct = None
        val_date = ""
        if idx:
            d = idx_data.get(idx) or {}
            hist_i, val = d.get("hist"), d.get("value")
            pe_series = None
            if hist_i is not None and not hist_i.empty and "pe_ttm" in hist_i.columns and hist_i["pe_ttm"].notna().any():
                pe_series = hist_i.set_index("date")["pe_ttm"].astype(float).dropna()
                pe = round(float(pe_series.iloc[-1]), 2)
            legu_pe = d.get("legu_pe")
            if pe_series is None and legu_pe is not None and not legu_pe.empty:
                pe_series = legu_pe.set_index("date")["value"].astype(float).dropna()
                pe = round(float(pe_series.iloc[-1]), 2)
                notes.append("PE 为月度估值序列")
            if d.get("proxy"):
                notes.append(f"代理指数：{d['proxy']}（无直接数据源）")
            if pe_series is not None and not pe_series.empty:
                pe_pct, pe_window = M.percentile_of_latest(pe_series)
            if val:
                div_yield = _num(val.get("div1"))
                val_date = str(val.get("date") or "")
                if pe is None:
                    pe = _num(val.get("pe1"))
            legu_pb = d.get("legu_pb")
            if legu_pb is not None and not legu_pb.empty:
                pb_series = legu_pb.set_index("date")["value"].astype(float).dropna()
                pb = round(float(pb_series.iloc[-1]), 2)
                pb_pct, pb_window = M.percentile_of_latest(pb_series)
            if pe_series is not None and not pe_series.empty and bond_hist is not None and not bond_hist.empty:
                erp, erp_pct, _ = M.calc_erp(pe_series, bond_hist)
            if pe_series is None:
                notes.append("该指数无 PE/PB 数据源")
        else:
            notes.append("未配置跟踪指数代码")

        # 手工股息率覆盖（用于本地无数据源的红利类，如港股红利）
        if div_override is not None and div_override > 0:
            div_yield = round(float(div_override), 2)
            notes.append(f"股息率为手工覆盖值 {div_yield:.2f}%（{datetime.now().strftime('%Y-%m-%d')} 录入）")
        elif flags["is_dividend"] and div_yield is None:
            notes.append("红利类但本地无股息率数据源（港股/非中证指数），可在配置表填写「股息率覆盖%」")

        # ---- 溢价率（仅跨境 QDII）----
        premium = M.calc_premium(price, nav) if flags["is_qdii"] else None
        if flags["is_qdii"] and premium is None:
            notes.append("QDII 溢价率数据缺失（缺净值或市价）")
        elif flags["is_qdii"] and nav_date and data_date and nav_date < data_date:
            # 净值滞后口径谨慎备注（不改变溢价档位与 P4 结论）
            try:
                d0, d1 = pd.to_datetime(nav_date), pd.to_datetime(data_date)
                lag_days = max(len(pd.bdate_range(d0, d1)) - 1, 1)
            except Exception:
                lag_days = 1
            lag_txt = "一个交易日" if lag_days <= 1 else f"{lag_days}个交易日"
            notes.append(
                f"QDII净值滞后{lag_txt}（{nav_date}），溢价率{premium:.2f}%基于滞后净值，"
                "实际溢价可能偏高/偏低，仅作方向性参考；需结合场内实时买一/卖一判断"
            )

        # ---- 替代估值锚（无 PE 分位品种：QDII/港股红利/港股/日经/长债/短融/黄金）----
        anchor = A.evaluate(c, {
            "premium_rate": premium, "div_yield": div_yield,
            "cn30y": cn30y_ctx, "gold": gold,
        })

        # ---- ETF 质量门槛（规模 / 20日日均成交额 / 年化跟踪误差）----
        finfo = fund_infos.get(c) or {}
        fund_scale = None
        if finfo.get("share_yi") and nav:
            fund_scale = round(float(finfo["share_yi"]) * nav, 2)
        avg_amount_20d = None
        if hist is not None and not hist.empty and {"volume", "close"}.issubset(hist.columns):
            amt = pd.to_numeric(hist["volume"], errors="coerce") * pd.to_numeric(hist["close"], errors="coerce")
            amt = amt.dropna()
            if len(amt) >= 5:
                avg_amount_20d = round(float(amt.tail(20).mean()) / 1e8, 3)
        tracking_error = None
        tracking_difference = None
        if idx and idx in idx_data:
            ih = (idx_data.get(idx) or {}).get("hist")
            nav_hist = nav_hists.get(c)
            # 代理指数（如 561380/399006）不是 ETF 直接跟踪的指数，跟踪误差/差异无意义 -> 记为缺失
            is_proxy = bool((idx_data.get(idx) or {}).get("proxy")) or (c in C.PROXY_NOTES)
            if (not is_proxy and ih is not None and not ih.empty and "close" in ih.columns
                    and nav_hist is not None and not nav_hist.empty):
                growth = nav_hist.set_index("date")["growth"].astype(float).dropna()
                idx_close = ih.set_index("date")["close"].astype(float)
                tracking_error = M.calc_tracking_error(growth, idx_close)
                tracking_difference = M.calc_tracking_difference(growth, idx_close)
        q = Q.evaluate(fund_scale, avg_amount_20d, tracking_error)
        # 新基金 TE 备注：成立/数据窗口 < NEW_FUND_YEARS 年且质量因 TE 不达标时，提示 TE 参考意义有限
        nh_tmp = nav_hists.get(c)
        if tracking_error is not None and nh_tmp is not None and not nh_tmp.empty and "date" in nh_tmp.columns:
            nf_note = Q.new_fund_note(
                tracking_error, q.get("quality_grade"),
                nh_tmp["date"].min(), nh_tmp["date"].max(), len(nh_tmp),
            )
            if nf_note:
                notes.append(nf_note)
        # 综合费率（管理费 + 托管费，%），用于重复配置取舍（权重 -> 估值 -> 费率）
        fee_rate = None
        mf = _parse_fee_pct(finfo.get("mgmt_fee"))
        cf = _parse_fee_pct(finfo.get("cust_fee"))
        if mf is not None or cf is not None:
            fee_rate = round((mf or 0.0) + (cf or 0.0), 3)
        # 费率长期损耗提示（相对基准费率复利拖累；fee >= warn_fee 才提示）
        fee_tip = Q.fee_drag_note(fee_rate)

        # ---- 持仓与权重 ----
        shares = _num(hold.get(c, {}).get("shares")) or 0.0
        cost_price = _num(hold.get(c, {}).get("cost_price"))
        market_value = round(shares * price, 2) if price is not None and shares else 0.0
        cur_w = round(market_value / total_assets * 100.0, 2) if total_assets and total_assets > 0 else None
        tgt_w = _num(meta.get("target_weight")) or 0.0
        dev = round(cur_w - tgt_w, 2) if cur_w is not None else None
        pnl_amount = pnl_pct = None
        if shares and price is not None and cost_price:
            pnl_amount = round((price - cost_price) * shares, 2)
            pnl_pct = round((price / cost_price - 1.0) * 100.0, 2)
        # 止损/清仓规则：单品种亏损 >20% 且权重 <3% -> 自动标记淘汰池（P0），不占用 P2
        stop_loss = 0
        if shares and pnl_pct is not None and cur_w is not None:
            if pnl_pct <= RC.STOP_LOSS["loss_pct"] and cur_w < RC.STOP_LOSS["weight_max"]:
                stop_loss = 1

        # ---- 回撤 / 相关性 / 趋势确认（卫星轮动用）----
        mdd = M.max_drawdown(close_series) if close_series is not None else None
        corr60 = M.correlation(close_series, bench_close, 60) if close_series is not None and bench_close is not None else None
        corr250 = M.correlation(close_series, bench_close, 250) if close_series is not None and bench_close is not None else None
        ret20 = M.period_return(close_series, RC.SATELLITE_ROTATION["trend_lookback_days"]) if close_series is not None else None
        ret60 = M.period_return(close_series, RC.SATELLITE_ROTATION["excess_lookback_days"]) if close_series is not None else None
        excess60 = M.relative_excess(close_series, bench_close, RC.SATELLITE_ROTATION["excess_lookback_days"]) if close_series is not None and bench_close is not None else None
        above_ma20 = M.ma_position(close_series, RC.SATELLITE_ROTATION["ma_window"]) if close_series is not None else None

        # ---- RSI6（辅助止盈提示，不生成卖出指令）----
        rsi6 = M.rsi(close_series, RC.RSI["period"]) if close_series is not None else None
        # ---- 跨境 ETF 溢价三档（<8% 优选 / 8%~10% 观望 / >=10% 放弃）----
        prem_grade = RC.qdii_premium_grade(premium) if flags["is_qdii"] else None

        row = {
            "date": "",
            "code": c,
            "name": name,
            "type": meta.get("type") or C.TYPE_UNCLASSIFIED,
            "index_code": idx,
            "price": round(price, 4) if price is not None else None,
            "nav": nav,
            "nav_date": nav_date,
            "shares": shares,
            "cost_price": cost_price,
            "market_value": market_value,
            "current_weight": cur_w,
            "target_weight": tgt_w,
            "deviation": dev,
            "pe": pe,
            "pe_pct": pe_pct,
            "pe_window": pe_window,
            "pb": pb,
            "pb_pct": pb_pct,
            "pb_window": pb_window,
            "dividend_yield": div_yield,
            "erp": erp,
            "erp_pct": erp_pct,
            "max_drawdown_250d": mdd,
            "rsi6": rsi6,
            "corr_60d": corr60,
            "corr_250d": corr250,
            "dup_code": dup.get(c, (None, None))[0],
            "dup_corr": round(dup[c][1], 3) if c in dup else None,
            "premium_rate": premium,
            "premium_grade": prem_grade["label"] if prem_grade else None,
            "pnl_amount": pnl_amount,
            "pnl_pct": pnl_pct,
            "anchor_name": None, "anchor_value": None, "anchor_judge": None, "anchor_state": None,
            "anchor_priority": None, "anchor_action": None, "anchor_reason": None,
            "fund_scale": fund_scale, "avg_amount_20d": avg_amount_20d, "tracking_error": tracking_error,
            "tracking_difference": tracking_difference,
            "quality_grade": q["quality_grade"], "quality_note": q["quality_note"],
            "fee_rate": fee_rate, "fee_tip": fee_tip, "stop_loss": stop_loss,
            "grid_up_pct": grid_up_override, "grid_down_pct": grid_down_override,
            "ret_20d": ret20, "ret_60d": ret60, "excess_60d": excess60,
            "above_ma20": int(above_ma20) if above_ma20 is not None else None,
            "pool_type": str(meta.get("pool_type") or "core"),
            "status_tag": "",
            "tags": [],
            "data_date": data_date,
            "valuation_date": val_date,
            "notes": "；".join(notes),
            **flags,
        }
        row["status_tag"], row["tags"] = R.classify(row)
        if row.get("pool_type") == "satellite" and "卫星池" not in row["tags"]:
            row["tags"].append("卫星池")
        if anchor:
            for k in ("anchor_name", "anchor_value", "anchor_judge", "anchor_state",
                      "anchor_priority", "anchor_action", "anchor_reason"):
                row[k] = anchor.get(k)
            row["status_tag"] = anchor["anchor_tag"]
            if row.get("anchor_reason") and flags["is_qdii"] and nav_date:
                row["anchor_reason"] = f"{row['anchor_reason']}；净值日期 {nav_date}"
            row["tags"] = [t for t in row["tags"] if t != row["status_tag"]]
            if anchor["anchor_state"] == "已配置":
                row["notes"] = "；".join(
                    x for x in notes if "未配置跟踪指数代码" not in x and "该指数无 PE/PB 数据源" not in x
                )
        rows.append(row)

        new_instruments.append({
            "code": c, "name": name, "type": row["type"],
            "target_weight": tgt_w, "index_code": idx,
            "dividend_yield_override": div_override,
            "grid_up_pct": grid_up_override, "grid_down_pct": grid_down_override,
            "pool_type": row.get("pool_type") or "core", **flags,
        })

    diag = pd.DataFrame(rows)
    for col in C.DIAG_COLUMNS:
        if col not in diag.columns:
            diag[col] = None
    diag = diag[C.DIAG_COLUMNS]

    snapshot_date = max([r["data_date"] for r in rows if r["data_date"]], default=datetime.now().strftime("%Y-%m-%d"))
    diag["date"] = snapshot_date

    # 卫星轮动参考（独立 P7 分支）：卫星池未持仓候选 + 持仓 pool_type=satellite
    try:
        sat_candidates = _build_satellite_candidates(ds, sat_pool_codes, list_map, bench_close, set(codes))
        satellite_result = SAT.evaluate(diag, sat_candidates, total_assets or 0.0, sat_pool_codes)
    except Exception as e:  # noqa: BLE001
        ds.warnings.append(f"卫星轮动计算降级：{e}")
        satellite_result = SAT.evaluate(diag, pd.DataFrame(), total_assets or 0.0, sat_pool_codes)

    has_holdings = any((r["shares"] or 0) > 0 for r in rows)
    has_targets = sum((r["target_weight"] or 0) for r in rows) > 0
    try:
        month = int(str(snapshot_date)[5:7])
    except Exception:
        month = datetime.now().month
    rebalance_window = RC.in_rebalance_window(month)
    signals = R.build_signals(diag, cash or 0.0, total_assets or 0.0, has_holdings, has_targets,
                              rebalance_window=rebalance_window)

    # 5) 落库
    S.init_db()
    S.save_snapshot(snapshot_date, diag)
    S.save_signals(snapshot_date, signals)
    # 批次跟踪（R-63）：按行动清单自动建批次（幂等）
    S.sync_batches(signals, snapshot_date)
    if new_instruments:
        S.save_instruments(pd.DataFrame(new_instruments))
    S.set_config("total_assets", total_assets or 0.0)
    S.set_config("cash_available", cash or 0.0)
    S.set_config("market_state", json.dumps(market_state, ensure_ascii=False))
    S.set_config("satellite_rotation", satellite_result)
    S.set_config("satellite_pool", sat_pool_codes)
    S.set_config("last_refresh_at", datetime.now().isoformat(timespec="seconds"))
    # 口径对账：快照日期（本次刷新/持仓录入日） vs 行情日期（最近交易日收盘）
    S.set_config("snapshot_date", datetime.now().strftime("%Y-%m-%d"))
    S.set_config("market_data_date", snapshot_date)

    return RefreshResult(
        diag=diag, signals=signals, warnings=list(ds.warnings), snapshot_date=snapshot_date,
        total_assets=total_assets or 0.0, cash=cash or 0.0, data_date=snapshot_date,
        rebalance_window=rebalance_window, market_state=market_state,
    )
