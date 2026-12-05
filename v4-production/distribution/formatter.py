"""格式化模块：把单篇知识条目渲染为 Markdown / Telegram / 飞书消息。

输入为 v3 LangGraph Organizer 节点产出的单篇文章 JSON::

    {
      "id": "2026-04-11-000",
      "title": "langgenius/dify",
      "source": "github",
      "url": "https://github.com/langgenius/dify",
      "collected_at": "2026-04-11T16:03:47.946653+00:00",
      "summary": "Dify 是一个开源 LLM 应用开发平台...",
      "tags": ["LLM应用开发", "智能体工作流", "RAG"],
      "relevance_score": 0.9,
      "category": "framework",
      "key_insight": "Dify 通过一体化平台显著降低 AI 工作流开发门槛"
    }

本模块全部函数无网络副作用，网络发送归 ``publisher.py``；仅
``generate_daily_digest`` / ``digest_from_index`` 读取本地文件。
渲染相关性评分统一为：``>= 0.8`` 🟢 / ``>= 0.6`` 🟟 / 其余 🔴。

能力一览：
- ``json_to_markdown`` / ``json_to_telegram`` / ``json_to_feishu``：单篇三渠道。
- ``load_articles``：按日期加载文章 JSON（只读、不排序不过滤）。
- ``generate_daily_digest``：当日简报，按 ``category`` 分组、每组 Top N，
  摘要优先用 ``key_insight``（缺失回退 ``summary``）；Telegram 超 4096 字
  自动截断并附完整内容链接。
- ``digest_from_index``：只读 ``index.json`` 的快速预览，不读文章全文。

调试提示：Telegram 推送报 ``Bad Request: can't parse entities: Character
'X' is reserved`` 时，错误已点名未转义的字符——找到渲染该处的 f-string，
用 ``escape_md``（= ``_escape_markdown_v2``）包住（链接目标用
``_escape_link_target``，逐字段截断用 ``_truncate_escaped``）。
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_TG_SPECIAL_CHARS = frozenset("_*[]()~`>#+-=|{}.!")
_TG_MESSAGE_LIMIT = 4096
# Telegram 日报整体截断时给“省略提示”预留的字符数。
_TG_DIGEST_NOTE_RESERVE = 100
_SCORE_GREEN = 0.8
_SCORE_YELLOW = 0.6


def _score_style(score: float) -> tuple[str, str]:
    """按相关性评分返回指示 emoji 与飞书模板色。

    Args:
        score: 相关性评分，通常为 0 到 1 的小数。

    Returns:
        二元组 ``(emoji, template)``：评分 ``>= 0.8`` 为 ``🟢``/``green``，
        ``>= 0.6`` 为 ``🟟``/``yellow``，其余为 ``🔴``/``red``。
    """
    if score >= _SCORE_GREEN:
        return "🟢", "green"
    if score >= _SCORE_YELLOW:
        return "🟟", "yellow"
    return "🔴", "red"


def _to_score(value: Any) -> float:
    """把 ``relevance_score`` 字段宽松转换为 ``float``。

    Args:
        value: 原始字段值，允许为数字、数字字符串或缺失（``None``）。

    Returns:
        转换后的评分；无法转换时按 ``0.0`` 处理。
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# 正文内嵌质量评分的常见写法："质量评分：7/10"、"分析质量评分 7/10"、
# "综合评分 7.5/10" 等，按前缀优先级依次尝试。
_QUALITY_PATTERNS = (
    re.compile(r"质量评分[：:\s]*(\d+(?:\.\d+)?)/10"),
    re.compile(r"综合评分[：:\s]*(\d+(?:\.\d+)?)/10"),
    re.compile(r"评分[：:\s]*(\d+(?:\.\d+)?)/10"),
)


