"""``pipeline.pipeline._batch_date`` 的单元测试。

覆盖 ``COLLECT_BATCH_DATE`` 环境变量的采集计划日锚定与回退行为：
调度延迟跨午夜时批次应锚定到计划日而不是落库日。
"""

from __future__ import annotations

from pipeline import pipeline as pp


def test_batch_date_uses_env_override(monkeypatch):
    """设置 ``COLLECT_BATCH_DATE`` 时按采集计划日归批。"""
    monkeypatch.setenv("COLLECT_BATCH_DATE", "2026-12-04")
    assert pp._batch_date() == "2026-12-04"


def test_batch_date_strips_whitespace(monkeypatch):
    """环境变量两端空白应被清理后采用。"""
    monkeypatch.setenv("COLLECT_BATCH_DATE", " 2026-12-04 ")
    assert pp._batch_date() == "2026-12-04"


def test_batch_date_falls_back_to_today(monkeypatch):
    """未设置或格式非法时回退当天日期，行为与旧行为一致。"""
    monkeypatch.delenv("COLLECT_BATCH_DATE", raising=False)
    assert pp._batch_date() == pp._today()
    monkeypatch.setenv("COLLECT_BATCH_DATE", "2026/12/04")
    assert pp._batch_date() == pp._today()
    monkeypatch.setenv("COLLECT_BATCH_DATE", "")
    assert pp._batch_date() == pp._today()
