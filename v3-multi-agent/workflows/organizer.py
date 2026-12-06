"""Organizer 节点：过滤阈值由 ``state["plan"]["relevance_threshold"]`` 控制。

过滤低分条目、按 URL 去重、对 PII 掩码，并在有审核反馈时做定向修正，
最后把分析摘要转换为符合 article 契约的文章对象。默认阈值 0.5。
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from tests.security import filter_output  # noqa: E402
from workflows.common import (  # noqa: E402
    _PROMPT_VERSION,
    _article_id,
    _as_int,
    _coerce_score,
    _ensure_content,
    _load_tag_vocabulary,
    _normalize_summary,
    _normalize_tags,
    _now_iso,
    _plan_float,
)
from workflows.model_client import (  # noqa: E402
    LLMError,
    accumulate_usage,
    chat_json,
)
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_DEFAULT_RELEVANCE_THRESHOLD = 0.5

_REVISION_SYSTEM_PROMPT = (
    "你是知识库编辑。请严格依据审核反馈做定向修改，"
    "不得引入来源中没有的信息。只输出一个 JSON 对象。"
)
_REVISION_PROMPT_TEMPLATE = """审核未通过，请根据反馈定向修改下面的知识条目。

审核反馈：
{feedback}

修改要求：
- 保留事实与来源，不得编造；
- summary 不超过 100 字；
- content 为不少于 200 字的中文 Markdown；
- tags 为 1-5 个受控标签，只能从词表选择。

受控标签词表：{tags}

待修改条目：
{payload}

