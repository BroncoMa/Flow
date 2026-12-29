"""数据适配器：AKShare 为主，本地 Parquet 缓存兜底。

原则（PRD §7）：
- 每次刷新先拿新数据，成功才覆盖缓存；失败保留旧缓存并在页面上提示“数据时间”。
- 接口失败重试 2 次（间隔 2s / 4s），仍失败则降级缓存；缓存也没有则返回 None，由上层标记“数据缺失”。
- 不编造任何数值。
"""

from __future__ import annotations

import re
import threading
import time
from datetime import date, datetime, timedelta

import pandas as pd

from . import config as C
from . import metrics as M
from . import rules_config as RC
from .hithink import HithinkClient
from .storage import read_cache, write_cache

try:  # akshare 在导入时才发起网络请求，放这里便于离线单测
    import akshare as ak
except Exception:  # pragma: no cover
    ak = None


def _retry(fn, label: str, attempts: int = 3, delay: float = 2.0):
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            if i < attempts - 1:
                time.sleep(delay * (i + 1))
    raise RuntimeError(f"{label} 获取失败: {type(last).__name__}: {last}")


def _to_num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.replace(["---", "-", "", "None"], None), errors="coerce")


# 成交量单位统一口径：进入计算前一律为「份」（东财原始单位为「手」）
VOLUME_UNIT = "份"
VOLUME_LOT_TO_SHARE = 100.0


def normalize_volume(df: pd.DataFrame, source: str) -> pd.DataFrame:
    """把成交量统一换算为「份」：东财(em) 原始为「手」×100；新浪(sina) 原始即「份」。"""
    out = df.copy()
    if "volume" not in out.columns:
        return out
    v = pd.to_numeric(out["volume"], errors="coerce")
    factor = VOLUME_LOT_TO_SHARE if source == "em" else 1.0
    out["volume"] = v * factor
    return out


def etf_symbol(code: str) -> str:
    """东财/新浪 ETF 代码前缀：5/6 开头为上交所，其余深交所。"""
    return ("sh" if code.startswith(("5", "6")) else "sz") + code