def _extract_quality_score(content: str) -> float:
    """从正文分析文本中提取质量评分并归一到 0-1 分制。

    兼容 ``"质量评分：7/10"``、``"分析质量评分 7/10"``、``"综合评分 7.5/10"``
    等写法；取第一个命中模式的首个分值并除以 10。

    Args:
        content: 文章 ``content`` 正文（含分析结论的长文本）。

    Returns:
        0-1 分制评分；正文无评分短语时返回 ``0.0``。
    """
    for pattern in _QUALITY_PATTERNS:
        matched = pattern.search(content)
        if matched:
            try:
                return min(float(matched.group(1)) / 10.0, 1.0)
            except ValueError:
                continue
    return 0.0


def _normalize_article(data: dict[str, Any]) -> dict[str, Any]:
    """把采集器输出归一为 formatter 期待的文章字段。

    采集器 schema 缺少 ``url`` / ``category`` / ``relevance_score`` 时按
    以下规则派生（不修改原字典）：

    - ``url``：回退 ``source_url``；
    - ``category``：回退首个 ``tags`` 项，再回退 ``"其他"``；
    - ``relevance_score``：回退正文内嵌的质量评分（``N/10`` 折算 0-1）。

    Args:
        data: 单篇文章原始字典。

    Returns:
        补齐派生字段后的新字典；显式提供的字段保持原值。
    """
    normalized = dict(data)
    normalized["url"] = str(data.get("url") or data.get("source_url") or "")
    if not data.get("category"):
        tags = _to_tags(data.get("tags"))
        normalized["category"] = tags[0] if tags else "其他"
    if _to_score(data.get("relevance_score")) <= 0.0:
        normalized["relevance_score"] = _extract_quality_score(
            str(data.get("content", ""))
        )
    return normalized


def _article_day(data: dict[str, Any]) -> str:
    """返回条目所属批次日期（``YYYY-MM-DD``）。

    优先取 ``batch_date``（采集计划日）；缺失时回退 ``collected_at``
    前 10 位，兼容没有批次字段的历史条目。

    Args:
        data: 文章原始字典或归一化后的字典。

    Returns:
        批次归属日期字符串（可能为空串）。
    """
    return str(data.get("batch_date") or data.get("collected_at", ""))[:10]


def _to_tags(value: Any) -> list[str]:
    """把 ``tags`` 字段宽松转换为字符串列表。

    Args:
        value: 原始字段值，允许为列表、单个字符串或缺失。

    Returns:
        去除空白项后的标签列表；类型异常时返回空列表。
    """
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _format_tags(tags: list[str]) -> str:
    """把标签渲染为 ``#tag`` 串。

    Args:
        tags: 标签列表。

    Returns:
        空格分隔的 ``#tag`` 串；无标签时为 ``"无"``。
    """
    if not tags:
        return "无"
    return " ".join(f"#{tag}" for tag in tags)


def _brief_summary(article: dict[str, Any]) -> str:
    """取简报用的短摘要：优先 ``key_insight``，缺失时回退 ``summary``。

    Args:
        article: 单篇文章字典。

    Returns:
        适合简报的一句话摘要。
    """
    insight = article.get("key_insight")
    if isinstance(insight, str) and insight.strip():
        return insight
    return str(article.get("summary", ""))


def _escape_markdown_v2(text: str) -> str:
    """转义 Telegram MarkdownV2 特殊字符。

    Args:
        text: 待转义的原始文本。

    Returns:
        特殊字符（``_*[]()~` >#+-=|{}.!``）前加反斜杠的文本。
    """
    return "".join(f"\\{ch}" if ch in _TG_SPECIAL_CHARS else ch for ch in text)


# 公开别名：教程/口述中的 ``escape_md`` 即上函数（Telegram MarkdownV2 转义）。
escape_md = _escape_markdown_v2


def _escape_link_target(url: str) -> str:
    """转义 MarkdownV2 行内链接目标中的反斜杠与右括号。

    Args:
        url: 原始链接。

    Returns:
        可安全放入 ``[text](...)`` 圆括号内的链接目标。
    """
    return url.replace("\\", "\\\\").replace(")", "\\)")


