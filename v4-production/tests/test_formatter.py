"""``distribution.formatter`` 单元测试。

覆盖主线三格式与四个扩展能力。运行::

    python -m pytest tests/test_formatter.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from distribution.formatter import (
    _extract_quality_score,
    _normalize_article,
    digest_from_index,
    generate_daily_digest,
    json_to_feishu,
    json_to_markdown,
    json_to_telegram,
    load_articles,
    rebuild_index,
)


def make_article(**overrides):
    """造一篇符合 v3 Organizer 契约的测试文章。

    Args:
        **overrides: 覆盖默认字段。

    Returns:
        文章字典。
    """
    article = {
        "id": "2026-04-11-000",
        "title": "langgenius/dify",
        "source": "github",
        "url": "https://github.com/langgenius/dify",
        "collected_at": "2026-04-11T16:03:47.946653+00:00",
        "summary": "Dify 是一个开源 LLM 应用开发平台。",
        "tags": ["LLM应用开发", "RAG"],
        "relevance_score": 0.9,
        "category": "framework",
        "key_insight": "一体化平台降低 AI 工作流开发门槛",
    }
    article.update(overrides)
    return article


# ---------------------------------------------------------------------------
# 主线：三种格式
# ---------------------------------------------------------------------------


def test_markdown_includes_title_source_score_tags():
    """markdown 输出含标题、来源、相关性、标签。"""
    md = json_to_markdown(make_article())
    assert "## langgenius/dify" in md
    assert "来源" in md and "github" in md
    assert "相关性" in md and "🟢 0.9" in md
    assert "标签" in md and "#LLM应用开发" in md


def test_telegram_escapes_markdown_v2_specials():
    """telegram 输出转义全部 19 个 MarkdownV2 特殊字符。"""
    article = make_article(summary="测试 _*[]()~`>#+-=|{}.! 全量特殊字符")
    tg = json_to_telegram(article)
    assert r"\_\*\[\]\(\)\~\`\>\#\+\-\=\|\{\}\.\!" in tg
    # 标签内空格转下划线后同样被转义
    assert r"\#LLM\_应用开发" in json_to_telegram(make_article(tags=["LLM 应用开发"]))


def test_score_tier_colors():
    """评分档位：>=0.8 绿、>=0.6 黄、其余红；markdown 与飞书一致。"""
    for score, emoji, color in [
        (0.0, "🔴", "red"),
        (0.59, "🔴", "red"),
        (0.6, "🟟", "yellow"),
        (0.79, "🟟", "yellow"),
        (0.8, "🟢", "green"),
        (1.0, "🟢", "green"),
    ]:
        article = make_article(relevance_score=score)
        assert f"{emoji} {score:g}" in json_to_markdown(article)
        assert json_to_feishu(article)["card"]["header"]["template"] == color


def test_feishu_card_shape():
    """飞书输出是 msg_type=interactive 卡片，带标题链接按钮。"""
    card = json_to_feishu(make_article())
    assert card["msg_type"] == "interactive"
    assert card["card"]["header"]["title"]["content"] == "langgenius/dify"
    button = card["card"]["elements"][-1]["actions"][0]
    assert button["url"] == "https://github.com/langgenius/dify"


# ---------------------------------------------------------------------------
# 扩展 1：digest 摘要优先 key_insight
# ---------------------------------------------------------------------------


def test_digest_prefers_key_insight(tmp_path):
    """digest 用 key_insight 短摘要，不带长 summary。"""
    article = make_article(summary="很长的原始摘要" * 20, key_insight="一句话洞察")
    (tmp_path / "2026-04-11-000.json").write_text(
        json.dumps(article, ensure_ascii=False), encoding="utf-8"
    )
    digest = generate_daily_digest(knowledge_dir=tmp_path, date="2026-04-11")
    assert "一句话洞察" in digest["markdown"]
    assert "很长的原始摘要" not in digest["markdown"]
    assert "一句话洞察" in digest["telegram"]


def test_digest_falls_back_to_summary_without_key_insight(tmp_path):
    """key_insight 缺失时 digest 回退 summary。"""
    article = make_article(key_insight=None)
    (tmp_path / "2026-04-11-000.json").write_text(
        json.dumps(article, ensure_ascii=False), encoding="utf-8"
    )
    digest = generate_daily_digest(knowledge_dir=tmp_path, date="2026-04-11")
    assert article["summary"] in digest["markdown"]


# ---------------------------------------------------------------------------
# 扩展 2：按 category 分组
# ---------------------------------------------------------------------------


def test_digest_groups_by_category_with_top_n(tmp_path):
    """digest 按 category 分组，每组各取 top_n，组间按最高分降序。"""
    data = [
        make_article(
            id="2026-04-11-000",
            title="fw-best",
            category="framework",
            relevance_score=0.9,
        ),
        make_article(
            id="2026-04-11-001",
            title="fw-second",
            category="framework",
            relevance_score=0.8,
        ),
        make_article(
            id="2026-04-11-002",
            title="fw-third",
            category="framework",
            relevance_score=0.7,
        ),
        make_article(
            id="2026-04-11-003",
            title="agent-best",
            category="agent",
            relevance_score=0.85,
        ),
        make_article(
            id="2026-04-11-004", title="rag-best", category="rag", relevance_score=0.5
        ),
    ]
    for i, article in enumerate(data):
        (tmp_path / f"2026-04-11-{i:03d}.json").write_text(
            json.dumps(article, ensure_ascii=False), encoding="utf-8"
        )
    digest = generate_daily_digest(knowledge_dir=tmp_path, date="2026-04-11", top_n=2)
    md = digest["markdown"]
    # 每组最多 2 条：framework 的 fw-third（0.7）被 top_n 截掉
    assert "fw-best" in md and "fw-second" in md and "fw-third" not in md
    # 分组标题齐全，组间顺序 framework(0.9) → agent(0.85) → rag(0.5)
    assert md.index("framework") < md.index("agent") < md.index("rag")
    # 缺 category 且无 tags 的文章归入“其他”（有 tags 时归入 tags[0]）
    other = make_article(id="2026-04-11-005", category=None, tags=[], title="no-cat")
    (tmp_path / "2026-04-11-005.json").write_text(
        json.dumps(other, ensure_ascii=False), encoding="utf-8"
    )
    digest = generate_daily_digest(knowledge_dir=tmp_path, date="2026-04-11")
    assert "其他" in digest["markdown"]


# ---------------------------------------------------------------------------
# 扩展 3：Telegram 超长截断
# ---------------------------------------------------------------------------


def test_telegram_truncates_overlong_summary():
    """摘要超长时 telegram 消息截断到 4096 内，带省略号与完整内容链接。"""
    article = make_article(summary="长" * 6000)
    tg = json_to_telegram(article)
    assert len(tg) <= 4096
    assert tg.endswith("…") or "…" in tg
    assert "[完整内容](https://github.com/langgenius/dify)" in tg


def test_telegram_short_summary_untouched():
    """摘要不超长时不截断、不加完整内容链接。"""
    tg = json_to_telegram(make_article())
    assert "完整内容" not in tg
    assert "…" not in tg


# ---------------------------------------------------------------------------
# 扩展 4：digest_from_index 快速预览
# ---------------------------------------------------------------------------


def test_digest_from_index_reads_index_only(tmp_path):
    """只读 index.json 就能出 Top N 标题和评分，无需文章全文。"""
    index = [
        {
            "id": "hn-1",
            "title": "低分条目",
            "category": "agent",
            "relevance_score": 0.3,
            "collected_at": "2026-04-11T08:00:00+08:00",
        },
        {
            "id": "hn-2",
            "title": "高分条目",
            "category": "rag",
            "relevance_score": 0.9,
            "collected_at": "2026-04-11T09:00:00+08:00",
        },
        {
            "id": "hn-3",
            "title": "别的日期",
            "category": "llm",
            "relevance_score": 0.99,
            "collected_at": "2026-04-12T09:00:00+08:00",
        },
    ]
    index_file = tmp_path / "index.json"
    index_file.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    # 注意：tmp_path 里没有文章全文文件，纯索引查询
    preview = digest_from_index(date="2026-04-11", top_n=5, index_path=index_file)
    assert [item["id"] for item in preview] == ["hn-2", "hn-1"]
    assert preview[0]["title"] == "高分条目"
    assert preview[0]["relevance_score"] == 0.9


# ---------------------------------------------------------------------------
# 扩展 5：采集器 schema 归一化（url / category / relevance_score 派生）
# ---------------------------------------------------------------------------


def test_extract_quality_score_variants():
    """正文质量评分的常见写法都能提取并折算 0-1。"""
    assert _extract_quality_score("质量评分：7/10。") == 0.7
    assert _extract_quality_score("分析质量评分 8/10") == 0.8
    assert _extract_quality_score("综合评分 7.5/10") == 0.75
    assert _extract_quality_score("没有评分短语") == 0.0


def test_normalize_article_derives_missing_fields():
    """缺 url/category/relevance_score 时按 source_url/tags/正文派生。"""
    raw = {
        "id": "hn-1",
        "title": "t",
        "source_url": "https://example.com/a",
        "tags": ["agent", "rag"],
        "content": "……质量评分：6/10。",
    }
    normalized = _normalize_article(raw)
    assert normalized["url"] == "https://example.com/a"
    assert normalized["category"] == "agent"
    assert normalized["relevance_score"] == 0.6
    assert "url" not in raw


def test_normalize_article_keeps_explicit_fields():
    """显式给出的 url/category/relevance_score 不被派生值覆盖。"""
    raw = {
        "url": "https://explicit.example",
        "category": "explicit-cat",
        "relevance_score": 0.9,
        "tags": ["x"],
        "content": "质量评分：1/10",
    }
    normalized = _normalize_article(raw)
    assert normalized["url"] == "https://explicit.example"
    assert normalized["category"] == "explicit-cat"
    assert normalized["relevance_score"] == 0.9


def test_load_articles_filters_by_collected_at_and_skips_index(tmp_path):
    """load_articles 按 collected_at 过滤日期并跳过 index.json。"""
    keep = make_article(id="keep-1", collected_at="2026-04-11T08:00:00+08:00")
    other_day = make_article(id="other-1", collected_at="2026-04-12T08:00:00+08:00")
    (tmp_path / "hn-1.json").write_text(json.dumps(keep), encoding="utf-8")
    (tmp_path / "hn-2.json").write_text(json.dumps(other_day), encoding="utf-8")
    (tmp_path / "index.json").write_text(json.dumps([keep]), encoding="utf-8")
    articles = load_articles(knowledge_dir=tmp_path, date="2026-04-11")
    assert [a["id"] for a in articles] == ["keep-1"]


def test_load_articles_normalizes_v3_schema(tmp_path):
    """采集器 schema（source_url/tags/正文评分）加载后已归一化。"""
    raw = {
        "id": "hn-9",
        "title": "v3",
        "source_url": "https://example.com/b",
        "tags": ["llm"],
        "content": "分析质量评分 7/10",
        "collected_at": "2026-04-11T04:00:00+08:00",
    }
    (tmp_path / "hn-9.json").write_text(json.dumps(raw), encoding="utf-8")
    articles = load_articles(knowledge_dir=tmp_path, date="2026-04-11")
    assert articles[0]["url"] == "https://example.com/b"
    assert articles[0]["category"] == "llm"
    assert articles[0]["relevance_score"] == 0.7


def test_load_articles_prefers_batch_date_for_grouping(tmp_path):
    """批次锚定：``batch_date`` 优先于 ``collected_at`` 归批。

    模拟调度延迟跨午夜：collected_at 落在次日凌晨、batch_date 是采集
    计划日，应归入计划日批次，且不进入次日批次。
    """
    stranded = make_article(
        id="late-1",
        collected_at="2026-04-12T00:40:00+08:00",
        batch_date="2026-04-11",
    )
    (tmp_path / "late-1.json").write_text(json.dumps(stranded), encoding="utf-8")
    assert [
        a["id"] for a in load_articles(knowledge_dir=tmp_path, date="2026-04-11")
    ] == ["late-1"]
    assert load_articles(knowledge_dir=tmp_path, date="2026-04-12") == []


def test_rebuild_index_writes_six_fields_sorted(tmp_path):
    """rebuild_index 输出六字段并按 collected_at 降序。"""
    early = make_article(id="a-1", collected_at="2026-04-10T08:00:00+08:00")
    late = make_article(id="a-2", collected_at="2026-04-11T08:00:00+08:00")
    (tmp_path / "a-1.json").write_text(json.dumps(early), encoding="utf-8")
    (tmp_path / "a-2.json").write_text(json.dumps(late), encoding="utf-8")
    path = rebuild_index(knowledge_dir=tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert [e["id"] for e in data] == ["a-2", "a-1"]
    assert set(data[0]) == {
        "id",
        "title",
        "url",
        "category",
        "relevance_score",
        "collected_at",
    }
    assert data[0]["relevance_score"] == 0.9


def test_load_and_index_skip_discarded(tmp_path):
    """status=discarded 的条目不进日报加载、不进索引。"""
    live = make_article(id="live-1", collected_at="2026-04-11T08:00:00+08:00")
    spam = make_article(
        id="spam-1",
        collected_at="2026-04-11T09:00:00+08:00",
        status="discarded",
        discard_reason="spam",
    )
    (tmp_path / "live-1.json").write_text(json.dumps(live), encoding="utf-8")
    (tmp_path / "spam-1.json").write_text(json.dumps(spam), encoding="utf-8")
    articles = load_articles(knowledge_dir=tmp_path, date="2026-04-11")
    assert [a["id"] for a in articles] == ["live-1"]
    data = json.loads(rebuild_index(knowledge_dir=tmp_path).read_text(encoding="utf-8"))
    assert [e["id"] for e in data] == ["live-1"]


def test_digest_from_index_missing_file_returns_empty(tmp_path):
    """索引缺失时返回空列表而不是抛异常。"""
    assert digest_from_index(index_path=tmp_path / "nope.json") == []


# ---------------------------------------------------------------------------
# 主线补充：digest 返回结构
# ---------------------------------------------------------------------------


def test_digest_returns_three_formats(tmp_path):
    """当日有文章时 digest 返回 markdown/telegram/feishu 三种格式。"""
    (tmp_path / "2026-04-11-000.json").write_text(
        json.dumps(make_article(), ensure_ascii=False), encoding="utf-8"
    )
    digest = generate_daily_digest(knowledge_dir=tmp_path, date="2026-04-11")
    assert set(digest) == {"markdown", "telegram", "feishu"}
    assert digest["feishu"]["msg_type"] == "interactive"


def test_digest_empty_day_returns_message(tmp_path):
    """当日无文章时返回 📭 提示字符串。"""
    result = generate_daily_digest(knowledge_dir=tmp_path, date="2026-04-11")
    assert result == "📭 2026-04-11 暂无新增知识条目"
