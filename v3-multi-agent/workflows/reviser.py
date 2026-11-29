"""按审核反馈定向修正分析结果的节点。

读取 ``state["analyses"]`` 与 ``state["review_feedback"]``，把反馈注入
提示词后调用 LLM 返回修改后的列表；只覆盖摘要、正文与标签，并保留原有
元数据。输入为空或调用失败时返回空更新，不阻塞流程。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from workflows.model_client import (  # noqa: E402
    LLMError,
    accumulate_usage,
    chat_json,
)
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_TEMPERATURE = 0.4
_MAX_TAGS = 5
_TAG_RE = re.compile(r"[^a-z0-9-]")

_REVISE_SYSTEM_PROMPT = (
    "你是知识库编辑。请严格依据审核反馈修改分析条目，不得编造事实、"
    "数据或链接；保留所有元数据，只输出一个 JSON 对象。"
)
_REVISE_PROMPT_TEMPLATE = """请根据审核反馈修改下面的分析条目。

审核反馈：
{feedback}

修改要求：
- 保持 id、source、source_url 等元数据不变；
- 只修改 summary、content、tags 三个字段；
- summary 不超过 100 字，content 为不少于 200 字的中文 Markdown；
- tags 为 1-5 个小写 kebab-case 标签；
- 不得引入原始信息之外的事实。

只输出 JSON：
{{"analyses": [{{"id": "gh-123", "summary": "...",
  "content": "...", "tags": ["..."]}}]}}

原始 analyses：
{payload}"""


def _clean_tag(value: Any) -> str:
    """把标签清洗为小写 kebab-case。

    Args:
        value: 原始标签。

    Returns:
        清洗后的标签。
    """
    tag = str(value).strip().lower()
    tag = re.sub(r"[\s_]+", "-", tag)
    tag = _TAG_RE.sub("", tag)
    tag = re.sub(r"-{2,}", "-", tag)
    return tag.strip("-")


def _normalize_tags(value: Any) -> list[str]:
    """清洗并去重标签列表。

    Args:
        value: 模型返回的 ``tags``。

    Returns:
        最多 5 个合法标签；无有效值时为原样空列表。
    """
    tags: list[str] = []
    if isinstance(value, list):
        for raw in value:
            tag = _clean_tag(raw)
            if tag and tag not in tags:
                tags.append(tag)
            if len(tags) >= _MAX_TAGS:
                break
    return tags


def _merge_analysis(
    original: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """用模型返回的字段覆盖原条目，并规范化可编辑字段。

    Args:
        original: 原始分析摘要。
        candidate: 模型返回的修改结果。

    Returns:
        合并后的分析摘要。
    """
    merged = {**original, **candidate}
    summary = " ".join(str(merged.get("summary") or "").split())
    if summary:
        merged["summary"] = summary[:100]
    else:
        merged["summary"] = original.get("summary", "")

    content = str(merged.get("content") or "").strip()
    if not content:
        merged["content"] = original.get("content", "")

    tags = _normalize_tags(merged.get("tags"))
    if tags:
        merged["tags"] = tags
    else:
        merged["tags"] = list(original.get("tags") or [])
    return merged


def _apply_revisions(
    analyses: Sequence[Mapping[str, Any]],
    improved: Any,
) -> list[dict[str, Any]]:
    """按 id（回退到位置）合并模型返回的修改结果。

    Args:
        analyses: 原始分析列表。
        improved: 模型返回的 ``analyses`` 字段。

    Returns:
        与原始顺序一致、元数据完整的分析列表。
    """
    candidates = (
        [item for item in improved if isinstance(item, Mapping)]
        if isinstance(improved, list)
        else []
    )
    by_id: dict[str, Mapping[str, Any]] = {}
    for candidate in candidates:
        candidate_id = candidate.get("id")
        if isinstance(candidate_id, str) and candidate_id not in by_id:
            by_id[candidate_id] = candidate

    merged: list[dict[str, Any]] = []
    for index, original in enumerate(analyses):
        original_id = original.get("id")
        candidate = by_id.get(original_id) if isinstance(original_id, str) else None
        if candidate is None and index < len(candidates):
            candidate = candidates[index]
        if candidate is None:
            merged.append(dict(original))
        else:
            merged.append(_merge_analysis(original, candidate))
    return merged


def revise_node(state: KBState) -> dict[str, Any]:
    """根据审核反馈调用 LLM 修正全部分析条目。

    Args:
        state: 当前工作流状态。

    Returns:
        修改成功时返回 ``{"analyses": [...], "cost_tracker": {...}}``；
        ``analyses`` 或 ``review_feedback`` 为空、或调用失败时返回 ``{}``。
    """
    analyses = state.get("analyses") or []
    feedback = str(state.get("review_feedback") or "").strip()
    if not isinstance(analyses, list) or not analyses or not feedback:
        logger.info("[Reviser] 缺少 analyses 或 feedback，跳过修正")
        return {}

    logger.info("[Reviser] 开始按反馈修正 %d 条分析", len(analyses))
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    prompt = _REVISE_PROMPT_TEMPLATE.format(
        feedback=feedback,
        payload=json.dumps(analyses, ensure_ascii=False, indent=2),
    )
    try:
        payload, usage = chat_json(
            prompt,
            system=_REVISE_SYSTEM_PROMPT,
            temperature=_TEMPERATURE,
            node_name="revise",
        )
    except (LLMError, ValueError, OSError) as exc:
        logger.warning("[Reviser] LLM 修正失败，保留原分析：%s", exc)
        return {}
    accumulate_usage(tracker, usage)

    improved = _apply_revisions(
        [item for item in analyses if isinstance(item, Mapping)],
        payload.get("analyses"),
    )
    logger.info("[Reviser] 修正完成：%d 条", len(improved))
    return {"analyses": improved, "cost_tracker": tracker}


__all__ = ["revise_node"]
