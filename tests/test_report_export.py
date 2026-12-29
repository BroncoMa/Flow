"""日报导出与页面结构测试：文件名按报告生成日（持仓快照日）命名；页面章节与日报一致。"""
from pathlib import Path

from etf_monitor import config as C
from etf_monitor import report as RP
from etf_monitor import storage as S


def test_save_markdown_names_by_report_date(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EXPORT_DIR", tmp_path)
    p = RP.save_markdown("# demo", "2026-12-28")
    assert Path(p).name == "etf_report_2026-12-28.md"
    assert Path(p).read_text(encoding="utf-8") == "# demo"


def test_save_markdown_defaults_to_snapshot_date(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EXPORT_DIR", tmp_path)
    monkeypatch.setattr(S, "get_config", lambda key, default=None: "2026-12-28" if key == "snapshot_date" else default)
    p = RP.save_markdown("# demo")
    assert Path(p).name == "etf_report_2026-12-28.md"


def test_app_page_sections_match_report_order():
    from streamlit.testing.v1 import AppTest

    app_path = Path(__file__).resolve().parents[1] / "app.py"
    at = AppTest.from_file(str(app_path), default_timeout=120)
    at.run()
    assert not at.exception, list(at.exception)
    subs = [s.value for s in at.subheader]
    assert "§1 报告摘要" in subs
    assert "§2 市场状态" in subs
    assert "§4 行动清单（按优先级）" in subs
    assert "§5 持仓诊断" in subs
    assert "§6 买卖点框架" in subs
    assert subs.index("§1 报告摘要") < subs.index("§4 行动清单（按优先级）") < subs.index("§6 买卖点框架")
