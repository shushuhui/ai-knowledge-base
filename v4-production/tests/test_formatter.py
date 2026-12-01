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
    digest_from_index,
    generate_daily_digest,
    json_to_feishu,
    json_to_markdown,
    json_to_telegram,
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
    # 缺 category 的文章归入“其他”
    other = make_article(id="2026-04-11-005", category=None, title="no-cat")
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
