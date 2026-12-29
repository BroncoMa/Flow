"""存储层测试：快照多日期主键（快照日与行情日解耦）、缓存读写与缺失降级。"""

from __future__ import annotations

import pandas as pd

from etf_monitor import storage as S


def test_snapshot_multi_date(tmp_db, base_diag):
    """同一 data_date、不同 snapshot_date 可共存（允许重复刷新留存历史）。"""
    S.save_snapshot("2026-12-18", base_diag)
    S.save_snapshot("2026-12-25", base_diag)
    dates = S.list_snapshot_dates()
    assert dates == ["2026-12-25", "2026-12-18"]
    assert S.load_snapshot()["date"].iloc[0] == "2026-12-25"   # 默认取最新快照
    old = S.load_snapshot("2026-12-18")
    assert len(old) == len(base_diag)
    assert set(old["data_date"]) == {"2026-12-18"}


def test_snapshot_upsert_same_date(tmp_db, base_diag):
    """同一快照日期重复写入是覆盖而非重复插行。"""
    S.save_snapshot("2026-12-18", base_diag)
    d = base_diag.copy()
    d["pe"] = 9.99
    S.save_snapshot("2026-12-18", d)
    assert S.list_snapshot_dates() == ["2026-12-18"]
    snap = S.load_snapshot("2026-12-18")
    assert len(snap) == len(base_diag)
    assert float(snap["pe"].dropna().iloc[0]) == 9.99


def test_cache_roundtrip_and_missing(tmp_db):
    """Parquet 缓存读写；不存在时返回 None（上层标数据缺失，不推断）。"""
    assert S.read_cache("not_exists") is None
    df = pd.DataFrame({"date": pd.to_datetime(["2026-12-18"]), "close": [1.234]})
    S.write_cache(df, "demo")
    back = S.read_cache("demo")
    assert back is not None and float(back["close"].iloc[0]) == 1.234


def test_signals_roundtrip(tmp_db):
    sigs = [{"code": "510500", "name": "500ETF", "priority": "P2", "action": "建议补仓",
             "reason": "测试", "suggested_amount": 1000.0, "suggested_shares": 100}]
    S.save_signals("2026-12-18", sigs)
    out = S.load_signals("2026-12-18")
    assert len(out) == 1 and out[0]["priority"] == "P2"
    assert out[0]["suggested_amount"] == 1000.0
