"""Analyzer 节点：用 LLM 为每条采集数据生成中文摘要、标签与质量评分。

读取 ``state["sources"]``，逐个调用 LLM 生成结构化分析摘要，写入
``state["analyses"]``；单条失败只跳过该条，不中断整批。
"""

from __future__ import annotations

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

from workflows.common import (  # noqa: E402
    _PROMPT_VERSION,
    _article_id,
    _coerce_score,
    _ensure_content,
    _load_tag_vocabulary,
    _normalize_summary,
    _normalize_tags,
    _now_iso,
)
from workflows.model_client import (  # noqa: E402
    LLMError,
    accumulate_usage,
    chat_json,
)
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_ANALYSIS_SYSTEM_PROMPT = (
    "你是严谨的 AI 技术知识库分析助手。只能依据给定信息分析，"
    "不得编造功能、数据或来源。只输出一个 JSON 对象。"
)
_ANALYSIS_PROMPT_TEMPLATE = """请分析下面的 GitHub 仓库，并只输出一个 JSON 对象。

输出字段：
- summary：不超过 100 字的中文摘要；
- content：不少于 200 字的中文 Markdown 正文，包含概述、技术亮点、适用场景；
- tags：1-5 个受控标签，只能从词表选择；
- quality_score：0.0-1.0 之间的数字，表示内容质量与可信度；
- score_reason：一句基于事实的评分理由。

受控标签词表：{tags}

待分析仓库：
{payload}"""


def _build_analysis_prompt(item: Mapping[str, Any], vocabulary: set[str]) -> str:
    """构造单条仓库的分析提示词。

    Args:
        item: 采集摘要。
        vocabulary: 受控标签词表。

    Returns:
        用户提示词。
    """
    tag_list = ", ".join(sorted(vocabulary)) or "llm"
    payload = json.dumps(dict(item), ensure_ascii=False, indent=2)
    return _ANALYSIS_PROMPT_TEMPLATE.format(tags=tag_list, payload=payload)


def _build_analysis(
    item: Mapping[str, Any],
    payload: Mapping[str, Any],
    vocabulary: set[str],
) -> dict[str, Any]:
    """把 LLM 分析结果组装为结构化分析摘要。

    Args:
        item: 采集摘要。
        payload: LLM 返回的 JSON。
        vocabulary: 受控标签词表。

    Returns:
        分析摘要，包含保存文章所需的字段。

    Raises:
        ValueError: 来源、URL 或摘要非法。
    """
    source = str(item.get("source") or "github_trending")
    source_url = str(item.get("source_url") or "").strip()
    if not source_url.startswith(("http://", "https://")):
        raise ValueError("source_url 不是 http(s) URL")
    article_id = _article_id(source, str(item.get("source_item_id") or ""))
    title = " ".join(str(item.get("title") or "").split()) or article_id
    summary = _normalize_summary(payload.get("summary"))
    tags = _normalize_tags(payload.get("tags"), vocabulary)
    quality_score = _coerce_score(payload.get("quality_score"))
    content = _ensure_content(
        payload.get("content"),
        summary=summary,
        title=title,
        tags=tags,
        quality_score=quality_score,
    )
    analysis: dict[str, Any] = {
        "id": article_id,
        "source": source,
        "source_item_id": str(item.get("source_item_id")),
        "title": title,
        "source_url": source_url,
        "summary": summary,
        "content": content,
        "tags": tags,
        "quality_score": round(quality_score, 3),
        "collected_at": str(item.get("collected_at") or _now_iso()),
        "analyzed_at": _now_iso(),
        "model": os.getenv("LLM_MODEL") or "deepseek-flash",
        "prompt_version": _PROMPT_VERSION,
    }
    if isinstance(item.get("author"), str) and item["author"]:
        analysis["author"] = item["author"]
    score = item.get("score")
    if isinstance(score, int) and not isinstance(score, bool) and score >= 0:
        analysis["score"] = score
    return analysis


def analyze_node(state: KBState) -> dict[str, Any]:
    """用 LLM 为每条采集数据生成中文摘要、标签与质量评分。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"analyses": [...], "cost_tracker": {...}}``。
    """
    sources = state.get("sources") or []
    logger.info("[Analyze] 开始分析 %d 条", len(sources))
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    vocabulary = _load_tag_vocabulary()
    analyses: list[dict[str, Any]] = []

    for index, item in enumerate(sources, start=1):
        if not isinstance(item, Mapping):
            continue
        logger.info("[Analyze] 第 %d/%d 条：%s", index, len(sources), item.get("title"))
        prompt = _build_analysis_prompt(item, vocabulary)
        try:
            payload, usage = chat_json(
                prompt,
                system=_ANALYSIS_SYSTEM_PROMPT,
                node_name="analyze",
            )
        except (LLMError, ValueError, OSError) as exc:
            logger.error("[Analyze] LLM 分析失败，跳过：%s", exc)
            continue
        accumulate_usage(tracker, usage)
        try:
            analysis = _build_analysis(item, payload, vocabulary)
        except ValueError as exc:
            logger.error("[Analyze] 分析结果非法，跳过：%s", exc)
            continue
        analyses.append(analysis)

    logger.info("[Analyze] 分析完成：%d/%d 条成功", len(analyses), len(sources))
    return {"analyses": analyses, "cost_tracker": tracker}


__all__ = ["analyze_node"]