class DataSource:
    def __init__(self):
        self.warnings: list[str] = []
        self._lock = threading.Lock()
        self.hithink = HithinkClient()

    def _warn(self, msg: str) -> None:
        with self._lock:
            if msg not in self.warnings:
                self.warnings.append(msg)

    def _collect_hithink_warnings(self) -> None:
        for msg in getattr(self.hithink, "warnings", []):
            self._warn(msg)

    # ------------------------------------------------------------------
    # ETF 列表（名称 / 市价 / 单位净值 / 净值日期）
    # ------------------------------------------------------------------
    def fetch_etf_list(self) -> pd.DataFrame | None:
        try:
            raw = _retry(lambda: ak.fund_etf_fund_daily_em(), "ETF 列表")
            df = self._parse_etf_list(raw)
            # 净值兜底：部分 QDII 最新净值未披露（列为空），沿用上一次缓存中的净值与净值日期（保持原日期标注）
            old = read_cache("etf_list")
            if old is not None and not old.empty and "nav" in old.columns:
                old_map = old.dropna(subset=["nav"]).drop_duplicates("code").set_index("code")
                miss = df["nav"].isna()
                if miss.any():
                    for i in df.index[miss]:
                        code = df.at[i, "code"]
                        if code in old_map.index:
                            df.at[i, "nav"] = old_map.at[code, "nav"]
                            df.at[i, "nav_date"] = old_map.at[code, "nav_date"]
            df["fetched_at"] = datetime.now().isoformat(timespec="seconds")
            write_cache(df, "etf_list")
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache("etf_list")
            if cached is not None and not cached.empty:
                self._warn(f"ETF 列表接口失败，使用本地缓存（{cached['fetched_at'].iloc[0]}）：{e}")
                return cached
            self._warn(f"ETF 列表获取失败且无缓存：{e}")
            return None

    @staticmethod
    def _parse_etf_list(raw: pd.DataFrame) -> pd.DataFrame:
        df = raw.copy()
        df["code"] = df["基金代码"].astype(str).str.zfill(6)
        df["name"] = df["基金简称"].astype(str).str.strip()
        df["fund_type"] = df["类型"].astype(str)
        nav_cols = sorted(
            [c for c in df.columns if re.match(r"^\d{4}-\d{2}-\d{2}-单位净值$", str(c))], reverse=True
        )
        df["nav"] = pd.NA
        df["nav_date"] = pd.NA
        for c in nav_cols:
            d = str(c)[:10]
            v = _to_num(df[c])
            mask = df["nav"].isna() & v.notna()
            df.loc[mask, "nav"] = v[mask]
            df.loc[mask, "nav_date"] = d
        df["price"] = _to_num(df["市价"]) if "市价" in df.columns else pd.NA
        return df[["code", "name", "fund_type", "price", "nav", "nav_date"]]

    # ------------------------------------------------------------------
    # ETF 日线（新浪为主，东财兜底）
    # ------------------------------------------------------------------
    def fetch_etf_hist(self, code: str) -> pd.DataFrame | None:
        cache_name = f"etf_hist_{code}"

        def _sina():
            h = ak.fund_etf_hist_sina(symbol=etf_symbol(code))
            h = h.rename(columns={"date": "date"})
            h["date"] = pd.to_datetime(h["date"])
            # 新浪成交量单位为「份」（股），直接沿用
            h = normalize_volume(h, "sina")
            return h[["date", "open", "high", "low", "close", "volume"]]

        def _em():
            end = datetime.now().strftime("%Y%m%d")
            start = (datetime.now() - timedelta(days=365 * 8)).strftime("%Y%m%d")
            h = ak.fund_etf_hist_em(symbol=code, period="daily", start_date=start, end_date=end, adjust="")
            h = h.rename(columns={
                "日期": "date", "开盘": "open", "最高": "high", "最低": "low",
                "收盘": "close", "成交量": "volume",
            })
            h["date"] = pd.to_datetime(h["date"])
            # 东财成交量单位为「手」（1 手 = 100 份），统一换算为「份」再做成交额计算
            h = normalize_volume(h, "em")
            return h[["date", "open", "high", "low", "close", "volume"]]

        for fn, label in ((_sina, "新浪"), (_em, "东财")):
            try:
                df = fn()
                if df is None or df.empty:
                    raise RuntimeError("返回空数据")
                df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
                write_cache(df, cache_name)
                return df
            except Exception:  # noqa: BLE001
                continue
        cached = read_cache(cache_name)
        if cached is not None and not cached.empty:
            self._warn(f"{code} 行情接口失败，使用本地缓存（{cached['date'].max().date()}）")
            cached["date"] = pd.to_datetime(cached["date"])
            return cached
        self._warn(f"{code} 行情获取失败且无缓存")
        return None

    # ------------------------------------------------------------------
    # 中证指数历史（收盘价 + 滚动市盈率）
    # ------------------------------------------------------------------
    def fetch_index_hist(self, index_code: str) -> pd.DataFrame | None:
        cache_name = f"index_hist_{index_code}"
        try:
            start = (datetime.now() - timedelta(days=365 * 12)).strftime("%Y%m%d")
            end = datetime.now().strftime("%Y%m%d")
            raw = _retry(
                lambda: ak.stock_zh_index_hist_csindex(symbol=index_code, start_date=start, end_date=end),
                f"指数 {index_code} 历史",
            )
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["日期"]),
                "close": pd.to_numeric(raw["收盘"], errors="coerce"),
                "pe_ttm": pd.to_numeric(raw.get("滚动市盈率"), errors="coerce") if "滚动市盈率" in raw.columns else None,
            })
            df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"指数 {index_code} 历史接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"指数 {index_code} 历史获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 指数日线（新浪），用于「市场状态」多指数判定（sh000001 / sh000300 / sz399006 等）
    # ------------------------------------------------------------------
    def fetch_index_daily(self, symbol: str, cache_name: str | None = None) -> pd.DataFrame | None:
        name = cache_name or f"index_daily_{symbol}"
        try:
            raw = _retry(lambda: ak.stock_zh_index_daily(symbol=symbol), f"指数日线 {symbol}")
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["date"]),
                "open": pd.to_numeric(raw["open"], errors="coerce"),
                "high": pd.to_numeric(raw["high"], errors="coerce"),
                "low": pd.to_numeric(raw["low"], errors="coerce"),
                "close": pd.to_numeric(raw["close"], errors="coerce"),
            }).dropna(subset=["close"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(name)
            if cached is not None and not cached.empty:
                self._warn(f"指数日线 {symbol} 接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"指数日线 {symbol} 获取失败且无缓存：{e}")
            return None

    def fetch_sse_index_hist(self) -> pd.DataFrame | None:
        """上证指数日线（保留原入口，内部走通用指数日线）。"""
        return self.fetch_index_daily("sh000001", cache_name="sse_index_000001")

    # ------------------------------------------------------------------
    # 中证指数最新估值（PE / 股息率）
    # ------------------------------------------------------------------
    def fetch_index_value(self, index_code: str) -> dict | None:
        cache_name = f"index_value_{index_code}"
        try:
            raw = _retry(lambda: ak.stock_zh_index_value_csindex(symbol=index_code), f"指数 {index_code} 估值")
            raw = raw.copy()
            raw["日期"] = pd.to_datetime(raw["日期"])
            row = raw.sort_values("日期").iloc[-1]
            data = {
                "index_code": index_code,
                "index_name": str(row.get("指数中文简称", "")),
                "date": row["日期"].strftime("%Y-%m-%d"),
                "pe1": _safe_float(row.get("市盈率1")),
                "pe2": _safe_float(row.get("市盈率2")),
                "div1": _safe_float(row.get("股息率1")),
                "div2": _safe_float(row.get("股息率2")),
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
            }
            write_cache(pd.DataFrame([data]), cache_name)
            return data
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"指数 {index_code} 估值接口失败，使用本地缓存（{cached['date'].iloc[0]}）：{e}")
                return cached.iloc[0].to_dict()
            self._warn(f"指数 {index_code} 估值获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 乐咕乐股指数 PE / PB（月度历史，用于 PB 分位与代理指数）
    #
    # 注意：akshare 的 stock_index_pe_lg / stock_index_pb_lg 依赖 py_mini_racer(V8) 生成
    # token，在多线程/部分环境下会导致进程崩溃；这里改为纯 Python 计算 token
    # （token = md5(当日日期)），直接请求同一接口，逻辑与 akshare 一致。
    # ------------------------------------------------------------------
    _LEGU_CODES = {
        "上证50": "000016.SH", "沪深300": "000300.SH", "上证380": "000009.SH",
        "创业板50": "399673.SZ", "中证500": "000905.SH", "上证180": "000010.SH",
        "深证红利": "399324.SZ", "深证100": "399330.SZ", "中证1000": "000852.SH",
        "上证红利": "000015.SH", "中证100": "000903.SH", "中证800": "000906.SH",
    }

    def fetch_legu(self, symbol: str, kind: str) -> pd.DataFrame | None:
        cache_name = f"legu_{kind}_{symbol}"

        def _call():
            import hashlib

            import requests
            from akshare.stock_feature.stock_a_indicator import get_cookie_csrf

            index_code = self._LEGU_CODES[symbol]
            token = hashlib.md5(datetime.now().date().isoformat().encode()).hexdigest().lower()
            if kind == "pe":
                url = "https://legulegu.com/api/stockdata/index-basic-pe"
                page = "https://legulegu.com/stockdata/sz50-ttm-lyr"
                col = "ttmPe"  # 原始 JSON 字段：滚动市盈率
            else:
                url = "https://legulegu.com/api/stockdata/index-basic-pb"
                page = "https://legulegu.com/stockdata/sz50-pb"
                col = "addPb"  # 原始 JSON 字段：加权市净率（对应 akshare 的“市净率”）
            r = requests.get(
                url, params={"token": token, "indexCode": index_code}, timeout=30,
                **get_cookie_csrf(url=page),
            )
            data = (r.json() or {}).get("data") or []
            if not data:
                raise RuntimeError("返回空数据")
            raw = pd.DataFrame(data)
            raw["date"] = pd.to_datetime(raw["date"], utc=True).dt.tz_convert("Asia/Shanghai").dt.date
            return pd.DataFrame({
                "date": pd.to_datetime(raw["date"]),
                "value": pd.to_numeric(raw[col], errors="coerce"),
            })

        try:
            df = _retry(_call, f"乐咕 {symbol} {kind.upper()}")
            df = df.dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"乐咕 {symbol} {kind.upper()} 接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"乐咕 {symbol} {kind.upper()} 获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 国债收益率历史（中债 10Y / 30Y + 美债 10Y），用于 ERP 与 30 年国债替代锚
    # ------------------------------------------------------------------
    def fetch_bond_history(self) -> pd.DataFrame | None:
        cache_name = "bond_yield_v2"
        try:
            start = (datetime.now() - timedelta(days=365 * 12)).strftime("%Y%m%d")
            raw = _retry(lambda: ak.bond_zh_us_rate(start_date=start), "国债收益率")
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["日期"]),
                "cn10y": pd.to_numeric(raw.get("中国国债收益率10年"), errors="coerce"),
                "cn30y": pd.to_numeric(raw.get("中国国债收益率30年"), errors="coerce") if "中国国债收益率30年" in raw.columns else None,
                "us10y": pd.to_numeric(raw.get("美国国债收益率10年"), errors="coerce") if "美国国债收益率10年" in raw.columns else None,
            }).dropna(subset=["cn10y"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"国债收益率接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"国债收益率获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 银行间质押式回购利率（类现金 ETF 的机会成本基准，FDR007 为主）
    # ------------------------------------------------------------------
    def fetch_repo_rates(self) -> pd.DataFrame | None:
        cache_name = "repo_rates"
        cols = ["FR001", "FR007", "FR014", "FDR001", "FDR007", "FDR014"]
        try:
            start = (datetime.now() - timedelta(days=180)).strftime("%Y%m%d")
            end = datetime.now().strftime("%Y%m%d")
            raw = _retry(lambda: ak.repo_rate_hist(start_date=start, end_date=end), "质押式回购利率")
            df = pd.DataFrame({"date": pd.to_datetime(raw["date"])})
            for col in cols:
                if col in raw.columns:
                    df[col] = pd.to_numeric(raw[col], errors="coerce")
            df = df.dropna(subset=["date"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty or "FDR007" not in df.columns:
                raise RuntimeError("返回空数据或缺少 FDR007")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"质押式回购利率接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"质押式回购利率获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 黄金数据：COMEX GC（美元/盎司，3年分位主锚）+ 上期所 AU0 主力连续（元/克，贴近上海金 Au99.99，含成交量）
    # ------------------------------------------------------------------
    def fetch_gold(self) -> dict | None:
        cache_name = "gold_gc"
        try:
            raw = _retry(lambda: ak.futures_foreign_hist(symbol="GC"), "COMEX 黄金")
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["date"]),
                "close": pd.to_numeric(raw["close"], errors="coerce"),
            }).dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"COMEX 黄金接口失败，使用本地缓存：{e}")
                df = cached.copy()
                df["date"] = pd.to_datetime(df["date"])
            else:
                self._warn(f"COMEX 黄金获取失败且无缓存：{e}")
                return None
        last = df.iloc[-1]
        pct3 = None
        try:
            pct3 = M.window_percentile(df.set_index("date")["close"].astype(float), 3)
        except Exception:
            pct3 = None
        out = {
            "price": float(last["close"]),
            "date": last["date"].strftime("%Y-%m-%d"),
            "pct_3y": pct3,
            "signal_source": "COMEX_GC（降级：无成交量）",
        }
        # 上期所黄金主力连续 AU0：与上海金 Au99.99 高度同步，且提供成交量确认
        au_cache = "gold_au0"
        au_df = None
        try:
            raw_au = _retry(lambda: ak.futures_zh_daily_sina(symbol="AU0"), "上期所黄金AU0", attempts=2, delay=1.0)
            au_df = pd.DataFrame({
                "date": pd.to_datetime(raw_au["date"]),
                "open": pd.to_numeric(raw_au["open"], errors="coerce"),
                "high": pd.to_numeric(raw_au["high"], errors="coerce"),
                "low": pd.to_numeric(raw_au["low"], errors="coerce"),
                "close": pd.to_numeric(raw_au["close"], errors="coerce"),
                "volume": pd.to_numeric(raw_au["volume"], errors="coerce"),
            }).dropna(subset=["date", "close"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if au_df.empty:
                raise RuntimeError("返回空数据")
            write_cache(au_df, au_cache)
            out["signal_source"] = "AU0（上期所黄金主力连续，贴近上海金Au99.99）"
        except Exception as e:  # noqa: BLE001
            cached_au = read_cache(au_cache)
            if cached_au is not None and not cached_au.empty:
                self._warn(f"上期所黄金AU0接口失败，使用本地缓存：{e}")
                au_df = cached_au.copy()
                au_df["date"] = pd.to_datetime(au_df["date"])
                out["signal_source"] = "AU0（本地缓存）"
            else:
                self._warn(f"上期所黄金AU0获取失败，企稳/放量信号降级用COMEX GC：{e}")
                au_df = df.copy()
                au_df["open"] = au_df["close"]
                au_df["volume"] = 0.0
        sig = M.gold_stabilize_signal(au_df)
        out.update({
            "au_series": au_df,
            "au_date": sig["date"],
            "au_price": sig["close"],
            "au_daily_chg_pct": sig["daily_chg_pct"],
            "au_volume_ratio": sig["volume_ratio"],
            "au_no_new_low_3d": sig["no_new_low"],
            "au_bullish_confirm": sig["bullish_confirm"],
            "au_stabilized": sig["stabilized"],
            "au_big_drop": sig["big_drop"],
            "au_big_drop_volume": sig["big_drop_volume"],
            "au_sufficient": sig["sufficient"],
        })
        return out

    # ------------------------------------------------------------------
    # ETF 净值历史（单位净值/日增长率），用于跟踪误差；12 小时缓存
    # ------------------------------------------------------------------
    def fetch_etf_nav_hist(self, code: str) -> pd.DataFrame | None:
        cache_name = f"nav_hist_{code}"
        path = C.CACHE_DIR / f"{cache_name}.parquet"
        try:
            if path.exists() and (time.time() - path.stat().st_mtime) < 12 * 3600:
                cached = read_cache(cache_name)
                if cached is not None and not cached.empty:
                    cached["date"] = pd.to_datetime(cached["date"])
                    return cached
        except Exception:
            pass
        try:
            end = datetime.now().strftime("%Y%m%d")
            start = (datetime.now() - timedelta(days=365 * 3)).strftime("%Y%m%d")
            raw = _retry(lambda: ak.fund_etf_fund_info_em(fund=code, start_date=start, end_date=end),
                         f"净值历史 {code}", attempts=2, delay=1.5)
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["净值日期"]),
                "nav": pd.to_numeric(raw["单位净值"], errors="coerce"),
                "growth": pd.to_numeric(raw["日增长率"], errors="coerce") / 100.0,
            }).dropna(subset=["date"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"{code} 净值历史接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"{code} 净值历史获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 基金费率信息（同花顺基金页；份额规模为季度滞后披露，仅作日频份额缺失时的兜底）
    # ------------------------------------------------------------------
    def fetch_fund_info_ths(self, code: str) -> dict | None:
        cache_name = f"fund_info_ths_{code}"

        def _call():
            raw = ak.fund_info_ths(symbol=code)
            kv = dict(zip(raw["字段"].astype(str), raw["值"].astype(str)))
            share_txt = kv.get("份额规模", "")
            m = re.search(r"([\d.]+)\s*亿份(?:（([\d-]+)）)?", share_txt)
            share_yi = float(m.group(1)) if m else None
            share_date = m.group(2) if m and m.group(2) else ""
            return {
                "code": code, "share_yi": share_yi, "share_date": share_date,
                "mgmt_fee": kv.get("管理费", ""), "cust_fee": kv.get("托管费", ""),
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
            }

        try:
            info = _retry(_call, f"基金费率信息 {code}", attempts=3, delay=1.0)
            write_cache(pd.DataFrame([info]), cache_name)
            return info
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"{code} 费率信息接口失败，使用本地缓存（份额规模已由交易所日频口径提供）：{e}")
                return cached.iloc[0].to_dict()
            self._warn(f"{code} 费率信息获取失败（份额规模已由交易所日频口径提供）：{e}")
            return None

    # ------------------------------------------------------------------
    # 上交所 ETF 日频份额（真实申赎口径，用于资金流与规模修正）
    # ------------------------------------------------------------------
    def fetch_sse_etf_shares(self, code: str, lookback_days: int = 25) -> pd.DataFrame | None:
        """抓取上交所 ETF 逐日基金份额（ak.fund_etf_scale_sse），增量补缓存。

        返回 DataFrame: date(datetime64), shares(float, 份)，按日期升序。
        接口失败且有缓存时降级缓存并告警；无缓存返回 None（不推断）。
        """
        cache_name = f"sse_shares_{code}"
        cached = read_cache(cache_name)
        if cached is not None and not cached.empty and {"date", "shares"} <= set(cached.columns):
            cached["date"] = pd.to_datetime(cached["date"])
            cached["shares"] = pd.to_numeric(cached["shares"], errors="coerce")
            cached = cached.dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
        else:
            cached = pd.DataFrame({
                "date": pd.Series(dtype="datetime64[ns]"),
                "shares": pd.Series(dtype="float64"),
            })

        have = set(cached["date"].dt.strftime("%Y%m%d"))
        today = datetime.now().date()
        ytd_base = f"{today.year - 1}1231"
        need_ytd = ytd_base not in have
        # 6 小时内已抓够且年内基准齐全则直接用缓存（份额按日披露，避免同日重复请求约 25 次）
        try:
            cpath = C.CACHE_DIR / f"{cache_name}.parquet"
            if (not need_ytd and len(cached) >= lookback_days and cpath.exists()
                    and (time.time() - cpath.stat().st_mtime) < 6 * 3600):
                return cached
        except Exception:  # noqa: BLE001
            pass
        wanted: list[str] = []
        d = today - timedelta(days=1)  # 当日份额通常盘后/次日披露，从昨日回溯
        while d >= today - timedelta(days=lookback_days * 2 + 25):
            if d.weekday() < 5 and d.strftime("%Y%m%d") not in have:
                wanted.append(d.strftime("%Y%m%d"))
            d -= timedelta(days=1)
        targets = ([ytd_base] if need_ytd else []) + wanted

        got: list[dict] = []
        failed = 0
        recent_got = 0
        for ds in targets:
            if ds != ytd_base and recent_got >= lookback_days:
                break
            try:
                raw = ak.fund_etf_scale_sse(date=ds)
                hit = raw[raw["基金代码"].astype(str).str.zfill(6) == str(code).zfill(6)]
                if hit.empty:
                    continue
                sh = pd.to_numeric(hit["基金份额"], errors="coerce").dropna()
                if sh.empty:
                    continue
                got.append({"date": pd.to_datetime(ds), "shares": float(sh.iloc[-1])})
                if ds != ytd_base:
                    recent_got += 1
            except Exception:  # noqa: BLE001
                failed += 1
        if got:
            merged = pd.concat([cached, pd.DataFrame(got)], ignore_index=True)
            merged = merged.dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
            write_cache(merged, cache_name)
            if failed:
                self._warn(f"{code} 上交所份额有 {failed} 天获取失败，已用已有数据")
            return merged
        if not cached.empty:
            self._warn(f"{code} 上交所份额接口失败，使用本地缓存")
            return cached
        self._warn(f"{code} 上交所份额获取失败且无缓存")
        return None

    def fetch_szse_etf_shares(self, code: str, lookback_days: int = 25) -> pd.DataFrame | None:
        """抓取深交所 ETF 逐日基金份额（ak.fund_scale_daily_szse，日频规模披露）。

        深交所接口单次返回全市场 xlsx，行数过多会被截断（约 6.5 万行），故按 ≤30 天窗口
        分段请求；同时补一次上年末窗口作为「年内份额变化」基准。
        返回 DataFrame: date(datetime64), shares(float, 份)，按日期升序。
        接口失败且有缓存时降级缓存并告警；无缓存返回 None（不推断）。
        """
        cache_name = f"szse_shares_{code}"
        cached = read_cache(cache_name)
        if cached is not None and not cached.empty and {"date", "shares"} <= set(cached.columns):
            cached["date"] = pd.to_datetime(cached["date"])
            cached["shares"] = pd.to_numeric(cached["shares"], errors="coerce")
            cached = cached.dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
        else:
            cached = pd.DataFrame({
                "date": pd.Series(dtype="datetime64[ns]"),
                "shares": pd.Series(dtype="float64"),
            })

        today = datetime.now().date()
        need_ytd = cached.empty or not (cached["date"].dt.year == today.year - 1).any()
        recent_cut = today - timedelta(days=lookback_days * 2 + 10)
        covered = int((cached["date"].dt.date >= recent_cut).sum()) if not cached.empty else 0
        # 6 小时内已抓够且含上年末基准则直接用缓存
        try:
            cpath = C.CACHE_DIR / f"{cache_name}.parquet"
            if (not need_ytd and covered >= lookback_days and cpath.exists()
                    and (time.time() - cpath.stat().st_mtime) < 6 * 3600):
                return cached
        except Exception:  # noqa: BLE001
            pass

        def _fetch_window(ws: date, we: date) -> list[dict]:
            raw = ak.fund_scale_daily_szse(
                start_date=ws.strftime("%Y%m%d"), end_date=we.strftime("%Y%m%d"), symbol="ETF"
            )
            if raw is None or raw.empty or "基金代码" not in raw.columns:
                return []
            hit = raw[raw["基金代码"].astype(str).str.zfill(6) == str(code).zfill(6)]
            if hit.empty:
                return []
            rows: list[dict] = []
            for _, rr in hit.iterrows():
                dt = pd.to_datetime(rr.get("日期"), errors="coerce")
                sh = pd.to_numeric(rr.get("基金份额"), errors="coerce")
                if pd.isna(dt) or pd.isna(sh):
                    continue
                rows.append({"date": dt, "shares": float(sh)})
            return rows

        got: list[dict] = []
        failed = 0
        if need_ytd:
            ytd_end = date(today.year - 1, 12, 31)
            try:
                got += _fetch_window(ytd_end - timedelta(days=14), ytd_end)
            except Exception:  # noqa: BLE001
                failed += 1
        start = today - timedelta(days=lookback_days * 2 + 16)
        w_end = today - timedelta(days=1)
        while w_end >= start:
            w_start = max(w_end - timedelta(days=29), start)
            try:
                got += _fetch_window(w_start, w_end)
            except Exception:  # noqa: BLE001
                failed += 1
            w_end = w_start - timedelta(days=1)

        if got:
            merged = pd.concat([cached, pd.DataFrame(got)], ignore_index=True)
            merged = merged.dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
            write_cache(merged, cache_name)
            if failed:
                self._warn(f"{code} 深交所份额有 {failed} 段获取失败，已用已有数据")
            return merged
        if not cached.empty:
            self._warn(f"{code} 深交所份额接口失败，使用本地缓存")
            return cached
        self._warn(f"{code} 深交所份额获取失败且无缓存")
        return None

    # ------------------------------------------------------------------
    # 东财 ETF 逐日主力资金流（订单流口径：超大单+大单净买入；非申赎份额口径）
    # ------------------------------------------------------------------
    def fetch_etf_fund_flow(self, code: str, lookback: int = 40) -> pd.DataFrame | None:
        """抓取东财 ETF 逐日主力资金净流入（ak.stock_individual_fund_flow，单位：元）。

        注意：这是二级市场「主力资金」订单流口径（超大单+大单净买入），与上/深交所
        日频份额推算的「申赎资金流」不是同一口径，不可混用。
        返回 DataFrame: date(datetime64), main_net(float, 元；正=净流入，负=净流出)，按日期升序。
        6 小时缓存；接口失败有缓存则降级缓存并告警，无缓存返回 None（不推断）。
        """
        cache_name = f"etf_fund_flow_{code}"
        path = C.CACHE_DIR / f"{cache_name}.parquet"
        try:
            if path.exists() and (time.time() - path.stat().st_mtime) < 6 * 3600:
                cached = read_cache(cache_name)
                if cached is not None and not cached.empty:
                    cached["date"] = pd.to_datetime(cached["date"])
                    return cached
        except Exception:  # noqa: BLE001
            pass
        market = "sh" if str(code).startswith(("5", "6")) else "sz"
        try:
            raw = _retry(lambda: ak.stock_individual_fund_flow(stock=str(code), market=market),
                         f"ETF 主力资金流 {code}", attempts=2, delay=1.2)
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["日期"], errors="coerce"),
                "main_net": pd.to_numeric(raw["主力净流入-净额"], errors="coerce"),
            }).dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            df = df.tail(max(int(lookback), 20)).reset_index(drop=True)
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"{code} 主力资金流接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"{code} 主力资金流获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 外汇中间价（外管局/中行，单位：每 100 外币兑人民币）；汇率是 QDII/港股通 IOPV 的必要输入
    # ------------------------------------------------------------------
    def fetch_fx_rates(self) -> pd.DataFrame | None:
        cache_name = "fx_boc_safe"
        path = C.CACHE_DIR / f"{cache_name}.parquet"
        try:
            if path.exists() and (time.time() - path.stat().st_mtime) < RC.FX_IOPV["fx_cache_hours"] * 3600:
                cached = read_cache(cache_name)
                if cached is not None and not cached.empty:
                    cached["date"] = pd.to_datetime(cached["date"])
                    return cached
        except Exception:
            pass
        try:
            raw = _retry(lambda: ak.currency_boc_safe(), "外汇中间价", attempts=2, delay=1.0)
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["日期"]),
                "美元": pd.to_numeric(raw["美元"], errors="coerce"),
                "日元": pd.to_numeric(raw["日元"], errors="coerce"),
                "港元": pd.to_numeric(raw["港元"], errors="coerce"),
            }).dropna(subset=["date"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df[["美元", "日元", "港元"]].dropna().empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"外汇中间价接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"外汇中间价获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 全市场 ETF 最新净值与申购/赎回状态（同花顺，QDII 额度线索）
    # ------------------------------------------------------------------
    def fetch_fund_spot_nav(self) -> pd.DataFrame | None:
        cache_name = "fund_spot_nav_ths"
        path = C.CACHE_DIR / f"{cache_name}.parquet"
        try:
            if path.exists() and (time.time() - path.stat().st_mtime) < RC.FX_IOPV["spot_nav_cache_hours"] * 3600:
                cached = read_cache(cache_name)
                if cached is not None and not cached.empty:
                    cached["nav_date"] = pd.to_datetime(cached["nav_date"], errors="coerce")
                    return cached
        except Exception:
            pass
        try:
            raw = _retry(lambda: ak.fund_etf_spot_ths(), "ETF 实时净值", attempts=2, delay=1.0)
            df = pd.DataFrame({
                "code": raw["基金代码"].astype(str).str.zfill(6),
                "nav": pd.to_numeric(raw["当前-单位净值"], errors="coerce"),
                "prev_nav": pd.to_numeric(raw["前一日-单位净值"], errors="coerce"),
                "growth": pd.to_numeric(raw["增长率"], errors="coerce") / 100.0,
                "nav_date": pd.to_datetime(raw["最新-交易日"], errors="coerce"),
                "query_date": pd.to_datetime(raw["查询日期"], errors="coerce"),
                "subscribe_status": raw["申购状态"].astype(str),
                "redeem_status": raw["赎回状态"].astype(str),
            })
            # QDII 当日净值未披露时，当前-单位净值为 NaN，用「最新-单位净值」兜底
            df["nav"] = df["nav"].fillna(pd.to_numeric(raw["最新-单位净值"], errors="coerce"))
            df = df.dropna(subset=["code", "nav"]).drop_duplicates("code").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"ETF 实时净值接口失败，使用本地缓存：{e}")
                cached["nav_date"] = pd.to_datetime(cached["nav_date"], errors="coerce")
                return cached
            self._warn(f"ETF 实时净值获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 海外/港股指数日线（IOPV 实时估算用）
    # ------------------------------------------------------------------
    def fetch_overseas_index_daily(self, symbol: str, source: str) -> pd.DataFrame | None:
        safe = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", "_", str(symbol))
        cache_name = f"overseas_index_{source}_{safe}"
        path = C.CACHE_DIR / f"{cache_name}.parquet"
        try:
            if path.exists() and (time.time() - path.stat().st_mtime) < 12 * 3600:
                cached = read_cache(cache_name)
                if cached is not None and not cached.empty:
                    cached["date"] = pd.to_datetime(cached["date"])
                    return cached
        except Exception:
            pass

        def _call():
            if source == "us_sina":
                raw = ak.index_us_stock_sina(symbol=symbol)
            elif source == "global_sina":
                raw = ak.index_global_hist_sina(symbol=symbol)
            elif source == "hk_sina":
                raw = ak.stock_hk_index_daily_sina(symbol=symbol)
            elif source == "csindex":
                start = (datetime.now() - timedelta(days=365 * 3)).strftime("%Y%m%d")
                end = datetime.now().strftime("%Y%m%d")
                raw = ak.stock_zh_index_hist_csindex(symbol=symbol, start_date=start, end_date=end)
            else:
                raise ValueError(f"未知指数来源: {source}")
            dcol = "日期" if source == "csindex" else "date"
            ccol = "收盘" if source == "csindex" else "close"
            return pd.DataFrame({
                "date": pd.to_datetime(raw[dcol]),
                "close": pd.to_numeric(raw[ccol], errors="coerce"),
            })

        try:
            df = _retry(_call, f"海外指数 {symbol}", attempts=2, delay=1.0)
            df = df.dropna(subset=["date", "close"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"海外指数 {symbol} 接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"海外指数 {symbol} 获取失败且无缓存：{e}")
            return None

    # ------------------------------------------------------------------
    # 同花顺金融数据服务（可选增强：官方净值 + 盘中快照 + 基金规模）
    # 无 API Key 时静默返回 None，不影响 akshare 主链路
    # ------------------------------------------------------------------
    def fetch_hithink_nav_snapshot(self, codes: list[str]) -> pd.DataFrame | None:
        if not self.hithink.enabled:
            return None
        try:
            items = self.hithink.nav_snapshot(codes)
            self._collect_hithink_warnings()
            if not items:
                return None
            df = pd.DataFrame(items)
            df["nav_date"] = pd.to_datetime(df["nav_date"], errors="coerce")
            return df.dropna(subset=["code", "nav"]).drop_duplicates("code").reset_index(drop=True)
        except Exception as e:  # noqa: BLE001
            self._warn(f"同花顺官方净值快照获取失败：{type(e).__name__}: {e}")
            return None

    def fetch_hithink_snapshot(self, codes: list[str]) -> pd.DataFrame | None:
        if not self.hithink.enabled:
            return None
        try:
            items = self.hithink.snapshot(codes)
            self._collect_hithink_warnings()
            if not items:
                return None
            return pd.DataFrame(items).dropna(subset=["code"]).drop_duplicates("code").reset_index(drop=True)
        except Exception as e:  # noqa: BLE001
            self._warn(f"同花顺行情快照获取失败：{type(e).__name__}: {e}")
            return None

    def fetch_hithink_profile(self, code: str) -> dict | None:
        if not self.hithink.enabled:
            return None
        try:
            info = self.hithink.profile(code)
            self._collect_hithink_warnings()
            return info
        except Exception as e:  # noqa: BLE001
            self._warn(f"同花顺基金资料获取失败（{code}）：{type(e).__name__}: {e}")
            return None

    # ------------------------------------------------------------------
    # 与 ETF_SKILL 第 7 章 Tushare 取数代码对齐的适配层
    # 说明：仅做接口映射，全部走本地已有 AKShare 数据源 + 缓存，不引入 tushare 依赖
    #   pro.fund_basic  -> get_etf_list()   （fetch_etf_list：代码/简称/类型/市价/净值）
    #   pro.fund_nav    -> get_etf_nav()    （本地仅有最新单位净值，无历史净值序列）
    #   pro.fund_daily  -> get_etf_daily()  （fetch_etf_hist：日线 OHLCV）
    #   pro.index_daily -> get_index_daily()（fetch_index_hist：指数收盘 + 滚动 PE）
    # ------------------------------------------------------------------
    def get_etf_list(self) -> pd.DataFrame | None:
        return self.fetch_etf_list()

    def get_etf_nav(self, code: str) -> dict | None:
        df = self.fetch_etf_list()
        if df is None or df.empty:
            return None
        sub = df[df["code"] == str(code).zfill(6)]
        if sub.empty:
            return None
        r = sub.iloc[0]
        return {"code": str(code).zfill(6), "nav": r.get("nav"), "nav_date": r.get("nav_date")}

    def get_etf_daily(self, code: str) -> pd.DataFrame | None:
        return self.fetch_etf_hist(code)

    def get_index_daily(self, index_code: str) -> pd.DataFrame | None:
        return self.fetch_index_hist(index_code)


def _safe_float(v):
    try:
        if v is None or pd.isna(v):
            return None
        return float(v)
    except Exception:
        return None
