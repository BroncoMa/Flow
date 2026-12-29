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


def _flag_value(raw, default: int) -> int:
    """单个 flag 取值：手工值优先，None/空串/NaN 回退自动推断。

    注意不能用 `raw or default`：手工填 0（如 is_qdii=0）会被 or 吞成自动推断值。
    """
    if raw is None:
        return int(default)
    try:
        if pd.isna(raw):
            return int(default)
    except Exception:
        pass
    if isinstance(raw, str):
        s = raw.strip()
        if s == "":
            return int(default)
        try:
            return 1 if float(s) != 0 else 0
        except Exception:
            return int(default)
    try:
        return 1 if float(raw) != 0 else 0
    except Exception:
        return int(default)


def resolve_flags(meta: dict | None, auto: dict) -> dict:
    """合并手工 flag 与自动推断（手工显式填 0 必须生效）。"""
    meta = meta if isinstance(meta, dict) else {}
    return {k: _flag_value(meta.get(k), auto[k]) for k in auto}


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
            avg_amount_20d = M.avg_amount_yi(hist)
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
                total_assets: float, cash: float, refreshed_on: str | None = None) -> RefreshResult:
    """刷新主流程。refreshed_on 可显式指定快照日期（YYYY-MM-DD），默认取当天（便于测试与补跑）。"""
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
    # 1.5) 基金费率信息（同花顺基金页；份额规模为季度滞后披露，仅作日频份额缺失时的兜底）
    fund_infos = {c: ds.fetch_fund_info_ths(c) for c in codes}
    # 1.55) 交易所日频份额（规模统一口径 + 资金流框架；覆盖全部配置标的，增量缓存）
    flow_share_data: dict = {}
    priority_codes = list(dict.fromkeys(
        [*RC.ETF_FLOW_FRAMEWORK["codes"], *RC.BROAD_FLOW_FRAMEWORK["codes"],
         *RC.BLUECHIP_FRAMEWORK["codes"], *RC.GROWTH_FRAMEWORK["codes"],
         *RC.SECTOR_FRAMEWORK["codes"]]
    ))
    code_set = {str(c) for c in codes}
    share_targets = [str(c) for c in priority_codes if str(c) in code_set]
    share_targets += [str(c) for c in codes if str(c) not in set(share_targets)]
    for c in share_targets:
        if not (c.isdigit() and len(c) == 6):
            continue
        # 沪市（5/6 开头）走上交所日频份额；深市（1 开头）走深交所日频份额
        if c.startswith("1"):
            if hasattr(ds, "fetch_szse_etf_shares"):
                df_sh = ds.fetch_szse_etf_shares(c)
            else:
                df_sh = None
        elif hasattr(ds, "fetch_sse_etf_shares"):
            df_sh = ds.fetch_sse_etf_shares(c)
        else:
            df_sh = None
        if df_sh is not None and not df_sh.empty:
            flow_share_data[c] = df_sh
    # 1.56) 东财 ETF 主力资金流（订单流口径，与申赎份额口径不同；仅港股宽基框架标的）
    main_flow_data: dict = {}
    for c in [str(x) for x in RC.HANGSENG_FRAMEWORK["codes"] if str(x) in codes]:
        if hasattr(ds, "fetch_etf_fund_flow"):
            df_mf = ds.fetch_etf_fund_flow(c)
            if df_mf is not None and not df_mf.empty:
                main_flow_data[c] = df_mf
    # 1.6) 净值历史（跟踪误差用；日增长率含分红调整；12 小时缓存）
    nav_hists = {c: ds.fetch_etf_nav_hist(c) for c in codes}
    # 1.7) 汇率与实时 IOPV 输入（外管局中间价 + 同花顺最新净值/申赎状态 + 跨境跟踪指数）
    fx_cfg = RC.FX_IOPV
    fx_rates = ds.fetch_fx_rates()
    spot_nav = ds.fetch_fund_spot_nav()
    # 同花顺 REST 增强（可选）：官方净值/净值日期与盘中行情快照
    ht_nav = ds.fetch_hithink_nav_snapshot(codes) if hasattr(ds, "fetch_hithink_nav_snapshot") else None
    ht_snap = ds.fetch_hithink_snapshot(codes) if hasattr(ds, "fetch_hithink_snapshot") else None
    ht_nav_map = (
        ht_nav.drop_duplicates("code").set_index("code").to_dict("index")
        if ht_nav is not None and not ht_nav.empty else {}
    )
    ht_snap_map = (
        ht_snap.drop_duplicates("code").set_index("code").to_dict("index")
        if ht_snap is not None and not ht_snap.empty else {}
    )
    cross_codes = [c for c in codes if c in fx_cfg["cross_border"]]
    ov_indexes: dict[str, pd.Series] = {}
    for c in cross_codes:
        spec = fx_cfg["cross_border"][c]
        ih = ds.fetch_overseas_index_daily(spec["index"], spec["index_source"])
        if ih is not None and not ih.empty:
            ov_indexes[c] = ih.set_index("date")["close"].astype(float).sort_index()
    fx_series: dict[str, pd.Series] = {}
    if fx_rates is not None and not fx_rates.empty:
        for cur in ("美元", "日元", "港元"):
            if cur in fx_rates.columns:
                fx_series[cur] = pd.Series(
                    pd.to_numeric(fx_rates[cur], errors="coerce").to_numpy(),
                    index=pd.to_datetime(fx_rates["date"]),
                ).dropna().sort_index()
    spot_nav_map = (
        spot_nav.drop_duplicates("code").set_index("code").to_dict("index")
        if spot_nav is not None and not spot_nav.empty else {}
    )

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
    # 2.55) 类现金 ETF 机会成本基准：银行间质押式回购利率（FDR007）
    cash_codes = [c for c in RC.CASH_FRAMEWORK["codes"] if c in codes]
    repo_ctx = None
    if cash_codes and hasattr(ds, "fetch_repo_rates"):
        repo_df = ds.fetch_repo_rates()
        if repo_df is not None and not repo_df.empty:
            rcol = RC.CASH_FRAMEWORK["repo_symbol"]
            if rcol in repo_df.columns:
                rr = pd.to_numeric(repo_df[rcol], errors="coerce").dropna()
                if not rr.empty:
                    repo_ctx = {
                        "symbol": rcol,
                        "rate": round(float(rr.iloc[-1]), 3),
                        "date": pd.to_datetime(repo_df.loc[rr.index[-1], "date"]).strftime("%Y-%m-%d"),
                    }

    # 2.6) 市场状态（三势战法）：多指数加权（上证 + 沪深300 + 创业板指），下跌优先需连续确认
    ms_cfg = RC.MARKET_STATE
    ms_indices = ms_cfg.get("indices") or []
    ms_main_symbol = ms_cfg.get("index_symbol", "sh000001")
    ms_hist = ds.fetch_index_daily(ms_main_symbol, cache_name="sse_index_000001")
    ms_extras: dict = {}
    for it in ms_indices[1:]:
        ms_extras[it["symbol"]] = ds.fetch_index_daily(it["symbol"])
    prev_ms = None
    _raw_prev = S.get_config("market_state")
    if _raw_prev:
        try:
            prev_ms = json.loads(_raw_prev) if isinstance(_raw_prev, str) else _raw_prev
        except Exception:
            prev_ms = None
    market_state = MS.evaluate(ms_hist, extras=ms_extras, prev=prev_ms)

    # 3) 估值数据（按去重后的指数串行拉取：新浪/乐咕接口内部依赖 py_mini_racer(V8)，
    #    并发初始化会导致进程崩溃，故此处显式串行，牺牲速度换稳定性）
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
    # 重复配置：以 250 日长周期相关性为主判据；60 日短期同涨跌只作「观察」提示，不触发 P1 清仓
    dup, dup_short = M.duplicate_map(closes)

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
        nav_source = "etf_list" if nav is not None else ""
        # 净值兜底：ETF 列表最新净值缺失（QDII 常滞后/未披露）时，用基金净值历史的最新一条
        if nav is None:
            nh = nav_hists.get(c)
            if nh is not None and not nh.empty and "nav" in nh.columns:
                nh2 = nh.dropna(subset=["nav"])
                if not nh2.empty:
                    nav = _num(nh2["nav"].iloc[-1])
                    nav_date = pd.to_datetime(nh2["date"].iloc[-1]).strftime("%Y-%m-%d")
                    nav_source = "nav_hist"
                    notes.append(f"净值取自基金净值历史（{nav_date}）")
        # 同花顺官方净值快照：日期更新者优先，同日以官方披露净值为准
        hn = ht_nav_map.get(c) or {}
        hn_nav = _num(hn.get("nav"))
        hn_date = hn.get("nav_date")
        if hn_nav is not None and hn_date is not None and not pd.isna(hn_date):
            hn_ts = pd.Timestamp(hn_date)
            if not nav_date or hn_ts >= pd.Timestamp(nav_date):
                nav, nav_date, nav_source = hn_nav, hn_ts.strftime("%Y-%m-%d"), "ths_nav_snapshot"

        auto = _auto_flags(official, str(info.get("fund_type") or ""))
        flags = resolve_flags(meta, auto)
        if c in C.PROXY_NOTES:
            notes.append(C.PROXY_NOTES[c])
        if c in dup_short:
            _sp, _sv = dup_short[c]
            notes.append(
                f"60日短周期相关性 {_sv:.2f}（与 {_sp}）> {C.CORR_SHORT_WARN:.2f}，仅观察，不计入重复配置"
            )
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

        # ---- 溢价率：跨境标的优先用「汇率 + 跟踪指数」实时估算 IOPV ----
        cross = fx_cfg["cross_border"].get(c)
        premium_basis = "none"
        premium_lag = None
        premium_iopv = None
        iopv_est = None
        iopv_date = None
        fx_code = cross["fx"] if cross else None
        fx_rate_val = None
        fx_date_val = None
        fx_ret_pct = None
        idx_ret_pct = None
        subscribe_status = None
        redeem_status = None
        if cross:
            sn = spot_nav_map.get(c) or {}
            subscribe_status = sn.get("subscribe_status") or None
            redeem_status = sn.get("redeem_status") or None
            # 最新可得净值：同花顺实时净值优先于 ETF 列表/净值历史
            sn_nav = _num(sn.get("nav"))
            sn_date = sn.get("nav_date")
            if sn_nav is not None and sn_date is not None and not pd.isna(sn_date):
                sn_ts = pd.Timestamp(sn_date)
                if not nav_date or sn_ts >= pd.Timestamp(nav_date):
                    nav, nav_date, nav_source = sn_nav, sn_ts.strftime("%Y-%m-%d"), "ths_spot_nav"
            hn = ht_nav_map.get(c) or {}
            hn_nav = _num(hn.get("nav"))
            hn_date = hn.get("nav_date")
            if hn_nav is not None and hn_date is not None and not pd.isna(hn_date):
                hn_ts = pd.Timestamp(hn_date)
                if not nav_date or hn_ts >= pd.Timestamp(nav_date):
                    nav, nav_date, nav_source = hn_nav, hn_ts.strftime("%Y-%m-%d"), "ths_nav_snapshot"
            premium_lag = M.calc_premium(price, nav)
            fx_s = fx_series.get(fx_code)
            if fx_s is not None and not fx_s.empty:
                fx_date_val = fx_s.index.max().strftime("%Y-%m-%d")
                fx_rate_val = round(float(fx_s.iloc[-1]) / fx_cfg["fx_unit"], 5)  # 元/单位外币
            # 目标日取行情日、指数最新日、汇率最新日的最大值：
            # 与行情日同日 -> 用于决策溢价；晚于行情日 -> 仅作参考 IOPV，避免跨日错配
            as_of = pd.to_datetime(data_date) if data_date else pd.Timestamp.today().normalize()
            if c in ov_indexes and not ov_indexes[c].empty:
                as_of = max(as_of, ov_indexes[c].index.max())
            if fx_s is not None and not fx_s.empty:
                as_of = max(as_of, fx_s.index.max())
            est = M.estimate_iopv_live(
                nav, pd.to_datetime(nav_date) if nav_date else None,
                ov_indexes.get(c), fx_s, as_of,
                max_gap_pct=fx_cfg["max_iopv_nav_gap_pct"],
            )
            iopv_est = est["iopv"]
            iopv_date = est["iopv_date"]
            idx_ret_pct = est["index_ret_pct"]
            fx_ret_pct = est["fx_ret_pct"]
            # 无 IOPV 增量时，仍给出最新指数/汇率日变动供参考
            if idx_ret_pct is None and c in ov_indexes and len(ov_indexes[c]) > 1:
                idx_ret_pct = round(float(ov_indexes[c].pct_change().dropna().iloc[-1]) * 100.0, 4)
            if fx_ret_pct is None and fx_s is not None and len(fx_s) > 1:
                fx_ret_pct = round(float(fx_s.pct_change().dropna().iloc[-1]) * 100.0, 4)
            if iopv_est is not None and iopv_date == data_date:
                premium_iopv = M.calc_premium_iopv(price, iopv_est)
            if premium_iopv is not None:
                premium = premium_iopv
                premium_basis = "iopv_est"
            else:
                premium = premium_lag
                premium_basis = "nav_lag" if premium is not None else "none"
        else:
            is_commodity_rule = str(c) in RC.COMMODITY_FRAMEWORK["codes"]
            is_cash_rule = str(c) in RC.CASH_FRAMEWORK["codes"]
            is_broad_rule = str(c) in RC.BROAD_FLOW_FRAMEWORK["codes"]
            is_bluechip_rule = str(c) in RC.BLUECHIP_FRAMEWORK["codes"]
            is_growth_rule = str(c) in RC.GROWTH_FRAMEWORK["codes"]
            is_sector_rule = str(c) in RC.SECTOR_FRAMEWORK["codes"]
            premium = M.calc_premium(price, nav) if (
                flags["is_qdii"] or is_commodity_rule or is_cash_rule or is_broad_rule
                or is_bluechip_rule or is_growth_rule or is_sector_rule
            ) else None
            if is_cash_rule and price is not None and nav and nav > 0:
                # 类现金 ETF 阈值在 0.02%/0.05% 量级，需保留 4 位小数，0.01% 粒度会丢信号
                premium = round((price / nav - 1.0) * 100.0, 4)
            premium_basis = "nav_lag" if premium is not None else "none"
            if is_broad_rule and premium is not None:
                notes.append(
                    f"宽基ETF折溢价 {premium:+.2f}%（基准净值 {nav_date or '未知'} {nav:.4f}，滞后净值口径，"
                    "仅作参考、不设溢价门禁）"
                )
            if is_bluechip_rule and premium is not None:
                notes.append(
                    f"蓝筹宽基ETF折溢价 {premium:+.2f}%（基准净值 {nav_date or '未知'} {nav:.4f}，滞后净值口径，"
                    "仅作参考、不设溢价门禁）"
                )
            if is_growth_rule and premium is not None:
                notes.append(
                    f"成长宽基ETF折溢价 {premium:+.2f}%（基准净值 {nav_date or '未知'} {nav:.4f}，滞后净值口径，"
                    "仅作参考、不设溢价门禁）"
                )
            if is_sector_rule and premium is not None:
                notes.append(
                    f"行业主题ETF折溢价 {premium:+.2f}%（基准净值 {nav_date or '未知'} {nav:.4f}，滞后净值口径，"
                    "仅作参考、不设溢价门禁）"
                )
            if is_cash_rule and premium is not None:
                notes.append(
                    f"现金管理ETF折溢价 {premium:+.3f}%（基准净值 {nav_date or '未知'} {nav:.4f}，滞后净值口径）"
                )
            if is_commodity_rule and premium is not None:
                notes.append(
                    f"商品ETF溢价 {premium:+.2f}%（基准净值 {nav_date or '未知'} {nav:.4f}，"
                    "滞后净值口径，非实时IOPV）"
                )
                if premium > RC.COMMODITY_FRAMEWORK["premium_warn"]:
                    notes.append(
                        f"溢价 {premium:.2f}% > {RC.COMMODITY_FRAMEWORK['premium_warn']:.0f}%，"
                        "暂停加仓并提示溢价回归风险"
                    )

        if cross:
            chg_txt = ""
            if idx_ret_pct is not None or fx_ret_pct is not None:
                i_txt = "—" if idx_ret_pct is None else f"{idx_ret_pct:+.2f}"
                f_txt = "—" if fx_ret_pct is None else f"{fx_ret_pct:+.2f}"
                chg_txt = (
                    f"（跟踪指数 {cross['index_name']} 日变动 {i_txt}%，"
                    f"{fx_code}/CNY 日变动 {f_txt}%）"
                )
            if premium_basis == "iopv_est":
                diff_txt = f"，较滞后净值口径 {premium - premium_lag:+.2f}pp" if premium_lag is not None else ""
                notes.append(
                    f"实时估算溢价 {premium:.2f}%（IOPV≈{iopv_est:.4f}，基准净值 {nav_date} {nav:.4f}）"
                    f"{chg_txt}{diff_txt}"
                )
            elif iopv_est is not None and iopv_date and iopv_date > data_date:
                notes.append(
                    f"参考 IOPV≈{iopv_est:.4f}（{iopv_date}，基准净值 {nav_date} {nav:.4f}）{chg_txt}；"
                    "该日期晚于行情日，仅作盘前/盘中参考，未用于当日溢价计算"
                )
            elif iopv_est is not None and iopv_date and iopv_date < data_date:
                notes.append(
                    f"最新可得 IOPV≈{iopv_est:.4f}（{iopv_date}，基准净值 {nav_date} {nav:.4f}）{chg_txt}；"
                    f"该指数在 {data_date} 无更新，未能估算行情日 IOPV，决策溢价仍用滞后净值"
                )
            elif idx_ret_pct is not None or fx_ret_pct is not None:
                notes.append(f"{cross['index_name']} / {fx_code}-CNY 日变动{chg_txt}，当日净值已披露、IOPV 无增量")
            if subscribe_status or redeem_status:
                notes.append(f"申赎状态：申购 {subscribe_status or '—'} / 赎回 {redeem_status or '—'}")
        elif flags["is_qdii"] and premium is None:
            notes.append("QDII 溢价率数据缺失（缺净值或市价）")
        elif flags["is_qdii"] and nav_date and data_date and nav_date < data_date:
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
        if (premium_basis == "iopv_est" and premium_lag is not None
                and abs(premium - premium_lag) > fx_cfg["max_premium_diff_pp"]):
            notes.append(
                f"估算溢价与滞后净值口径相差 {premium - premium_lag:+.2f}pp，"
                "IOPV 为指数+汇率推算值，非交易所实时 IOPV，需以盘口为准"
            )

        # ---- 跨境 ETF 分层溢价与技术确认（QDII_PREMIUM_FRAMEWORK / TECH_CONFIRM）----
        fw = RC.QDII_PREMIUM_FRAMEWORK
        tc = RC.TECH_CONFIRM
        nav_series = None
        nh = nav_hists.get(c)
        if nh is not None and not nh.empty and "nav" in nh.columns and "date" in nh.columns:
            nav_series = pd.Series(
                pd.to_numeric(nh["nav"], errors="coerce").values,
                index=pd.to_datetime(nh["date"]),
            ).dropna().sort_index()
        if cross and sn_nav is not None and sn_date is not None and not pd.isna(sn_date):
            extra = pd.Series([float(sn_nav)], index=[pd.Timestamp(sn_date)])
            nav_series = pd.concat([nav_series, extra]) if nav_series is not None else extra
            nav_series = nav_series[~nav_series.index.duplicated(keep="last")].sort_index()
        prem_hist = None
        if flags["is_qdii"] and cross:
            _, prem_hist = M.iopv_series(close_series, nav_series, ov_indexes.get(c), fx_series.get(fx_code))
        hist_caliber_ok = prem_hist is not None
        if prem_hist is None and flags["is_qdii"]:
            prem_hist = M.premium_series(close_series, nav_series)
        # 当前用 IOPV 估算、但历史分位无同口径序列时，不给分位以免口径混用误判
        if premium_basis == "iopv_est" and not hist_caliber_ok:
            prem_hist = None
        premium_q20_1y = (
            M.percentile_value(prem_hist, fw["buy_quantile"], fw["premium_window"])
            if prem_hist is not None else None
        )
        premium_rank_1y = (
            M.percentile_rank(prem_hist, fw["premium_window"])
            if prem_hist is not None else None
        )
        nav_ma20 = M.ma_value(nav_series, tc["nav_ma_window"]) if nav_series is not None else None
        nav_ma20_slope_pct = (
            M.ma_slope_pct(nav_series, tc["nav_ma_window"], tc["nav_ma_lookback"])
            if nav_series is not None else None
        )
        rsi14 = M.rsi(close_series, tc["rsi_period"]) if close_series is not None else None
        rsi14_rebound = (
            M.oversold_rebound(close_series, tc["rsi_period"], tc["rsi_oversold"],
                               tc["rsi_rebound"], tc["rsi_lookback"])
            if close_series is not None else None
        )
        daily_chg_pct = None
        if close_series is not None and len(close_series) >= 2:
            p_prev, p_last = float(close_series.iloc[-2]), float(close_series.iloc[-1])
            if p_prev > 0:
                daily_chg_pct = round((p_last / p_prev - 1.0) * 100.0, 3)
        rsi14_prev = None
        rsi14_recent_min = None
        rsi14_fade = None
        ma50 = M.ma_value(close_series, 50) if close_series is not None else None
        low_60d = M.low_value(close_series, fw["low_window"]) if close_series is not None else None
        volume_ratio_20d = None
        if hist is not None and not hist.empty and "volume" in hist.columns:
            v = pd.to_numeric(hist["volume"], errors="coerce").dropna().astype(float)
            if len(v) >= 21 and float(v.iloc[-21:-1].mean()) > 0:
                volume_ratio_20d = round(float(v.iloc[-1]) / float(v.iloc[-21:-1].mean()), 3)

        # 商品 ETF 买卖点框架：把金价企稳/大跌与关键技术位写入备注
        if str(c) in RC.COMMODITY_FRAMEWORK["codes"]:
            au_chg = gold.get("au_daily_chg_pct") if isinstance(gold, dict) else None
            au_vr = gold.get("au_volume_ratio") if isinstance(gold, dict) else None
            au_stab = gold.get("au_stabilized") if isinstance(gold, dict) else None
            au_drop = gold.get("au_big_drop_volume") if isinstance(gold, dict) else None
            au_txt = (
                f"AU0({gold.get('au_date') or '—'}) 日变动 {au_chg:+.2f}%"
                + (f"、量比 {au_vr:.2f}" if au_vr is not None else "")
                + ("，企稳确认（连续3日不创新低+>1%阳线）" if au_stab else "，未企稳")
                + ("；⚠金价放量下跌>2%" if au_drop else "")
            ) if au_chg is not None else "AU0 企稳信号数据不足"
            notes.append(
                f"买点待：溢价≤{RC.COMMODITY_FRAMEWORK['premium_buy_max']:.1f}%"
                + (f" + 净值站上MA20({nav_ma20:.4f})且走平" if nav_ma20 is not None else " + 净值MA20数据缺失")
                + f" + 金价企稳；{au_txt}"
            )
            sell_parts = []
            if ma50 is not None:
                sell_parts.append(f"反弹至MA50({ma50:.4f})±{RC.COMMODITY_FRAMEWORK['ma50_band_pct']:.0f}%未放量")
            if low_60d is not None:
                sell_parts.append(f"收盘跌破近60日低点({low_60d:.4f})")
            sell_parts.append("金价单日大跌>2%且放量")
            notes.append("卖点盯：" + " / ".join(sell_parts))

        # 港股红利 ETF 买卖点框架：上交所日频份额 → 资金流信号 + 近120日前高
        flow_sig = None
        high_120d = (
            M.high_value(close_series, RC.ETF_FLOW_FRAMEWORK["high_window"])
            if close_series is not None else None
        )
        if str(c) in RC.ETF_FLOW_FRAMEWORK["codes"]:
            ff = RC.ETF_FLOW_FRAMEWORK
            nav_ref = nav if nav is not None else price
            flow_sig = M.share_flow_signals(
                flow_share_data.get(c), nav_ref,
                ease_wan=ff["flow_ease_wan"], accel_wan=ff["flow_accel_wan"],
                short_window=ff["flow_short_window"], long_window=ff["flow_long_window"],
            )
            if flow_sig.get("sufficient"):
                f1, f5, f20 = (flow_sig.get("flow_1d_wan"), flow_sig.get("flow_5d_wan"),
                               flow_sig.get("flow_20d_wan"))
                sh_yi = (flow_sig.get("share_latest") or 0.0) / 1e8
                notes.append(
                    f"份额资金流（上交所日频，{flow_sig.get('flow_date')}）：单日 "
                    + (f"{f1:+,.0f} 万元" if f1 is not None else "—")
                    + (f"，近5日 {f5:+,.0f} 万元" if f5 is not None else "")
                    + (f"，近20日 {f20:+,.0f} 万元" if f20 is not None else "")
                    + f"；最新份额 {sh_yi:.2f} 亿份"
                    + (f"，年内 {flow_sig['share_ytd_chg_pct']:+.2f}%"
                       if flow_sig.get("share_ytd_chg_pct") is not None else "")
                    + f"；流出放缓 {'是' if flow_sig.get('flow_eased') else '否'}"
                    + f"，流出加速 {'是' if flow_sig.get('flow_accel') else '否'}"
                )
                notes.append(
                    f"买点待：溢价≤{ff['premium_buy_max']:.1f}%"
                    + (f" + 净值站稳MA20({nav_ma20:.4f})且平缓" if nav_ma20 is not None else " + 净值MA20数据缺失")
                    + f" + 资金流出放缓（单日净赎回≤{ff['flow_ease_wan']:.0f}万元或连续2日净申购）"
                )
                sell_parts = []
                if high_120d is not None:
                    sell_parts.append(f"反弹至前高({high_120d:.4f})±{ff['high_band_pct']:.1f}%未放量")
                sell_parts.append(f"RSI14>{ff['rsi_overbought']:.0f}")
                sell_parts.append(f"资金流出加速（单日净赎回>{ff['flow_accel_wan']:.0f}万元或近5日扩大）")
                notes.append("卖点盯：" + " / ".join(sell_parts))
            else:
                notes.append("份额资金流数据不足（上交所日频份额或净值缺失），资金流买点/卖点不推断")

        # 宽基 ETF（中证500 510500）买卖点框架：上交所日频份额（亿元量级阈值）+ 净值前低 + PE分位
        nav_low_20d = None
        if str(c) in RC.BROAD_FLOW_FRAMEWORK["codes"]:
            bf = RC.BROAD_FLOW_FRAMEWORK
            nav_low_20d = M.prior_low(nav_series, bf["low_window"]) if nav_series is not None else None
            nav_ref = nav if nav is not None else price
            flow_sig = M.share_flow_signals(
                flow_share_data.get(c), nav_ref,
                ease_wan=bf["flow_ease_wan"], accel_wan=bf["flow_accel_wan"],
                short_window=bf["flow_short_window"], long_window=bf["flow_long_window"],
            )
            if flow_sig.get("sufficient"):
                f1, f5, f20 = (flow_sig.get("flow_1d_wan"), flow_sig.get("flow_5d_wan"),
                               flow_sig.get("flow_20d_wan"))
                sh_yi = (flow_sig.get("share_latest") or 0.0) / 1e8
                notes.append(
                    f"份额资金流（上交所日频，{flow_sig.get('flow_date')}）：单日 "
                    + (f"{f1/1e4:+.2f} 亿元" if f1 is not None else "—")
                    + (f"，近5日 {f5/1e4:+.2f} 亿元" if f5 is not None else "")
                    + (f"，近20日 {f20/1e4:+.2f} 亿元" if f20 is not None else "")
                    + f"；最新份额 {sh_yi:.2f} 亿份"
                    + (f"，年内 {flow_sig['share_ytd_chg_pct']:+.2f}%"
                       if flow_sig.get("share_ytd_chg_pct") is not None else "")
                    + f"；流出放缓 {'是' if flow_sig.get('flow_eased') else '否'}"
                    + f"，流出加速 {'是' if flow_sig.get('flow_accel') else '否'}"
                )
                notes.append(
                    f"宽基买点待：资金流出放缓/转正（单日净赎回≤{bf['flow_ease_wan']/1e4:.0f}亿元或连续2日净申购）"
                    + (f" + 净值站稳MA20({nav_ma20:.4f})且不再创新低（> 近{int(bf['low_window'])}日前低"
                       + (f" {nav_low_20d:.4f}" if nav_low_20d is not None else " —") + "）"
                       if nav_ma20 is not None else " + 净值MA20数据缺失")
                    + f" + PE分位<{float(bf['pe_pct_max']):.0f}%"
                    + (f"（当前 {pe_pct:.1f}%）" if pe_pct is not None else "（当前 —）")
                )
                sell_parts = []
                if ma50 is not None:
                    sell_parts.append(f"反弹至MA50({ma50:.4f})±{float(bf['resist_band_pct']):.1f}%未放量")
                sell_parts.append(
                    f"资金流出加速（单日净赎回>{bf['flow_accel_wan']/1e4:.0f}亿元或近5日净流出扩大）"
                )
                if nav_low_20d is not None:
                    sell_parts.append(f"净值跌破近{int(bf['low_window'])}日前低({nav_low_20d:.4f})")
                notes.append("卖点盯：" + " / ".join(sell_parts))
            else:
                notes.append("份额资金流数据不足（上交所日频份额或净值缺失），宽基买点/卖点不推断")

        # 蓝筹宽基 ETF（沪深300 510300）：近5/20日净流入持续 + 净值MA20走平 + RSI超卖回升
        if str(c) in RC.BLUECHIP_FRAMEWORK["codes"]:
            bcf = RC.BLUECHIP_FRAMEWORK
            nav_ref = nav if nav is not None else price
            flow_sig = M.share_flow_signals(
                flow_share_data.get(c), nav_ref,
                ease_wan=0.0, accel_wan=bcf["flow_redeem_1d_wan"],
                short_window=bcf["flow_short_window"], long_window=bcf["flow_long_window"],
            )
            st_rsi = (
                M.rsi_framework_state(
                    close_series, period=bcf["rsi_period"], oversold=bcf["rsi_oversold"],
                    rebound=bcf["rsi_rebound"], zone_low=bcf["rsi_fade_zone_low"],
                    zone_high=bcf["rsi_fade_zone_high"], lookback=bcf["rsi_lookback"],
                    fade_max_days=bcf["rsi_fade_max_days"], fade_below=bcf["rsi_fade_below"],
                ) if close_series is not None else None
            )
            if st_rsi and st_rsi.get("sufficient"):
                rsi14_prev = st_rsi["rsi_prev"]
                rsi14_recent_min = st_rsi["recent_min"]
                rsi14_fade = int(bool(st_rsi["fade"])) if st_rsi.get("fade") is not None else None
            if flow_sig.get("sufficient"):
                f1, f5, f20 = (flow_sig.get("flow_1d_wan"), flow_sig.get("flow_5d_wan"),
                               flow_sig.get("flow_20d_wan"))
                sh_yi = (flow_sig.get("share_latest") or 0.0) / 1e8
                notes.append(
                    f"份额资金流（上交所日频，{flow_sig.get('flow_date')}）：单日 "
                    + (f"{f1/1e4:+.2f} 亿元" if f1 is not None else "—")
                    + (f"，近5日 {f5/1e4:+.2f} 亿元" if f5 is not None else "")
                    + (f"，近20日 {f20/1e4:+.2f} 亿元" if f20 is not None else "")
                    + f"；连续净申购 {int(flow_sig.get('inflow_streak_days') or 0)} 日 / "
                      f"连续净赎回 {int(flow_sig.get('outflow_streak_days') or 0)} 日"
                    + f"；最新份额 {sh_yi:.2f} 亿份"
                    + (f"，年内 {flow_sig['share_ytd_chg_pct']:+.2f}%"
                       if flow_sig.get("share_ytd_chg_pct") is not None else "")
                )
                notes.append(
                    "蓝筹宽基买点待：资金净流入持续（近5日且近20日累计净流入>0）"
                    + (f" + 净值站稳MA20({nav_ma20:.4f})且走平(斜率≥{float(bcf['nav_ma_min_slope_pct']):.1f}%)"
                       if nav_ma20 is not None else " + 净值MA20数据缺失")
                    + f" + RSI14从超卖区回升至{float(bcf['rsi_rebound']):.0f}以上"
                    + (f"（当前 {rsi14:.1f}）" if rsi14 is not None else "")
                )
                sell_parts = []
                if ma50 is not None:
                    sell_parts.append(f"反弹至MA50({ma50:.4f})±{float(bcf['resist_band_pct']):.1f}%未放量")
                sell_parts.append(
                    f"资金净流入趋势逆转（连续{int(bcf['flow_redeem_days'])}日净赎回或"
                    f"单日净赎回>{bcf['flow_redeem_1d_wan']/1e4:.0f}亿元）"
                )
                sell_parts.append(
                    f"RSI14冲高至{float(bcf['rsi_fade_zone_low']):.0f}~{float(bcf['rsi_fade_zone_high']):.0f}后拐头向下"
                )
                notes.append("卖点盯：" + " / ".join(sell_parts))
            else:
                notes.append("份额资金流数据不足（上交所日频份额或净值缺失），蓝筹宽基买点/卖点不推断")

        # 成长宽基 ETF（创业板 159915）：近5/20日净流入持续 + RSI超卖回升 + 净值MA20走平
        if str(c) in RC.GROWTH_FRAMEWORK["codes"]:
            gcf = RC.GROWTH_FRAMEWORK
            nav_ref = nav if nav is not None else price
            flow_sig = M.share_flow_signals(
                flow_share_data.get(c), nav_ref,
                ease_wan=0.0, accel_wan=gcf["flow_redeem_1d_wan"],
                short_window=gcf["flow_short_window"], long_window=gcf["flow_long_window"],
            )
            st_rsi = (
                M.rsi_framework_state(
                    close_series, period=gcf["rsi_period"], oversold=gcf["rsi_oversold"],
                    rebound=gcf["rsi_rebound"], zone_low=gcf["rsi_fade_zone_low"],
                    zone_high=gcf["rsi_fade_zone_high"], lookback=gcf["rsi_lookback"],
                    fade_max_days=gcf["rsi_fade_max_days"], fade_below=gcf["rsi_fade_below"],
                ) if close_series is not None else None
            )
            if st_rsi and st_rsi.get("sufficient"):
                rsi14_prev = st_rsi["rsi_prev"]
                rsi14_recent_min = st_rsi["recent_min"]
                rsi14_fade = int(bool(st_rsi["fade"])) if st_rsi.get("fade") is not None else None
            if flow_sig.get("sufficient"):
                f1, f5, f20 = (flow_sig.get("flow_1d_wan"), flow_sig.get("flow_5d_wan"),
                               flow_sig.get("flow_20d_wan"))
                sh_yi = (flow_sig.get("share_latest") or 0.0) / 1e8
                notes.append(
                    f"份额资金流（深交所日频，{flow_sig.get('flow_date')}）：单日 "
                    + (f"{f1/1e4:+.2f} 亿元" if f1 is not None else "—")
                    + (f"，近5日 {f5/1e4:+.2f} 亿元" if f5 is not None else "")
                    + (f"，近20日 {f20/1e4:+.2f} 亿元" if f20 is not None else "")
                    + f"；连续净申购 {int(flow_sig.get('inflow_streak_days') or 0)} 日 / "
                      f"连续净赎回 {int(flow_sig.get('outflow_streak_days') or 0)} 日"
                    + f"；最新份额 {sh_yi:.2f} 亿份"
                    + (f"，年内 {flow_sig['share_ytd_chg_pct']:+.2f}%"
                       if flow_sig.get("share_ytd_chg_pct") is not None else "")
                )
                notes.append(
                    "成长宽基买点待：资金净流入持续（近5日且近20日累计净流入>0）"
                    + f" + RSI14从超卖区回升至{float(gcf['rsi_rebound']):.0f}以上"
                    + (f"（当前 {rsi14:.1f}）" if rsi14 is not None else "")
                    + (f" + 净值站上MA20({nav_ma20:.4f})且走平(斜率≥{float(gcf['nav_ma_min_slope_pct']):.1f}%)"
                       if nav_ma20 is not None else " + 净值MA20数据缺失")
                )
                sell_parts = []
                if nav_ma20 is not None:
                    sell_parts.append(
                        f"反弹至MA20({nav_ma20:.4f})±{float(gcf['resist_band_pct']):.1f}%未放量"
                    )
                sell_parts.append(
                    f"RSI14回升至{float(gcf['rsi_fade_zone_low']):.0f}~{float(gcf['rsi_fade_zone_high']):.0f}后拐头向下"
                )
                sell_parts.append(
                    f"资金净流入趋势逆转（连续{int(gcf['flow_redeem_days'])}日净赎回或"
                    f"单日净赎回>{gcf['flow_redeem_1d_wan']/1e4:.0f}亿元）"
                )
                notes.append("卖点盯：" + " / ".join(sell_parts))
            else:
                notes.append("份额资金流数据不足（深交所日频份额或净值缺失），成长宽基买点/卖点不推断")

        # 港股宽基 ETF（恒生 159920）：东财主力资金流（订单流口径）+ 阻力区/回调低点
        prior_low_20d = None
        main_sig = None
        if str(c) in RC.HANGSENG_FRAMEWORK["codes"]:
            hsf = RC.HANGSENG_FRAMEWORK
            prior_low_20d = (
                M.prior_low(close_series, hsf["low_window"]) if close_series is not None else None
            )
            main_sig = M.main_flow_signals(
                main_flow_data.get(c),
                short_window=hsf["flow_short_window"], long_window=hsf["flow_long_window"],
                tiny_outflow_wan=hsf["flow_tiny_outflow_wan"],
                accel_1d_wan=hsf["flow_accel_1d_wan"],
                inflow_streak_min=hsf["flow_inflow_streak_min"],
            )
            if main_sig.get("sufficient"):
                m1, m5, m5p, m10 = (main_sig.get("flow_1d_wan"), main_sig.get("flow_5d_wan"),
                                    main_sig.get("flow_prev5_wan"), main_sig.get("flow_10d_wan"))
                notes.append(
                    f"主力资金流（东财订单流口径，{main_sig.get('flow_date')}）：单日 "
                    + (f"{m1:+,.0f} 万元" if m1 is not None else "—")
                    + (f"，近5日 {m5:+,.0f} 万元" if m5 is not None else "")
                    + (f"（前5日 {m5p:+,.0f} 万元）" if m5p is not None else "")
                    + (f"，近10日 {m10:+,.0f} 万元" if m10 is not None else "")
                    + f"；连续净流入 {int(main_sig.get('inflow_streak_days') or 0)} 日 / "
                      f"连续净流出 {int(main_sig.get('outflow_streak_days') or 0)} 日"
                    + f"；流出收窄/转正 {'是' if main_sig.get('flow_eased') else '否'}"
                    + f"，流出加速 {'是' if main_sig.get('flow_accel') else '否'}"
                )
                notes.append(
                    f"港股宽基买点待：资金流出收窄至≤{float(hsf['flow_tiny_outflow_wan']):,.0f}万元或连续≥"
                    f"{int(hsf['flow_inflow_streak_min'])}日净流入"
                    + (f" + 净值站稳MA20({nav_ma20:.4f})且走平(斜率≥{float(hsf['nav_ma_min_slope_pct']):.1f}%)"
                       if nav_ma20 is not None else " + 净值MA20数据缺失")
                    + f" + 折价率≤{float(hsf['premium_buy_max']):.0f}%"
                    + (f"（当前 {premium:+.2f}%）" if premium is not None else "（当前 —）")
                )
                notes.append(
                    f"卖点盯：反弹至{float(hsf['resist_low']):.2f}~{float(hsf['resist_high']):.2f}阻力区放量滞涨 / "
                    f"单日主力净流出>{float(hsf['flow_accel_1d_wan']):,.0f}万元或近5日净流出重新扩大 / "
                    f"收盘跌破近{int(hsf['low_window'])}日低点"
                    + (f"({prior_low_20d:.3f})" if prior_low_20d is not None else "")
                )
            else:
                notes.append("主力资金流数据不足（东财资金流序列缺失），港股宽基买点/卖点不推断")

        # 行业主题 ETF（人工智能 515070）：RSI超卖修复 + 净值MA20 + 份额资金流持续净流入
        if str(c) in RC.SECTOR_FRAMEWORK["codes"]:
            sf = RC.SECTOR_FRAMEWORK
            nav_ref = nav if nav is not None else price
            flow_sig = M.share_flow_signals(
                flow_share_data.get(c), nav_ref,
                ease_wan=sf["flow_ease_wan"], accel_wan=sf["flow_accel_wan"],
                short_window=sf["flow_short_window"], long_window=sf["flow_long_window"],
            )
            st_rsi = (
                M.rsi_framework_state(
                    close_series, period=sf["rsi_period"], oversold=sf["rsi_oversold"],
                    rebound=sf["rsi_rebound"], zone_low=sf["rsi_fade_zone_low"],
                    zone_high=sf["rsi_fade_zone_high"], lookback=sf["rsi_lookback"],
                    fade_max_days=sf["rsi_fade_max_days"],
                ) if close_series is not None else None
            )
            if st_rsi and st_rsi.get("sufficient"):
                rsi14_prev = st_rsi["rsi_prev"]
                rsi14_recent_min = st_rsi["recent_min"]
                rsi14_fade = int(bool(st_rsi["fade"])) if st_rsi.get("fade") is not None else None
            if flow_sig.get("sufficient"):
                f1, f5, f5p, f20 = (flow_sig.get("flow_1d_wan"), flow_sig.get("flow_5d_wan"),
                                    flow_sig.get("flow_prev5_wan"), flow_sig.get("flow_20d_wan"))
                sh_yi = (flow_sig.get("share_latest") or 0.0) / 1e8
                notes.append(
                    f"份额资金流（上交所日频，{flow_sig.get('flow_date')}）：单日 "
                    + (f"{f1:+,.0f} 万元" if f1 is not None else "—")
                    + (f"，近5日 {f5:+,.0f} 万元" if f5 is not None else "")
                    + (f"（前5日 {f5p:+,.0f} 万元）" if f5p is not None else "")
                    + (f"，近20日 {f20:+,.0f} 万元" if f20 is not None else "")
                    + f"；连续净申购 {int(flow_sig.get('inflow_streak_days') or 0)} 日"
                    + f"，最新份额 {sh_yi:.2f} 亿份"
                    + (f"，年内 {flow_sig['share_ytd_chg_pct']:+.2f}%"
                       if flow_sig.get("share_ytd_chg_pct") is not None else "")
                )
                notes.append(
                    f"行业主题买点待：RSI14从超卖区回升至{float(sf['rsi_rebound']):.0f}以上"
                    + (f"（当前 {rsi14:.1f}）" if rsi14 is not None else "")
                    + (f" + 净值站稳MA20({nav_ma20:.4f})且走平(斜率≥{float(sf['nav_ma_min_slope_pct']):.1f}%)"
                       if nav_ma20 is not None else " + 净值MA20数据缺失")
                    + f" + 资金净流入持续扩大（连续≥{int(sf['flow_inflow_streak_min'])}日、"
                      f"近5日≥{float(sf['flow_5d_min_wan']):.0f}万元且较前5日扩大）"
                )
                notes.append(
                    f"卖点盯：反弹至MA20±{float(sf['ma20_band_pct']):.1f}%放量滞涨 / "
                    f"RSI14回升至{float(sf['rsi_fade_zone_low']):.0f}~{float(sf['rsi_fade_zone_high']):.0f}后拐头向下 / "
                    f"单日净流出≥{float(sf['flow_outflow_wan']) / 1e4:.0f}亿元"
                )
            else:
                notes.append("份额资金流数据不足（上交所日频份额或净值缺失），行业主题资金流买点/卖点不推断")

        # 类现金 ETF（短融 511360）：年化 carry / 最差单日 / 回购基准利差及买卖点口径
        cash_sig = None
        if str(c) in RC.CASH_FRAMEWORK["codes"]:
            cfw = RC.CASH_FRAMEWORK
            cnav = nav_series
            if nav is not None and nav_date:
                try:
                    extra = pd.Series([float(nav)], index=[pd.Timestamp(nav_date)])
                    cnav = pd.concat([cnav, extra]) if cnav is not None else extra
                    cnav = cnav[~cnav.index.duplicated(keep="last")].sort_index()
                except Exception:
                    pass
            cash_sig = M.cash_yield_signals(
                cnav, repo_rate=(repo_ctx or {}).get("rate"),
                short_window=cfw["carry_short_window"], long_window=cfw["carry_long_window"],
                year_window=cfw["carry_year_window"],
                shock_pct=cfw["credit_shock_daily_pct"],
            )
            if cash_sig.get("sufficient"):
                y_s, y_l, y_y = (cash_sig.get("yield_short_ann"), cash_sig.get("yield_long_ann"),
                                 cash_sig.get("yield_year_ann"))
                rr = cash_sig.get("repo_rate")
                sp = cash_sig.get("carry_spread_bp")
                notes.append(
                    f"现金管理收益（净值口径）：20日年化 {y_s:.2f}%" if y_s is not None else "现金管理收益：20日年化 数据缺失"
                )
                if y_l is not None or y_y is not None:
                    notes.append(
                        "中/长期年化："
                        + (f"60日 {y_l:.2f}%" if y_l is not None else "60日 —")
                        + " / " + (f"250日 {y_y:.2f}%" if y_y is not None else "250日 —")
                    )
                if rr is not None:
                    notes.append(
                        f"机会成本基准 {cfw['repo_name']} {rr:.2f}%"
                        + (f"，20日年化利差 {sp:+.0f}bp" if sp is not None else "")
                    )
                if cash_sig.get("worst_day_pct") is not None:
                    notes.append(
                        f"近250日最差单日净值 {cash_sig['worst_day_pct']:+.2f}%（{cash_sig.get('worst_day_date') or '—'}）"
                        + ("，⚠触发信用/流动性冲击预警" if cash_sig.get("credit_shock") else "，无信用冲击预警")
                    )
                notes.append(
                    f"买点待：折溢价≤+{cfw['premium_buy_max']:.2f}%（有闲置资金/低配时配置）"
                    f" / 折价≤{cfw['discount_arb_min']:+.2f}% 为一级赎回套利窗口；"
                    f"卖点盯：溢价≥+{cfw['premium_trim']:.2f}%（打新资金回流等短期高开）或单日净值跌幅≤{cfw['credit_shock_daily_pct']:+.2f}%；"
                    "折价扩大时避免二级恐慌卖出，等待收敛或一级赎回；新股申购日历未接入，打新窗口需人工复核"
                )
            else:
                notes.append("类现金 ETF 净值序列不足，年化 carry/信用冲击不推断")

        # ---- 替代估值锚（无 PE 分位品种：QDII/港股红利/港股/日经/长债/短融/黄金）----
        anchor = A.evaluate(c, {
            "premium_rate": premium, "div_yield": div_yield,
            "cn30y": cn30y_ctx, "gold": gold,
            "premium_q20_1y": premium_q20_1y, "premium_rank_1y": premium_rank_1y,
            "premium_basis": premium_basis, "iopv_est": iopv_est,
            "subscribe_status": subscribe_status, "redeem_status": redeem_status,
            "nav": nav, "nav_ma20": nav_ma20, "nav_ma20_slope_pct": nav_ma20_slope_pct,
            "rsi14": rsi14, "rsi14_rebound": rsi14_rebound,
            "au_date": gold.get("au_date") if isinstance(gold, dict) else None,
            "au_daily_chg_pct": gold.get("au_daily_chg_pct") if isinstance(gold, dict) else None,
            "au_volume_ratio": gold.get("au_volume_ratio") if isinstance(gold, dict) else None,
            "au_stabilized": gold.get("au_stabilized") if isinstance(gold, dict) else None,
            "au_big_drop_volume": gold.get("au_big_drop_volume") if isinstance(gold, dict) else None,
        })

        # ---- ETF 质量门槛（规模 / 20日日均成交额 / 年化跟踪误差）----
        finfo = fund_infos.get(c) or {}
        fund_scale = None
        df_sh = flow_share_data.get(str(c))
        if df_sh is not None and not df_sh.empty and {"date", "shares"} <= set(df_sh.columns) and nav:
            sorted_sh = df_sh.sort_values("date")
            share_vals = pd.to_numeric(sorted_sh["shares"], errors="coerce").dropna()
            if not share_vals.empty:
                # 统一口径：交易所日频份额 × 净值（亿元），比同花顺季度披露更及时
                fund_scale = round(float(share_vals.iloc[-1]) * float(nav) / 1e8, 2)
        if fund_scale is None and finfo.get("share_yi") and nav:
            fund_scale = round(float(finfo["share_yi"]) * nav, 2)
        avg_amount_20d = M.avg_amount_yi(hist)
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
        q = Q.evaluate(fund_scale, avg_amount_20d, tracking_error, te_caliber=RC.TE_CALIBER_PRICE)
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

        # ---- 止损（双条件）：浮亏+低权重 且（估值偏高 或 趋势破位）才清仓；否则降级 P4 观察 ----
        stop_loss, stop_soft = R.stop_verdict(
            pnl_pct if shares else None, cur_w if shares else None, pe_pct, above_ma20, rsi6)
        # ---- 同花顺盘中快照（仅作参考，不覆盖日线决策价）----
        hs = ht_snap_map.get(c) or {}
        ths_snap_price = _num(hs.get("last_price"))
        ths_snap_time = str(hs.get("snapshot_time") or "") or None
        if ths_snap_price is not None:
            snap_date = ths_snap_time[:10] if ths_snap_time else ""
            if snap_date and data_date and snap_date > data_date and price:
                diff_pct = (ths_snap_price / price - 1.0) * 100.0
                extra = ""
                if nav:
                    extra = f"；相对 {nav_date or '最新'} 净值参考溢价 {(ths_snap_price / nav - 1.0) * 100.0:+.2f}%"
                notes.append(
                    f"同花顺盘中快照 {ths_snap_time} 价 {ths_snap_price:.4f}"
                    f"（较行情日收盘 {diff_pct:+.2f}%）{extra}，仅作盘中参考、未参与决策溢价"
                )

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
            "nav_source": nav_source or None,
            "ths_snapshot_price": ths_snap_price,
            "ths_snapshot_time": ths_snap_time,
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
            "fx_code": fx_code, "fx_rate": fx_rate_val, "fx_date": fx_date_val,
            "fx_ret_pct": fx_ret_pct, "index_ret_pct": idx_ret_pct,
            "iopv_est": iopv_est, "iopv_date": iopv_date, "premium_basis": premium_basis,
            "premium_lag": premium_lag, "premium_iopv": premium_iopv,
            "subscribe_status": subscribe_status, "redeem_status": redeem_status,
            "pnl_amount": pnl_amount,
            "pnl_pct": pnl_pct,
            "anchor_name": None, "anchor_value": None, "anchor_judge": None, "anchor_state": None,
            "anchor_priority": None, "anchor_action": None, "anchor_reason": None,
            "fund_scale": fund_scale, "avg_amount_20d": avg_amount_20d, "tracking_error": tracking_error,
            "tracking_difference": tracking_difference,
            "quality_grade": q["quality_grade"], "quality_note": q["quality_note"],
            "fee_rate": fee_rate, "fee_tip": fee_tip, "stop_loss": stop_loss, "stop_soft": stop_soft,
            "grid_up_pct": grid_up_override, "grid_down_pct": grid_down_override,
            "ret_20d": ret20, "ret_60d": ret60, "excess_60d": excess60,
            "above_ma20": int(above_ma20) if above_ma20 is not None else None,
            "pool_type": str(meta.get("pool_type") or "core"),
            "rsi14": rsi14,
            "rsi14_rebound": int(rsi14_rebound) if rsi14_rebound is not None else None,
            "rsi14_prev": rsi14_prev,
            "rsi14_recent_min": rsi14_recent_min,
            "rsi14_fade": rsi14_fade,
            "daily_chg_pct": daily_chg_pct,
            "nav_ma20": nav_ma20,
            "nav_ma20_slope_pct": nav_ma20_slope_pct,
            "ma50": ma50,
            "low_60d": low_60d,
            "nav_low_20d": nav_low_20d,
            "high_120d": high_120d,
            "flow_date": flow_sig.get("flow_date") if flow_sig else None,
            "share_latest": flow_sig.get("share_latest") if flow_sig else None,
            "flow_1d_wan": flow_sig.get("flow_1d_wan") if flow_sig else None,
            "flow_5d_wan": flow_sig.get("flow_5d_wan") if flow_sig else None,
            "flow_20d_wan": flow_sig.get("flow_20d_wan") if flow_sig else None,
            "share_ytd_chg_pct": flow_sig.get("share_ytd_chg_pct") if flow_sig else None,
            "flow_eased": ((int(bool(flow_sig["flow_eased"]))) if flow_sig.get("flow_eased") is not None
                           else None) if flow_sig else None,
            "flow_accel": ((int(bool(flow_sig["flow_accel"]))) if flow_sig.get("flow_accel") is not None
                           else None) if flow_sig else None,
            "flow_outflow_streak": flow_sig.get("outflow_streak_days") if flow_sig else None,
            "flow_prev5_wan": flow_sig.get("flow_prev5_wan") if flow_sig else None,
            "flow_inflow_streak": flow_sig.get("inflow_streak_days") if flow_sig else None,
            "main_flow_date": main_sig.get("flow_date") if main_sig else None,
            "main_flow_1d_wan": main_sig.get("flow_1d_wan") if main_sig else None,
            "main_flow_5d_wan": main_sig.get("flow_5d_wan") if main_sig else None,
            "main_flow_prev5_wan": main_sig.get("flow_prev5_wan") if main_sig else None,
            "main_flow_10d_wan": main_sig.get("flow_10d_wan") if main_sig else None,
            "main_flow_inflow_streak": main_sig.get("inflow_streak_days") if main_sig else None,
            "prior_low_20d": prior_low_20d,
            "volume_ratio_20d": volume_ratio_20d,
            "au_date": gold.get("au_date") if isinstance(gold, dict) else None,
            "au_daily_chg_pct": gold.get("au_daily_chg_pct") if isinstance(gold, dict) else None,
            "au_stabilized": (int(bool(gold["au_stabilized"])) if gold.get("au_stabilized") is not None else None)
            if isinstance(gold, dict) else None,
            "au_big_drop_volume": (int(bool(gold["au_big_drop_volume"]))
                                   if gold.get("au_big_drop_volume") is not None else None)
            if isinstance(gold, dict) else None,
            "premium_q20_1y": premium_q20_1y,
            "premium_rank_1y": premium_rank_1y,
            "cash_yield_short_ann": cash_sig.get("yield_short_ann") if cash_sig else None,
            "cash_yield_long_ann": cash_sig.get("yield_long_ann") if cash_sig else None,
            "cash_yield_year_ann": cash_sig.get("yield_year_ann") if cash_sig else None,
            "cash_repo_rate": cash_sig.get("repo_rate") if cash_sig else None,
            "cash_repo_spread_bp": cash_sig.get("carry_spread_bp") if cash_sig else None,
            "cash_worst_day_pct": cash_sig.get("worst_day_pct") if cash_sig else None,
            "cash_worst_day_date": cash_sig.get("worst_day_date") if cash_sig else None,
            "cash_credit_shock": ((int(bool(cash_sig["credit_shock"])))
                                  if cash_sig.get("credit_shock") is not None else None) if cash_sig else None,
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
            if row.get("anchor_reason") and flags["is_qdii"] and nav_date:
                row["anchor_reason"] = f"{row['anchor_reason']}；净值日期 {nav_date}"
            # 不再用 anchor_tag 覆盖 status_tag：status_tag 保留 classify() 的估值状态语义
            #（缺失要能被「数据缺失」统计到），锚状态由 anchor_state / anchor_judge 单独表达
            row["tags"] = [t for t in row["tags"] if t != anchor.get("anchor_tag")]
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

    # 快照日期 = 本次刷新日（与行情日解耦）：行情未更新时也允许按刷新日留存历史，
    # 便于「上周 vs 本周」对比；行情最新交易日单独记在 data_date 列与 config.market_data_date
    market_data_date = max([r["data_date"] for r in rows if r["data_date"]],
                           default=datetime.now().strftime("%Y-%m-%d"))
    snapshot_date = refreshed_on or datetime.now().strftime("%Y-%m-%d")
    diag["date"] = snapshot_date

    # 卫星轮动参考（独立 P7 分支）：卫星池未持仓候选 + 持仓 pool_type=satellite
    try:
        sat_candidates = _build_satellite_candidates(ds, sat_pool_codes, list_map, bench_close, set(codes))
        satellite_result = SAT.evaluate(diag, sat_candidates, total_assets or 0.0,
                                        sat_pool_codes, cash=cash or 0.0)
    except Exception as e:  # noqa: BLE001
        ds.warnings.append(f"卫星轮动计算降级：{e}")
        satellite_result = SAT.evaluate(diag, pd.DataFrame(), total_assets or 0.0,
                                        sat_pool_codes, cash=cash or 0.0)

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
    # 口径对账：快照日期（本次刷新日） vs 行情日期（最近交易日收盘）
    S.set_config("snapshot_date", snapshot_date)
    S.set_config("market_data_date", market_data_date)

    return RefreshResult(
        diag=diag, signals=signals, warnings=list(ds.warnings), snapshot_date=snapshot_date,
        total_assets=total_assets or 0.0, cash=cash or 0.0, data_date=market_data_date,
        rebalance_window=rebalance_window, market_state=market_state,
    )