def _truncate_escaped(raw: str, budget: int) -> str:
    """按转义后长度把原文截断到预算内。

    截断发生在原始文本上再整体转义，因此不会把转义对切成半个。

    Args:
        raw: 原始文本。
        budget: 转义后允许的最大字符数。

    Returns:
        截断后的已转义文本；预算非正时返回空串。
    """
    cut = raw
    while cut and len(_escape_markdown_v2(cut)) > budget:
        cut = cut[: len(cut) - max(1, len(cut) // 10)]
    return _escape_markdown_v2(cut)


def _resolve_date(date: str | datetime.date | None) -> str:
    """把 ``date`` 参数规范化为 ``YYYY-MM-DD`` 字符串。

    Args:
        date: ``None`` 表示今天；也接受 ``"YYYY-MM-DD"`` 字符串或
            ``datetime.date`` / ``datetime.datetime`` 对象。

    Returns:
        ``YYYY-MM-DD`` 形式的日期字符串。
    """
    if date is None:
        return datetime.date.today().isoformat()
    if isinstance(date, datetime.datetime):
        return date.date().isoformat()
    if isinstance(date, datetime.date):
        return date.isoformat()
    return str(date)


def json_to_markdown(article: dict[str, Any]) -> str:
    """把单篇文章渲染为通用 Markdown。

    包含标题、来源、日期（批次日期，见 :func:`_article_day`）、相关性评分
    （含 🟢/🟟/🔴 指示）、标签、summary 与原文链接。

    Args:
        article: Organizer 产出的单篇文章字典。

    Returns:
        Markdown 文本。
    """
    title = str(article.get("title", ""))
    source = str(article.get("source", "未知"))
    date = _article_day(article)
    score = _to_score(article.get("relevance_score"))
    emoji, _ = _score_style(score)
    tags = _format_tags(_to_tags(article.get("tags")))
    summary = str(article.get("summary", ""))
    url = str(article.get("url", ""))
    return "\n".join(
        [
            f"## {title}",
            "",
            f"- **来源**：{source}",
            f"- **日期**：{date}",
            f"- **相关性**：{emoji} {score:g}",
            f"- **标签**：{tags}",
            f"- **原文**：[链接]({url})",
            "",
            summary,
        ]
    )


def json_to_telegram(article: dict[str, Any]) -> str:
    """把单篇文章渲染为 Telegram MarkdownV2 消息。

    特殊字符按 MarkdownV2 规则转义；标题渲染为原文链接；标签内
    空格替换为下划线后再转义。单条超过 4096 字限时截断摘要并附
    ``完整内容`` 链接。

    Args:
        article: Organizer 产出的单篇文章字典。

    Returns:
        可直接用于 Telegram ``parse_mode="MarkdownV2"`` 的消息文本，
        长度不超过 4096。
    """
    title = str(article.get("title", ""))
    url = str(article.get("url", ""))
    score = _to_score(article.get("relevance_score"))
    emoji, _ = _score_style(score)
    source = _escape_markdown_v2(str(article.get("source", "未知")))
    score_text = _escape_markdown_v2(f"{score:g}")
    tags = _to_tags(article.get("tags"))
    tag_text = " ".join(
        _escape_markdown_v2(f"#{tag.replace(' ', '_')}") for tag in tags
    )
    tail = tag_text or "无"
    link = f"[{_escape_markdown_v2(title)}]({_escape_link_target(url)})"
    meta = f"{emoji} 相关性: {score_text} · 来源: {source}"
    raw_summary = str(article.get("summary", ""))
    summary = _escape_markdown_v2(raw_summary)
    message = f"{link}\n{summary}\n{meta}\n{tail}"
    if len(message) <= _TG_MESSAGE_LIMIT:
        return message
    more = f"[完整内容]({_escape_link_target(url)})"
    budget = _TG_MESSAGE_LIMIT - len(link) - len(meta) - len(tail) - len(more) - 5
    summary = _truncate_escaped(raw_summary, budget) + "…"
    return f"{link}\n{summary}\n{meta}\n{tail}\n{more}"


def json_to_feishu(article: dict[str, Any]) -> dict[str, Any]:
    """把单篇文章渲染为飞书 interactive 卡片消息体。

    卡片 ``header.template`` 按相关性评分染色：``>= 0.8`` 为 green、
    ``>= 0.6`` 为 yellow、其余为 red。

    Args:
        article: Organizer 产出的单篇文章字典。

    Returns:
        含 ``msg_type=interactive`` 与 ``card`` 的飞书消息 dict，可直接
        POST 到飞书自定义机器人 webhook。
    """
    title = str(article.get("title", ""))
    source = str(article.get("source", "未知"))
    date = _article_day(article)
    score = _to_score(article.get("relevance_score"))
    emoji, template = _score_style(score)
    tags = _format_tags(_to_tags(article.get("tags")))
    summary = str(article.get("summary", ""))
    url = str(article.get("url", ""))
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**来源**\n{source}",
                            },
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**日期**\n{date}",
                            },
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**相关性**\n{emoji} {score:g}",
                            },
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**标签**\n{tags}",
                            },
                        },
                    ],
                },
                {"tag": "div", "text": {"tag": "lark_md", "content": summary}},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {
                                "tag": "plain_text",
                                "content": "阅读原文",
                            },
                            "url": url,
                            "type": "primary",
                        }
                    ],
                },
            ],
        },
    }


