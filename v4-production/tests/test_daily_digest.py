"""``daily_digest`` 入口脚本单元测试。

运行::

    python -m pytest tests/test_daily_digest.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import daily_digest
from daily_digest import filter_high_quality, normalize_score, run, summarize
from distribution.publisher import PublishResult


def make_article(score, **overrides):
    """造一篇带评分的测试文章。

    Args:
        score: ``relevance_score`` 字段值。
        **overrides: 覆盖默认字段。

    Returns:
        文章字典。
    """
    article = {"id": "x-1", "title": "测试文章", "relevance_score": score}
    article.update(overrides)
    return article


def test_normalize_score_scales():
    """0-1 与 0-100 两种分制归一到 0-1；缺失/非法按 0。"""
    assert normalize_score(0.9) == 0.9
    assert normalize_score(90) == 0.9
    assert normalize_score("0.75") == 0.75
    assert normalize_score(None) == 0.0
    assert normalize_score("bad") == 0.0


def test_filter_high_quality_threshold():
    """低于阈值（含缺分）被过滤，>= 阈值保留且保持顺序。"""
    articles = [
        make_article(0.9),
        make_article(0.6),
        make_article(0.59),
        make_article(None),
        make_article(80),
    ]
    kept = filter_high_quality(articles)
    assert [a["relevance_score"] for a in kept] == [0.9, 0.6, 80]


def test_summarize_counts():
    """汇总成功/失败渠道数。"""
    ok, fail = summarize(
        [
            PublishResult(channel="a", success=True),
            PublishResult(channel="b", success=False, error="x"),
        ]
    )
    assert (ok, fail) == (1, 1)
    assert summarize([]) == (0, 0)


def test_run_skips_when_no_high_quality(monkeypatch, caplog):
    """无高质量文章：警告 + 跳过推送（不调用 publish）。"""
    called = []

    async def fake_publish(**kwargs):
        """记录调用，不应被执行。

        Args:
            kwargs: 透传参数。

        Returns:
            空列表。
        """
        called.append(kwargs)
        return []

    monkeypatch.setattr(
        daily_digest,
        "load_articles",
        lambda **kwargs: [make_article(0.1), make_article(None)],
    )
    monkeypatch.setattr(daily_digest, "publish_daily_digest", fake_publish)
    with caplog.at_level("WARNING"):
        results = run(date="2026-11-26")
    assert results == []
    assert called == []
    assert any("跳过推送" in record.message for record in caplog.records)


def test_run_publishes_filtered(monkeypatch):
    """有高质量文章：只推过滤后的集合，结果逐渠道汇总。"""
    captured = {}

    async def fake_publish(**kwargs):
        """捕获参数并返回两渠道结果。

        Args:
            kwargs: 透传参数。

        Returns:
            一成功一失败的发布结果。
        """
        captured.update(kwargs)
        return [
            PublishResult(channel="telegram", success=True, message_id="9"),
            PublishResult(channel="file", success=False, error="disk"),
        ]

    monkeypatch.setattr(
        daily_digest,
        "load_articles",
        lambda **kwargs: [make_article(0.9), make_article(0.2)],
    )
    monkeypatch.setattr(daily_digest, "publish_daily_digest", fake_publish)
    results = run(date="2026-11-26", channels=["telegram", "file"])
    assert [item.channel for item in results] == ["telegram", "file"]
    assert captured["articles"] == [make_article(0.9)]
    assert captured["date"] == "2026-11-26"
    assert captured["channels"] == ["telegram", "file"]
    assert summarize(results) == (1, 1)
