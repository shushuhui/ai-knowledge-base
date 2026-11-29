"""LLM 审核节点。

审核对象是 ``state["analyses"]`` 中的前 5 条结构化分析结果，按五个维度
各打 1-10 分，再由代码按固定权重重算加权总分，避免信任模型算术。
加权总分 ``>= 7.0`` 视为通过；LLM 调用失败时自动通过，不阻塞流程。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import sys
from collections.abc import Mapping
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

_DIMENSION_WEIGHTS: dict[str, float] = {
    "summary_quality": 0.25,
    "technical_depth": 0.25,
    "relevance": 0.20,
    "originality": 0.15,
    "formatting": 0.15,
}
REVIEWER_PASS_THRESHOLD = 7.0
_MAX_ANALYSES = 5
_TEMPERATURE = 0.1
_MAX_CONTENT_CHARS = 1200

_REVIEW_SYSTEM_PROMPT = (
    "你是严格的知识库质量审核员。只依据给定的计划与分析内容评分，"
    "不得编造事实。只输出一个 JSON 对象。"
)
_REVIEW_PROMPT_TEMPLATE = """请审核下面的知识条目分析结果。

审核目标（plan）：
{plan}

评分维度（每维 1-10 分）：
- summary_quality：摘要是否准确、精炼、信息密度高；
- technical_depth：是否覆盖关键技术细节、权衡与适用场景；
- relevance：是否与审核目标高度相关；
- originality：是否提供独特信息，而非泛泛复述；
- formatting：标签、结构、Markdown 是否规范一致。

权重（仅供评分参考，最终总分由程序按固定权重重算）：
summary_quality=25%，technical_depth=25%，relevance=20%，
originality=15%，formatting=15%。

feedback 必须具体、可执行；通过时也请指出可改进点。

只输出 JSON：
{{"scores": {{"summary_quality": 0, "technical_depth": 0,
  "relevance": 0, "originality": 0, "formatting": 0}},
  "feedback": "具体反馈"}}

待审核条目：
{payload}"""


def _as_int(value: Any) -> int:
    """把任意值尽力转换为非负整数。

    Args:
        value: 待转换的值。

    Returns:
        非负整数；无法转换或为负数时返回 ``0``。
    """
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _max_iterations(state: KBState) -> int:
    """读取 ``plan.max_iterations``，作为审核内部兜底。

    Args:
        state: 当前工作流状态。

    Returns:
        正整数上限；缺失或非法时返回 3。
    """
    plan = state.get("plan") or {}
    if not isinstance(plan, Mapping):
        return 3
    try:
        value = int(plan.get("max_iterations", 3))
    except (TypeError, ValueError):
        return 3
    return value if value > 0 else 3


def _dimension_score(value: Any) -> float:
    """把单维评分归一化到 0.0-10.0。

    Args:
        value: 模型返回的单维评分。

    Returns:
        合法评分；缺失或无法解析时返回 ``0.0``。
    """
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match is None:
            return 0.0
        value = match.group(0)
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(10.0, score))


def _weighted_total(scores: Mapping[str, float]) -> float:
    """按固定权重计算加权总分。

    Args:
        scores: 五个维度的 0-10 分。

    Returns:
        0-10 的加权总分。
    """
    return sum(
        scores.get(dimension, 0.0) * weight
        for dimension, weight in _DIMENSION_WEIGHTS.items()
    )


def _plan_text(plan: Any) -> str:
    """把计划字段转为可读文本。

    Args:
        plan: 计划字符串或结构化对象。

    Returns:
        用于提示词的文本。
    """
    if isinstance(plan, str):
        return plan.strip() or "未提供"
    if plan is None:
        return "未提供"
    if isinstance(plan, Mapping) and not plan:
        return "未提供"
    try:
        return json.dumps(plan, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(plan)


def _compact_analyses(analyses: list[Mapping[str, Any]]) -> str:
    """构造审核用的分析摘要 JSON。

    Args:
        analyses: 待审核分析列表。

    Returns:
        仅含审核所需字段的 JSON 字符串。
    """
    compact = [
        {
            "id": analysis.get("id"),
            "title": analysis.get("title"),
            "summary": analysis.get("summary"),
            "tags": analysis.get("tags"),
            "content": str(analysis.get("content") or "")[:_MAX_CONTENT_CHARS],
        }
        for analysis in analyses
    ]
    return json.dumps(compact, ensure_ascii=False, indent=2)


def review_node(state: KBState) -> dict[str, Any]:
    """审核前 5 条分析结果，代码重算加权总分并决定是否通过。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"review_passed": bool, "review_feedback": str,
        "iteration": int, "cost_tracker": {...}}``。
    """
    iteration = _as_int(state.get("iteration"))
    next_iteration = iteration + 1
    analyses = state.get("analyses") or []
    selected = [analysis for analysis in analyses if isinstance(analysis, Mapping)][
        :_MAX_ANALYSES
    ]
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    logger.info(
        "[Reviewer] 第 %d 轮审核，候选 %d 条，审核 %d 条",
        next_iteration,
        len(analyses),
        len(selected),
    )
    if not selected:
        logger.info("[Reviewer] 没有待审核分析，自动通过")
        return {
            "review_passed": True,
            "review_feedback": "",
            "iteration": next_iteration,
            "cost_tracker": tracker,
        }
    max_iterations = _max_iterations(state)
    if iteration >= max_iterations:
        feedback = f"已达到 {max_iterations} 轮审核上限，转人工复核。"
        logger.warning("[Reviewer] %s", feedback)
        return {
            "review_passed": False,
            "review_feedback": feedback,
            "iteration": next_iteration,
            "cost_tracker": tracker,
        }

    prompt = _REVIEW_PROMPT_TEMPLATE.format(
        plan=_plan_text(state.get("plan")),
        payload=_compact_analyses(selected),
    )
    try:
        payload, usage = chat_json(
            prompt,
            system=_REVIEW_SYSTEM_PROMPT,
            temperature=_TEMPERATURE,
            node_name="review",
        )
    except (LLMError, ValueError, OSError) as exc:
        logger.warning("[Reviewer] LLM 调用失败，自动通过：%s", exc)
        return {
            "review_passed": True,
            "review_feedback": "",
            "iteration": next_iteration,
            "cost_tracker": tracker,
        }
    accumulate_usage(tracker, usage)

    raw_scores = payload.get("scores")
    scores = {
        dimension: _dimension_score(
            raw_scores.get(dimension) if isinstance(raw_scores, Mapping) else None
        )
        for dimension in _DIMENSION_WEIGHTS
    }
    weighted_total = _weighted_total(scores)
    passed = weighted_total >= REVIEWER_PASS_THRESHOLD
    feedback = str(payload.get("feedback") or "").strip()
    if not passed and not feedback:
        feedback = "请提升摘要信息密度、技术深度与目标相关性，并统一标签格式。"

    score_text = ", ".join(
        f"{dimension}={scores[dimension]:g}" for dimension in _DIMENSION_WEIGHTS
    )
    logger.info(
        "[Reviewer] 通过=%s 加权总分=%.2f %s",
        passed,
        weighted_total,
        score_text,
    )
    return {
        "review_passed": passed,
        "review_feedback": "" if passed else feedback,
        "iteration": next_iteration,
        "cost_tracker": tracker,
    }