def _group_by_category(
    articles: list[dict[str, Any]], top_n: int
) -> list[tuple[str, list[dict[str, Any]]]]:
    """把文章按 ``category`` 分组，每组取前 ``top_n`` 条。

    组内与组间均按 ``relevance_score`` 降序；缺失 ``category`` 的文章
    归入 ``"其他"``。

    Args:
        articles: 已按 ``relevance_score`` 降序排列的文章列表。
        top_n: 每组收录的最大条数。

    Returns:
        ``(category, articles)`` 列表，组间按组内最高分降序。
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    for article in articles:
        category = str(article.get("category") or "其他")
        buckets.setdefault(category, []).append(article)
    groups = [(category, items[:top_n]) for category, items in buckets.items()]
    groups.sort(
        key=lambda pair: _to_score(pair[1][0].get("relevance_score")),
        reverse=True,
    )
    return groups


def _digest_markdown(groups: list[tuple[str, list[dict[str, Any]]]], day: str) -> str:
    """把分组后的当日文章渲染为 Markdown 日报。

    Args:
        groups: ``(category, articles)`` 分组列表。
        day: ``YYYY-MM-DD`` 形式的日期。

    Returns:
        Markdown 日报文本；每条摘要优先使用 ``key_insight``。
    """
    total = sum(len(items) for _, items in groups)
    parts = [f"# 📚 {day} 知识日报（Top {total}）"]
    for category, items in groups:
        blocks = [
            json_to_markdown({**article, "summary": _brief_summary(article)})
            for article in items
        ]
        parts.append(f"**🗂 {category}**\n\n" + "\n\n---\n\n".join(blocks))
    return "\n\n".join(parts)


def _digest_telegram(groups: list[tuple[str, list[dict[str, Any]]]], day: str) -> str:
    """把分组后的当日文章渲染为 Telegram MarkdownV2 日报。

    整体控制在 4096 字以内：超出时按组截断并加省略提示。

    Args:
        groups: ``(category, articles)`` 分组列表。
        day: ``YYYY-MM-DD`` 形式的日期。

    Returns:
        可直接用于 Telegram ``parse_mode="MarkdownV2"`` 的日报文本。
    """
    header = f"*📚 {_escape_markdown_v2(day)} 知识日报*"
    total = sum(len(items) for _, items in groups)
    chunks: list[str] = []
    shown = 0
    for category, items in groups:
        blocks = [
            json_to_telegram({**article, "summary": _brief_summary(article)})
            for article in items
        ]
        chunk = f"*🗂 {_escape_markdown_v2(category)}*\n" + "\n\n".join(blocks)
        assembled = "\n\n".join([header, *chunks, chunk])
        if len(assembled) > _TG_MESSAGE_LIMIT - _TG_DIGEST_NOTE_RESERVE:
            break
        chunks.append(chunk)
        shown += len(items)
    if shown < total:
        chunks.append(f"（篇幅所限，仅显示 {shown} / {total} 条）")
    return "\n\n".join([header, *chunks])


def _digest_feishu(
    groups: list[tuple[str, list[dict[str, Any]]]], day: str
) -> dict[str, Any]:
    """把分组后的当日文章渲染为飞书 interactive 日报卡片。

    卡片 ``header.template`` 取当日最高相关性评分对应的模板色。

    Args:
        groups: ``(category, articles)`` 分组列表。
        day: ``YYYY-MM-DD`` 形式的日期。

    Returns:
        含 ``msg_type=interactive`` 与 ``card`` 的飞书消息 dict。
    """
    top_article = groups[0][1][0]
    _, template = _score_style(_to_score(top_article.get("relevance_score")))
    elements: list[dict[str, Any]] = []
    for category, items in groups:
        if elements:
            elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**🗂 {category}**"},
            }
        )
        for article in items:
            title = str(article.get("title", ""))
            url = str(article.get("url", ""))
            score = _to_score(article.get("relevance_score"))
            emoji, _ = _score_style(score)
            source = str(article.get("source", "未知"))
            date = _article_day(article)
            summary = _brief_summary(article)
            content = (
                f"**[{title}]({url})**\n"
                f"{emoji} {score:g} · {source} · {date}\n"
                f"{summary}"
            )
            elements.append(
                {"tag": "div", "text": {"tag": "lark_md", "content": content}}
            )
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": template,
                "title": {
                    "tag": "plain_text",
                    "content": f"📚 {day} 知识日报",
                },
            },
            "elements": elements,
        },
    }


def load_articles(
    knowledge_dir: str | Path = "knowledge/articles",
    date: str | datetime.date | None = None,
) -> list[dict[str, Any]]:
    """加载指定日期的文章 JSON。

    扫描 ``knowledge_dir`` 下全部 ``*.json``（跳过 ``index.json`` 与
    ``status=discarded`` 条目），按
    批次日期（``batch_date``，缺省回退 ``collected_at``）过滤目标日，并
    经 ``_normalize_article`` 补齐
    ``url`` / ``category`` / ``relevance_score`` 派生字段。无法解析的
    文件记录日志后跳过。不排序、不过滤，保持文件名顺序。

    Args:
        knowledge_dir: 文章目录，默认 ``knowledge/articles``。
        date: 统计日期；``None`` 表示今天，也接受 ``"YYYY-MM-DD"``
            字符串或 ``datetime.date`` 对象。

    Returns:
        归一化后的文章字典列表。
    """
    day = _resolve_date(date)
    directory = Path(knowledge_dir)
    articles: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.name == "index.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[Formatter] 跳过无法解析的文章 %s：%s", path.name, exc)
            continue
        if not isinstance(data, dict):
            continue
        if data.get("status") == "discarded":
            continue
        if _article_day(data) != day:
            continue
        articles.append(_normalize_article(data))
    return articles


def generate_daily_digest(
    knowledge_dir: str | Path = "knowledge/articles",
    date: str | datetime.date | None = None,
    top_n: int = 5,
    articles: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any] | str:
    """生成当日知识简报（Markdown / Telegram / 飞书三渠道）。

    扫描 ``knowledge_dir`` 下批次日期为当日的文章，按
    ``relevance_score`` 降序、再按 ``category`` 分组取每组前 ``top_n``
    条汇总渲染。摘要优先使用 ``key_insight``（缺失回退 ``summary``）。
    无法解析的文件记录日志后跳过。

    Args:
        knowledge_dir: 文章目录，默认 ``knowledge/articles``；传了
            ``articles`` 时忽略。
        date: 统计日期；``None`` 表示今天，也接受 ``"YYYY-MM-DD"``
            字符串或 ``datetime.date`` 对象。
        top_n: 每个 category 收录的最大条数，默认 5。
        articles: 直接给定的文章集（如入口脚本质量过滤后的结果）；
            ``None`` 表示从 ``knowledge_dir`` 加载。

    Returns:
        当日有文章时返回 ``{"markdown": ..., "telegram": ...,
        "feishu": ...}``；当日无文章时返回提示字符串
        ``"📭 {date} 暂无新增知识条目"``。
    """
    day = _resolve_date(date)
    if articles is None:
        articles = load_articles(knowledge_dir, day)
    else:
        articles = [item for item in articles if isinstance(item, dict)]
    if not articles:
        return f"📭 {day} 暂无新增知识条目"
    articles.sort(
        key=lambda item: _to_score(item.get("relevance_score")),
        reverse=True,
    )
    groups = _group_by_category(articles, top_n)
    return {
        "markdown": _digest_markdown(groups, day),
        "telegram": _digest_telegram(groups, day),
        "feishu": _digest_feishu(groups, day),
    }


def digest_from_index(
    date: str | datetime.date | None = None,
    top_n: int = 5,
    index_path: str | Path = "knowledge/articles/index.json",
) -> list[dict[str, Any]]:
    """基于 ``index.json`` 的快速预览：只读索引取当日 Top N 标题与评分。

    不读取文章全文，适合 Bot 端“延迟加载”：先出清单，要详情再按
    ``id`` 回读 ``knowledge/articles/{id}.json``。

    Args:
        date: 统计日期；``None`` 表示今天，也接受 ``"YYYY-MM-DD"``
            字符串或 ``datetime.date`` 对象。
        top_n: 预览的最大条数，默认 5。
        index_path: 索引文件路径，默认 ``knowledge/articles/index.json``。

    Returns:
        按 ``relevance_score`` 降序的条目列表，每项含 ``id``、``title``、
        ``relevance_score``、``category``；索引缺失或损坏时返回空列表。
    """
    day = _resolve_date(date)
    path = Path(index_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[Formatter] 读取索引失败 %s：%s", path, exc)
        return []
    if not isinstance(data, list):
        logger.warning("[Formatter] 索引格式异常（根节点非列表）：%s", path)
        return []
    matched = [
        entry
        for entry in data
        if isinstance(entry, dict) and _article_day(entry) == day
    ]
    matched.sort(key=lambda e: _to_score(e.get("relevance_score")), reverse=True)
    return [
        {
            "id": entry.get("id"),
            "title": entry.get("title"),
            "relevance_score": _to_score(entry.get("relevance_score")),
            "category": entry.get("category"),
        }
        for entry in matched[:top_n]
    ]


def rebuild_index(
    knowledge_dir: str | Path = "knowledge/articles",
    index_path: str | Path | None = None,
) -> Path:
    """从文章文件重建 ``index.json`` 六字段快照。

    全量扫描 ``knowledge_dir`` 下的文章 ``*.json``（跳过索引本身与
    ``status=discarded`` 条目），
    逐篇归一化后输出 ``id`` / ``title`` / ``url`` / ``category`` /
    ``relevance_score`` / ``collected_at`` 六字段，按 ``collected_at``
    降序写入索引。索引为派生物，可随时由文章重建。

    Args:
        knowledge_dir: 文章目录，默认 ``knowledge/articles``。
        index_path: 索引输出路径；``None`` 表示 ``<knowledge_dir>/index.json``。

    Returns:
        写入的索引文件路径。

    Raises:
        OSError: 索引文件写入失败。
    """
    directory = Path(knowledge_dir)
    path = Path(index_path) if index_path is not None else directory / "index.json"
    entries: list[dict[str, Any]] = []
    for file in sorted(directory.glob("*.json")):
        if file.name == "index.json":
            continue
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[Formatter] 跳过无法解析的文章 %s：%s", file.name, exc)
            continue
        if not isinstance(data, dict):
            continue
        if data.get("status") == "discarded":
            continue
        article = _normalize_article(data)
        entries.append(
            {
                "id": article.get("id"),
                "title": article.get("title"),
                "url": article.get("url"),
                "category": article.get("category"),
                "relevance_score": _to_score(article.get("relevance_score")),
                "collected_at": article.get("collected_at"),
            }
        )
    entries.sort(key=lambda e: str(e.get("collected_at") or ""), reverse=True)
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("[Formatter] 索引已重建 %s：共 %d 条", path, len(entries))
    return path
