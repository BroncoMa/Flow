"""同花顺 REST 增强数据源单测（全离线，不触碰真实凭据与网络）。"""

from __future__ import annotations

import json
import time

import pandas as pd
import pytest

from etf_monitor import datasource as DS
from etf_monitor import hithink as H
from etf_monitor import pipeline as PL
from etf_monitor import storage as S
from tests.test_pipeline_integration import FakeDS, _holdings, _instruments, _refresh


class _Resp:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def _env_key(monkeypatch, tmp_path, key: str | None):
    monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    p = tmp_path / "hithink-finance" / "credentials.env"
    p.parent.mkdir(parents=True, exist_ok=True)
    if key is not None:
        p.write_text(f"HITHINK_FINANCE_API_KEY={key}\n", encoding="utf-8")


def test_discover_api_key_file_then_env(monkeypatch, tmp_path):
    _env_key(monkeypatch, tmp_path, "sk-from-file")
    assert H.discover_api_key() == "sk-from-file"
    monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "sk-from-env")
    assert H.discover_api_key() == "sk-from-env"
    # 密钥不入警告
    c = H.HithinkClient("sk-secret-123")
    c._warn("boom")
    assert "sk-secret-123" not in "".join(c.warnings)


def test_thscode():
    assert H.thscode("159866") == "159866.SZ"
    assert H.thscode("513920") == "513920.SH"
    assert H.thscode("510300") == "510300.SH"


def test_disabled_client_returns_none_without_network(monkeypatch):
    called = []
    monkeypatch.setattr(H.requests, "get", lambda *a, **k: called.append(1))
    c = H.HithinkClient(api_key="")
    assert not c.enabled
    assert c.snapshot(["159866"]) == []
    assert c.nav_snapshot(["159866"]) == []
    assert c.nav_history("159866") is None
    assert c.profile("159866") is None
    assert c.quota_list() == []
    assert not called


def test_snapshot_and_nav_snapshot_parse_and_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(H.C, "CACHE_DIR", tmp_path)
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, params))
        if url.endswith("/api/fund/market/snapshot"):
            return _Resp({"code": 0, "data": {
                "timestamp": 1798440517000,
                "item": [{"thscode": "159866.SZ", "ticker": "159866", "last_price": 1.483,
                          "prev_price": 1.494, "volume": 91253300, "turnover": 135594060,
                          "turnover_ratio_pct": 7.16}],
            }})
        if url.endswith("/api/fund/performance/nav-snapshot"):
            return _Resp({"code": 0, "data": {"item": [
                {"thscode": "159866.SZ", "unit_nav": 1.4662, "adj_nav": 1.4662,
                 "nav_date": 1798128000000, "chg_pct": -0.86},
            ]}})
        raise AssertionError(url)

    monkeypatch.setattr(H.requests, "get", fake_get)
    c = H.HithinkClient(api_key="sk-test")
    snap = c.snapshot(["159866"])
    assert snap[0]["last_price"] == 1.483
    assert snap[0]["snapshot_time"].startswith("2026-12-28")
    nav = c.nav_snapshot(["159866"])
    assert nav == [{"code": "159866", "nav": 1.4662, "adj_nav": 1.4662,
                    "nav_date": "2026-12-25", "chg_pct": -0.86}]
    n_before = len(calls)
    assert c.snapshot(["159866"]) == snap  # 命中缓存
    assert c.nav_snapshot(["159866"]) == nav
    assert len(calls) == n_before


def test_nav_snapshot_batches_over_20(monkeypatch, tmp_path):
    monkeypatch.setattr(H.C, "CACHE_DIR", tmp_path)
    seen = []

    def fake_get(url, params=None, **kw):
        seen.append(params["thscodes"].split(","))
        return _Resp({"code": 0, "data": {"item": []}})

    monkeypatch.setattr(H.requests, "get", fake_get)
    c = H.HithinkClient(api_key="sk-test")
    codes = [f"{150000+i:06d}" for i in range(25)]
    assert c.nav_snapshot(codes) == []
    assert [len(x) for x in seen] == [20, 5]


def test_rate_limit_and_error_envelope_no_retry(monkeypatch, tmp_path):
    monkeypatch.setattr(H.C, "CACHE_DIR", tmp_path)
    calls = []

    def fake_429(url, params=None, **kw):
        calls.append(1)
        return _Resp({"code": 4001, "message": "daily_limited"}, status=429)

    monkeypatch.setattr(H.requests, "get", fake_429)
    c = H.HithinkClient(api_key="sk-test")
    assert c.snapshot(["159866"]) == []
    assert len(calls) == 1
    assert "daily_limited" in "".join(c.warnings)

    calls.clear()
    monkeypatch.setattr(H.requests, "get", lambda *a, **k: (calls.append(1), _Resp({"code": 2003, "message": "no permission"}))[1])
    c2 = H.HithinkClient(api_key="sk-test")
    assert c2.profile("159866") is None
    assert len(c2.warnings) == 1 and len(calls) == 1


