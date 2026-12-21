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
from datetime import datetime, timedelta

import pandas as pd

from . import config as C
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


def etf_symbol(code: str) -> str:
    """东财/新浪 ETF 代码前缀：5/6 开头为上交所，其余深交所。"""
    return ("sh" if code.startswith(("5", "6")) else "sz") + code


class DataSource:
    def __init__(self):
        self.warnings: list[str] = []
        self._lock = threading.Lock()

    def _warn(self, msg: str) -> None:
        with self._lock:
            if msg not in self.warnings:
                self.warnings.append(msg)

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
    # 上证指数日线（新浪），用于「市场状态」模块（三势战法）
    # ------------------------------------------------------------------
    def fetch_sse_index_hist(self) -> pd.DataFrame | None:
        cache_name = "sse_index_000001"
        try:
            raw = _retry(lambda: ak.stock_zh_index_daily(symbol="sh000001"), "上证指数日线")
            df = pd.DataFrame({
                "date": pd.to_datetime(raw["date"]),
                "open": pd.to_numeric(raw["open"], errors="coerce"),
                "high": pd.to_numeric(raw["high"], errors="coerce"),
                "low": pd.to_numeric(raw["low"], errors="coerce"),
                "close": pd.to_numeric(raw["close"], errors="coerce"),
            }).dropna(subset=["close"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
            if df.empty:
                raise RuntimeError("返回空数据")
            write_cache(df, cache_name)
            return df
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"上证指数日线接口失败，使用本地缓存：{e}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self._warn(f"上证指数日线获取失败且无缓存：{e}")
            return None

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
    # COMEX 黄金期货（美元/盎司），用于金 ETF 替代锚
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
        return {"price": float(last["close"]), "date": last["date"].strftime("%Y-%m-%d")}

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
    # 基金份额规模（同花顺基金页，季度披露；用于 ETF 质量门槛的「规模」）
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
            info = _retry(_call, f"基金信息 {code}", attempts=2, delay=1.0)
            write_cache(pd.DataFrame([info]), cache_name)
            return info
        except Exception as e:  # noqa: BLE001
            cached = read_cache(cache_name)
            if cached is not None and not cached.empty:
                self._warn(f"{code} 基金份额规模接口失败，使用本地缓存：{e}")
                return cached.iloc[0].to_dict()
            self._warn(f"{code} 基金份额规模获取失败：{e}")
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
