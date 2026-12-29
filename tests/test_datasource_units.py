"""成交量单位一致性测试：东财「手」与新浪「份」统一后成交额量级一致。"""

from __future__ import annotations

import pandas as pd

from etf_monitor import datasource as D
from etf_monitor import metrics as M


def _frame(volume: list[float]) -> pd.DataFrame:
    return pd.DataFrame({
        "date": pd.bdate_range("2026-12-01", periods=len(volume)),
        "open": [1.0] * len(volume),
        "high": [1.0] * len(volume),
        "low": [1.0] * len(volume),
        "close": [1.234] * len(volume),
        "volume": volume,
    })


def test_volume_unit_normalized_between_sources():
    """同一真实成交额：新浪 volume=份，东财 volume=手 -> 换算后 avg_amount_20d 一致。"""
    shares = 1_000_000.0          # 100 万份
    sina = D.normalize_volume(_frame([shares] * 25), "sina")
    em = D.normalize_volume(_frame([shares / 100.0] * 25), "em")   # 东财以「手」计
    assert D.VOLUME_UNIT == "份"
    assert float(sina["volume"].iloc[0]) == shares
    assert float(em["volume"].iloc[0]) == shares
    a_sina = M.avg_amount_yi(sina)
    a_em = M.avg_amount_yi(em)
    assert a_sina == a_em
    assert abs(a_sina - round(shares * 1.234 / 1e8, 3)) < 1e-9


def test_avg_amount_missing_and_short():
    """数据不足 5 条或列缺失 -> 返回 None（不推断）。"""
    assert M.avg_amount_yi(None) is None
    assert M.avg_amount_yi(_frame([1e6] * 3)) is None
    empty = _frame([1e6] * 10).drop(columns=["volume"])
    assert M.avg_amount_yi(empty) is None
