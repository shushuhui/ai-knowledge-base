"""Planner Agent：根据目标采集量选择采集与审核策略。

三档策略由目标条数决定：

- ``lite``：目标 < 10，小批量、高相关性阈值、少审核轮次；
- ``standard``：10 <= 目标 < 20，覆盖度与成本平衡；
- ``full``：目标 >= 20，放宽单源上限与相关性阈值，允许更多审核轮次。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_TARGET_ENV = "PLANNER_TARGET_COUNT"
_DEFAULT_TARGET_COUNT = 10


def _coerce_target_count(value: Any) -> int:
    """把目标条数归一化为正整数。

    Args:
        value: 环境变量字符串或调用方传入的值。

    Returns:
        正整数；无法解析或非正数时返回默认值。
    """
    if value is None:
        return _DEFAULT_TARGET_COUNT
    try:
        target = int(str(value).strip())
    except (TypeError, ValueError):
        logger.warning(
            "[Planner] 非法目标条数 %r，回退默认 %d", value, _DEFAULT_TARGET_COUNT
        )
        return _DEFAULT_TARGET_COUNT
    if target <= 0:
        logger.warning(
            "[Planner] 目标条数必须为正数，回退默认 %d", _DEFAULT_TARGET_COUNT
        )
        return _DEFAULT_TARGET_COUNT
    return target


def _target_count_from_env() -> int:
    """从 ``PLANNER_TARGET_COUNT`` 读取目标条数。

    Returns:
        正整数；未设置或非法时返回默认值 10。
    """
    return _coerce_target_count(os.getenv(_TARGET_ENV))


def plan_strategy(target_count: int | None = None) -> dict[str, Any]:
    """根据目标采集量返回采集与审核策略。

    Args:
        target_count: 目标采集条数；为 ``None`` 时读取环境变量
            ``PLANNER_TARGET_COUNT``，未设置则默认 10。

    Returns:
        包含 ``per_source_limit``、``relevance_threshold``、
        ``max_iterations`` 与 ``rationale`` 的策略字典。
    """
    target = (
        _target_count_from_env()
        if target_count is None
        else _coerce_target_count(target_count)
    )
    if target < 10:
        return {
            "per_source_limit": 5,
            "relevance_threshold": 0.7,
            "max_iterations": 1,
            "rationale": (
                "目标量较小，限制单源条数并提高相关性阈值，减少无效分析与调用成本。"
            ),
        }
    if target < 20:
        return {
            "per_source_limit": 10,
            "relevance_threshold": 0.5,
            "max_iterations": 2,
            "rationale": "中等目标量，在覆盖度、质量与调用成本之间取平衡。",
        }
    return {
        "per_source_limit": 20,
        "relevance_threshold": 0.4,
        "max_iterations": 3,
        "rationale": (
            "目标量较大，放宽单源上限与相关性阈值，并允许更多审核轮次以提升覆盖。"
        ),
    }


def planner_node(state: KBState) -> dict[str, Any]:
    """LangGraph 节点：生成策略计划并写入状态。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"plan": plan}``，其中 plan 为 :func:`plan_strategy` 的结果。
    """
    plan = plan_strategy()
    logger.info(
        "[Planner] per_source_limit=%d relevance_threshold=%.2f max_iterations=%d",
        plan["per_source_limit"],
        plan["relevance_threshold"],
        plan["max_iterations"],
    )
    return {"plan": plan}


__all__ = ["plan_strategy", "planner_node"]