只输出 JSON：{{"summary": "...", "content": "...", "tags": ["..."]}}"""


def _revise_with_feedback(
    record: Mapping[str, Any],
    feedback: str,
    vocabulary: set[str],
    tracker: dict[str, Any],
) -> dict[str, Any]:
    """根据审核反馈让 LLM 定向修改单条分析结果。

    Args:
        record: 分析摘要。
        feedback: 审核反馈。
        vocabulary: 受控标签词表。
        tracker: Token 用量追踪字典，原地累加。

    Returns:
        修改后的分析摘要；调用或解析失败时返回原记录。
    """
    payload = json.dumps(
        {
            "title": record.get("title"),
            "source_url": record.get("source_url"),
            "summary": record.get("summary"),
            "content": record.get("content"),
            "tags": record.get("tags"),
        },
        ensure_ascii=False,
        indent=2,
    )
    prompt = _REVISION_PROMPT_TEMPLATE.format(
        feedback=feedback,
        tags=", ".join(sorted(vocabulary)) or "llm",
        payload=payload,
    )
    try:
        revised, usage = chat_json(
            prompt,
            system=_REVISION_SYSTEM_PROMPT,
            node_name="organize",
        )
    except (LLMError, ValueError, OSError) as exc:
        logger.warning("[Organize] 定向修改失败，保留原文：%s", exc)
        return dict(record)
    accumulate_usage(tracker, usage)

    updated = dict(record)
    with contextlib.suppress(ValueError):
        updated["summary"] = _normalize_summary(revised.get("summary"))
    raw_content = str(revised.get("content") or "").strip()
    if raw_content:
        updated["content"] = _ensure_content(
            raw_content,
            summary=str(updated.get("summary") or ""),
            title=str(updated.get("title") or ""),
            tags=list(updated.get("tags") or []),
            quality_score=_coerce_score(updated.get("quality_score")),
        )
    raw_tags = revised.get("tags")
    if isinstance(raw_tags, list) and raw_tags:
        updated["tags"] = _normalize_tags(raw_tags, vocabulary)
    return updated


def _to_article(record: Mapping[str, Any], *, reviewed: bool) -> dict[str, Any]:
    """把分析摘要转换为符合 article 契约的文章对象。

    Args:
        record: 分析摘要。
        reviewed: 是否已通过审核；为真时设置 ``status=reviewed``。

    Returns:
        仅含 schema 允许字段的文章字典。

    Raises:
        ValueError: 缺少必要字段或字段非法。
    """
    source = str(record.get("source") or "github_trending")
    source_item_id = str(record.get("source_item_id") or "")
    article_id = str(record.get("id") or _article_id(source, source_item_id))
    title = " ".join(str(record.get("title") or "").split())
    source_url = str(record.get("source_url") or "").strip()
    summary = _normalize_summary(record.get("summary"))
    if not title:
        raise ValueError("标题为空")
    if not source_url.startswith(("http://", "https://")):
        raise ValueError("source_url 不是 http(s) URL")
    tags = _normalize_tags(record.get("tags"), _load_tag_vocabulary())
    quality_score = _coerce_score(record.get("quality_score"))
    content = _ensure_content(
        record.get("content"),
        summary=summary,
        title=title,
        tags=tags,
        quality_score=quality_score,
    )
    article: dict[str, Any] = {
        "id": article_id,
        "title": title,
        "source": source,
        "source_url": source_url,
        "summary": summary,
        "content": content,
        "tags": tags,
        "status": "reviewed" if reviewed else "analyzed",
        "source_item_id": source_item_id,
        "collected_at": str(record.get("collected_at") or _now_iso()),
        "analyzed_at": str(record.get("analyzed_at") or _now_iso()),
        "model": str(record.get("model") or os.getenv("LLM_MODEL") or "deepseek-flash"),
        "prompt_version": str(record.get("prompt_version") or _PROMPT_VERSION),
    }
    if reviewed:
        article["reviewed_at"] = _now_iso()
    if isinstance(record.get("author"), str) and record["author"]:
        article["author"] = record["author"]
    score = record.get("score")
    if isinstance(score, int) and not isinstance(score, bool) and score >= 0:
        article["score"] = score
    return article


def _normalize_url(value: Any) -> str:
    """生成用于 URL 去重的规范化键。

    Args:
        value: 原始 URL。

    Returns:
        去空白、去末尾斜杠并转小写的 URL；为空时返回空字符串。
    """
    return str(value or "").strip().rstrip("/").lower()


def _mask_pii_fields(
    record: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """对条目的标题、摘要与正文做 PII 掩码。

    在 :func:`_to_article` 之前调用，确保掩码后的文本仍受摘要 100 字、
    正文 200 字等契约约束。

    Args:
        record: 分析摘要（可含 ``title`` / ``summary`` / ``content``）。

    Returns:
        ``(masked_record, detection_count)``，不修改入参。
    """
    masked = dict(record)
    total_detections = 0
    for field in ("summary", "content", "title"):
        value = masked.get(field)
        if not isinstance(value, str):
            continue
        filtered, detections = filter_output(value, mask=True)
        masked[field] = filtered
        total_detections += len(detections)
        if detections:
            pii_types = sorted({item["type"] for item in detections})
            logger.warning(
                "[Security] %s %s 掩码 PII %d 处：%s",
                masked.get("id", "?"),
                field,
                len(detections),
                pii_types,
            )
    return masked, total_detections


def organize_node(state: KBState) -> dict[str, Any]:
    """过滤低分条目、按 URL 去重，并按审核反馈定向修正。

    Args:
        state: 当前工作流状态，读取 ``plan.relevance_threshold`` 作为过滤门槛。

    Returns:
        ``{"articles": [...], "cost_tracker": {...}}``。
    """
    analyses = state.get("analyses") or []
    feedback = str(state.get("review_feedback") or "").strip()
    iteration = _as_int(state.get("iteration"))
    threshold = _plan_float(state, "relevance_threshold", _DEFAULT_RELEVANCE_THRESHOLD)
    logger.info(
        "[Organize] 开始整理 %d 条，iteration=%d，has_feedback=%s，threshold=%.2f",
        len(analyses),
        iteration,
        bool(feedback),
        threshold,
    )
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    vocabulary = _load_tag_vocabulary()
    articles: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    total_pii = 0

    for record in analyses:
        if not isinstance(record, Mapping):
            continue
        quality_score = _coerce_score(record.get("quality_score"))
        if quality_score < threshold:
            logger.info(
                "[Organize] 过滤低分条目 %s：%.2f",
                record.get("id"),
                quality_score,
            )
            continue
        current = dict(record)
        current["quality_score"] = quality_score
        if iteration > 0 and feedback:
            current = _revise_with_feedback(current, feedback, vocabulary, tracker)
        current, detection_count = _mask_pii_fields(current)
        total_pii += detection_count
        url_key = _normalize_url(current.get("source_url"))
        if not url_key or url_key in seen_urls:
            logger.info("[Organize] 跳过重复 URL：%s", current.get("source_url"))
            continue
        try:
            article = _to_article(current, reviewed=False)
        except ValueError as exc:
            logger.warning("[Organize] 转换为文章失败：%s", exc)
            continue
        seen_urls.add(url_key)
        articles.append(article)

    if total_pii:
        logger.warning("[Security] organize 阶段共掩码 %d 处 PII", total_pii)
    logger.info("[Organize] 整理完成：%d 篇", len(articles))
    return {"articles": articles, "cost_tracker": tracker}


__all__ = ["organize_node"]
