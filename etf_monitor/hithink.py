"""同花顺金融数据服务（hithink-finance）REST 可选增强数据源。

契约：Base URL https://fuyao.aicubes.cn，Header ``X-api-key``。
凭据发现顺序：环境变量 HITHINK_FINANCE_API_KEY -> %APPDATA%/hithink-finance/credentials.env
-> ~/.config/hithink-finance/credentials.env。无凭据时静默禁用，不发任何网络请求。

能力边界（实测 2026-12-28）：
- 提供：场内基金行情快照（成交价/成交额/换手率/毫秒时间戳）、官方单位净值及净值日期、
  基金规模/费率、QDII 额度列表。
- 不提供：交易所实时 IOPV、盘口五档、盘中汇率、海外指数行情。
  因此本模块只作为 akshare 主链路的增强与交叉校验，不替代 IOPV 估算模型。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

from . import config as C

BASE_URL = "https://fuyao.aicubes.cn"
_CST = timezone(timedelta(hours=8))


def _read_credentials_file(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip().upper() == "HITHINK_FINANCE_API_KEY":
                    v = v.strip().strip('"').strip("'")
                    if v:
                        return v
    except OSError:
        pass
    return None


def discover_api_key() -> str | None:
    """按优先级发现 API Key；返回 None 表示未配置。"""
    env = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    if env:
        return env
    candidates = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(os.path.join(appdata, "hithink-finance", "credentials.env"))
    candidates.append(os.path.expanduser("~/.config/hithink-finance/credentials.env"))
    for p in candidates:
        key = _read_credentials_file(p)
        if key:
            return key
    return None


def thscode(code: str) -> str:
    """6 位 ETF 代码 -> 同花顺完整代码（5/6 开头为上交所，其余深交所）。"""
    c = str(code).zfill(6)
    return c + (".SH" if c.startswith(("5", "6")) else ".SZ")


def _ms_to_str(ms) -> str | None:
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=_CST).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return None


def _ms_to_date(ms) -> str | None:
    s = _ms_to_str(ms)
    return s[:10] if s else None


class HithinkClient:
    """带短缓存与降级处理的轻量 REST 客户端。"""

    def __init__(self, api_key: str | None = None, timeout: float = 8.0):
        self.api_key = api_key if api_key is not None else discover_api_key()
        self.timeout = timeout
        self.warnings: list[str] = []
        self._cache_dir = C.CACHE_DIR

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _warn(self, msg: str) -> None:
        # 绝不把 api_key 写入日志或警告
        if msg not in self.warnings:
            self.warnings.append(msg)

    def _cache_path(self, name: str):
        return self._cache_dir / f"hithink_{name}.json"

    def _load_cache(self, name: str, ttl_hours: float):
        p = self._cache_path(name)
        try:
            if not p.exists() or (time.time() - p.stat().st_mtime) > ttl_hours * 3600:
                return None
            with open(p, encoding="utf-8") as f:
                return json.load(f).get("data")
        except (OSError, ValueError):
            return None

    def _save_cache(self, name: str, data) -> None:
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            with open(self._cache_path(name), "w", encoding="utf-8") as f:
                json.dump({"fetched_at": time.time(), "data": data}, f, ensure_ascii=False)
        except OSError:
            pass

    def _get(self, path: str, params: dict, cache_name: str | None = None,
             ttl_hours: float = 1.0, stale_fallback: bool = True):
        """返回 data 字段；失败返回 None（限流/无权限不重试，网络与 5xx 有界重试）。"""
        if not self.enabled:
            return None
        if cache_name:
            hit = self._load_cache(cache_name, ttl_hours)
            if hit is not None:
                return hit

        last = None
        for attempt in range(2):
            try:
                r = requests.get(
                    BASE_URL + path, params=params,
                    headers={"X-api-key": self.api_key}, timeout=self.timeout,
                )
                if r.status_code == 429:
                    msg = ""
                    try:
                        msg = str(r.json().get("message") or "")
                    except ValueError:
                        pass
                    self._warn(f"同花顺接口限流（{path}）：{msg or '请降低频率'}，本轮不重试")
                    return None
                if 500 <= r.status_code < 600:
                    last = RuntimeError(f"HTTP {r.status_code}")
                    if attempt == 0:
                        time.sleep(0.5)
                        continue
                    break
                j = r.json()
                if j.get("code") != 0:
                    self._warn(f"同花顺接口 {path} 返回错误 code={j.get('code')}: {j.get('message')}")
                    return None
                data = j.get("data")
                if cache_name:
                    self._save_cache(cache_name, data)
                return data
            except (requests.RequestException, ValueError) as e:
                last = e
                if attempt == 0:
                    time.sleep(0.5)
        self._warn(f"同花顺接口 {path} 请求失败：{type(last).__name__}")
        if cache_name and stale_fallback:
            stale = self._load_cache(cache_name, ttl_hours=24 * 30)
            if stale is not None:
                self._warn(f"同花顺接口 {path} 使用本地旧缓存")
                return stale
        return None

    @staticmethod
    def _chunks(items: list[str], size: int):
        items = list(dict.fromkeys(str(c).zfill(6) for c in items if c))
        for i in range(0, len(items), size):
            yield items[i:i + size]

    def snapshot(self, codes: list[str]) -> list[dict]:
        """场内基金实时行情快照（最多 100 个/批）。"""
        out: list[dict] = []
        for chunk in self._chunks(codes, 100):
            data = self._get(
                "/api/fund/market/snapshot",
                {"thscode": ",".join(thscode(c) for c in chunk)},
                cache_name=f"market_snapshot_{'_'.join(chunk)}", ttl_hours=0.2,
            )
            if not data:
                continue
            ts = _ms_to_str(data.get("timestamp"))
            for it in (data.get("item") or []):
                tk = str(it.get("ticker") or "")
                if not tk:
                    continue
                out.append({
                    "code": tk.zfill(6),
                    "last_price": it.get("last_price"),
                    "prev_price": it.get("prev_price"),
                    "open_price": it.get("open_price"),
                    "high_price": it.get("high_price"),
                    "low_price": it.get("low_price"),
                    "volume": it.get("volume"),
                    "turnover": it.get("turnover"),
                    "turnover_ratio_pct": it.get("turnover_ratio_pct"),
                    "snapshot_time": ts,
                })
        return out

    def nav_snapshot(self, codes: list[str]) -> list[dict]:
        """官方最新单位净值快照（最多 20 个/批；实测含 nav_date / chg_pct）。"""
        out: list[dict] = []
        for chunk in self._chunks(codes, 20):
            data = self._get(
                "/api/fund/performance/nav-snapshot",
                {"thscodes": ",".join(thscode(c) for c in chunk)},
                cache_name=f"nav_snapshot_{'_'.join(chunk)}", ttl_hours=2.0,
            )
            if not data:
                continue
            for it in (data.get("item") or []):
                sc = str(it.get("thscode") or "")
                if not sc or "." not in sc:
                    continue
                out.append({
                    "code": sc.split(".")[0].zfill(6),
                    "nav": it.get("unit_nav"),
                    "adj_nav": it.get("adj_nav"),
                    "nav_date": _ms_to_date(it.get("nav_date")),
                    "chg_pct": it.get("chg_pct"),
                })
        return out

    def nav_history(self, code: str, range_: str = "year") -> pd.DataFrame | None:
        """官方单位净值历史（date / nav）。"""
        data = self._get(
            "/api/fund/performance/nav",
            {"thscode": thscode(code), "range": range_, "nav_type": "unit"},
            cache_name=f"nav_hist_{code}_{range_}", ttl_hours=12.0,
        )
        if not data or not data.get("item"):
            return None
        df = pd.DataFrame({
            "date": pd.to_datetime([_ms_to_date(it.get("nav_date")) for it in data["item"]]),
            "nav": pd.to_numeric([it.get("unit_nav") for it in data["item"]], errors="coerce"),
        }).dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
        return df if not df.empty else None

    def profile(self, code: str) -> dict | None:
        """基金基本资料（规模/管理人/费率）。"""
        data = self._get(
            "/api/fund/profile/detail", {"thscode": thscode(code)},
            cache_name=f"profile_{code}", ttl_hours=24.0,
        )
        if not data or not data.get("item"):
            return None
        it = data["item"][0]
        rates = it.get("rate_info") or []
        mgmt_fee = next((r.get("standard_rate") for r in rates if r.get("rate_type") == "management"), None)
        return {
            "code": str(code).zfill(6),
            "fund_name": it.get("fund_name"),
            "fund_scale": it.get("fund_scale"),
            "mgmt_name": it.get("mgmt_name"),
            "manager_name": it.get("manager_name"),
            "mgmt_fee": mgmt_fee,
        }

    def quota_list(self, tabs: list[str] | None = None) -> list[dict]:
        """QDII 额度线索（主要为场外 QDII 基金）。"""
        import json as _json

        data = self._get(
            "/api/fund/quota/list", {"tab": _json.dumps(tabs or ["remen"])},
            cache_name="quota_list", ttl_hours=6.0,
        )
        if not data:
            return []
        out = []
        for grp in data:
            for sub in grp.get("sub_tab") or []:
                for it in sub.get("fund_list") or []:
                    out.append({
                        "thscode": it.get("thscode"),
                        "fund_name": it.get("fund_name"),
                        "quota": it.get("quota"),
                        "year": it.get("year"),
                    })
        return out