def test_nav_history_profile_quota_parse(monkeypatch, tmp_path):
    monkeypatch.setattr(H.C, "CACHE_DIR", tmp_path)

    def fake_get(url, params=None, **kw):
        if url.endswith("/api/fund/performance/nav"):
            return _Resp({"code": 0, "data": {"item": [
                {"nav_date": 1798128000000, "unit_nav": 1.4662},
                {"nav_date": 1798041600000, "unit_nav": 1.4790},
            ]}})
        if url.endswith("/api/fund/profile/detail"):
            return _Resp({"code": 0, "data": {"item": [{
                "thscode": "159866.SZ", "fund_name": "日经ETF工银",
                "fund_scale": 1868641662.56, "mgmt_name": "工银瑞信",
                "rate_info": [{"rate_type": "management", "standard_rate": "0.20%"}],
            }]}})
        if url.endswith("/api/fund/quota/list"):
            return _Resp({"code": 0, "data": [{"name": "remen", "sub_tab": [
                {"name": "all", "fund_list": [{"thscode": "539001.OF", "fund_name": "建信纳指", "quota": "10.00"}]},
            ]}]})
        raise AssertionError(url)

    monkeypatch.setattr(H.requests, "get", fake_get)
    c = H.HithinkClient(api_key="sk-test")
    df = c.nav_history("159866")
    assert list(df["date"]) == [pd.Timestamp("2026-12-24"), pd.Timestamp("2026-12-25")]
    assert list(df["nav"]) == [1.479, 1.4662]
    p = c.profile("159866")
    assert p["fund_scale"] == 1868641662.56 and p["mgmt_fee"] == "0.20%"
    q = c.quota_list()
    assert q[0]["quota"] == "10.00"


def test_datasource_wrappers_when_disabled():
    ds = DS.DataSource()
    ds.hithink = H.HithinkClient(api_key="")
    assert ds.fetch_hithink_nav_snapshot(["159866"]) is None
    assert ds.fetch_hithink_snapshot(["159866"]) is None
    assert ds.fetch_hithink_profile("159866") is None


def test_pipeline_uses_ths_nav_and_snapshot_note(monkeypatch, tmp_db):
    """官方净值按日期择优；盘中快照写入 notes 但不覆盖日线决策价。"""
    class ThsDS(FakeDS):
        def fetch_hithink_nav_snapshot(self, codes):
            return pd.DataFrame([{
                "code": "159866", "nav": 1.4662, "adj_nav": 1.4662,
                "nav_date": pd.Timestamp("2026-12-25"), "chg_pct": -0.86,
            }])

        def fetch_hithink_snapshot(self, codes):
            return pd.DataFrame([{
                "code": "159866", "last_price": 1.483, "prev_price": 1.494,
                "snapshot_time": "2026-12-28 14:49:50",
            }])

    monkeypatch.setattr(PL, "DataSource", lambda: ThsDS())
    res = _refresh(None, "2026-12-19")
    d = res.diag.set_index("code")
    assert d.loc["159866", "nav"] == pytest.approx(1.4662)
    assert d.loc["159866", "nav_date"] == "2026-12-25"
    assert d.loc["159866", "nav_source"] == "ths_nav_snapshot"
    assert d.loc["159866", "ths_snapshot_price"] == pytest.approx(1.483)
    assert "盘中快照" in d.loc["159866", "notes"]
    # 决策价仍是行情日收盘，不被快照价覆盖
    assert d.loc["159866", "price"] != pytest.approx(1.483)


def test_report_section_35_shows_ths_snapshot(monkeypatch):
    """§3.5 展示同花顺快照价与时间，并显式声明接口能力边界。"""
    from etf_monitor import report as R

    monkeypatch.setattr(R.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(R.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    diag = pd.DataFrame([{
        "code": "159866", "name": "日经ETF", "fx_code": "JPY", "fx_rate": 0.047,
        "fx_date": "2026-12-25", "nav_date": "2026-12-25", "nav": 1.4662,
        "iopv_est": 1.4588, "iopv_date": "2026-12-28", "price": 1.494,
        "ths_snapshot_price": 1.483, "ths_snapshot_time": "2026-12-28 14:49:50",
        "data_date": "2026-12-25", "premium_rate": 1.90, "premium_basis": "nav_lag",
    }])
    md = R.build_markdown(diag, [], 100000.0, 10000.0)
    assert "同花顺快照价" in md
    assert "2026-12-28 14:49:50" in md
    assert "未提供交易所实时 IOPV" in md
