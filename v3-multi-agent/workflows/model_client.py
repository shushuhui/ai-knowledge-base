"""工作流层 LLM 客户端。

封装 :mod:`pipeline.model_client`，为 LangGraph 节点提供统一的
``(结果, usage)`` 接口：

- :func:`chat`：返回 ``(text, usage)``，并自动记录与检查预算。
- :func:`chat_json`：返回 ``(parsed_json, usage)``。
- :func:`get_cost_guard`：懒加载全局 :class:`CostGuard` 单例。
- :func:`accumulate_usage`：把单次用量累加到 ``KBState.cost_tracker``。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from pipeline.model_client import (  # noqa: E402
    DEFAULT_TEMPERATURE,
    LLMCallError,
    LLMConfigurationError,
    LLMError,
    LLMResponse,
    Usage,
)
from pipeline.model_client import quick_chat as _pipeline_chat  # noqa: E402
from tests.cost_guard import (  # noqa: E402
    BudgetExceededError,
    CallLimitExceededError,
    CostGuard,
)

__all__ = [
    "BudgetExceededError",
    "CallLimitExceededError",
    "CostGuard",
    "LLMCallError",
    "LLMConfigurationError",
    "LLMError",
    "LLMResponse",
    "Usage",
    "accumulate_usage",
    "chat",
    "chat_json",
    "get_cost_guard",
]

_cost_guard: CostGuard | None = None
_cost_guard_lock = threading.Lock()


def _env_positive_float(name: str, default: str) -> float:
    """读取为正浮点数的环境变量。

    Args:
        name: 环境变量名。
        default: 变量缺失时使用的默认值（字符串）。

    Returns:
        大于 0 的浮点值。

    Raises:
        ValueError: 变量不是数字或不为正数。
    """
    raw = os.getenv(name, default).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是数字，当前为 {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} 必须大于 0，当前为 {raw!r}")
    return value


def _env_positive_int(name: str, default: str) -> int:
    """读取为正整数的环境变量。

    Args:
        name: 环境变量名。
        default: 变量缺失时使用的默认值（字符串）。

    Returns:
        大于 0 的整数值。

    Raises:
        ValueError: 变量不是整数或不为正数。
    """
    raw = os.getenv(name, default).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数，当前为 {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} 必须大于 0，当前为 {raw!r}")
    return value


def get_cost_guard() -> CostGuard:
    """获取全局 :class:`CostGuard` 单例（懒加载）。

    首次调用时从环境变量读取三重熔断配置并创建实例，后续调用复用
    同一实例。双重检查加锁保证并发安全：

    - ``BUDGET_YUAN``：总预算（元），默认 ``1.0``。
    - ``DAILY_BUDGET_YUAN``：每日预算（元），默认 ``1.0``。
    - ``MAX_CALLS``：每日调用次数熔断上限，默认 ``300``。

    Returns:
        进程级共享的预算守卫。

    Raises:
        ValueError: 任一环境变量不是数字、不是整数或不为正数。
    """
    global _cost_guard
    if _cost_guard is None:
        with _cost_guard_lock:
            if _cost_guard is None:
                raw_budget = os.getenv("BUDGET_YUAN", "1.0").strip()
                try:
                    budget_yuan = float(raw_budget)
                except ValueError as exc:
                    raise ValueError(
                        f"BUDGET_YUAN 必须是数字，当前为 {raw_budget!r}"
                    ) from exc
                daily_budget = _env_positive_float("DAILY_BUDGET_YUAN", "1.0")
                max_calls = _env_positive_int("MAX_CALLS", "300")
                _cost_guard = CostGuard(
                    budget_yuan=budget_yuan,
                    daily_budget=daily_budget,
                    max_calls=max_calls,
                )
    return _cost_guard


def _record_cost(node_name: str, response: LLMResponse) -> None:
    """记录一次调用成本，并在预算或调用次数超限时抛出异常。

    Args:
        node_name: 发起调用的流水线节点名。
        response: 底层客户端返回的响应，含用量与模型名。

    Raises:
        BudgetExceededError: 累计成本或当日成本已超出预算。
        CallLimitExceededError: 当日调用次数超过熔断上限
            （:class:`BudgetExceededError` 的子类）。
    """
    guard = get_cost_guard()
    guard.record(
        node_name,
        {
            "prompt_tokens": response.usage.prompt_tokens,
            "completion_tokens": response.usage.completion_tokens,
        },
        model=response.model,
    )
    guard.check()


def chat(
    prompt: str,
    system: str | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    node_name: str = "unknown",
) -> tuple[str, Usage]:
    """发起一次文本对话。

    Args:
        prompt: 用户输入。
        system: 可选的 system 提示词。
        temperature: 采样温度，默认 0.2。
        node_name: 发起调用的节点名，用于成本归集，默认 ``"unknown"``。

    Returns:
        ``(模型返回文本, 本次 Token 用量)``。

    Raises:
        LLMError: 配置缺失或调用失败。
        BudgetExceededError: 本次调用后累计成本或当日成本超出预算。
        CallLimitExceededError: 当日调用次数超过熔断上限
            （:class:`BudgetExceededError` 的子类）。
    """
    response = _pipeline_chat(prompt, system=system, temperature=temperature)
    _record_cost(node_name, response)
    return response.content, response.usage


def _parse_json_object(text: str) -> dict[str, Any]:
    """从可能带代码围栏的文本中解析 JSON 对象。

    Args:
        text: 模型返回的原始文本。

    Returns:
        解析后的 JSON 对象。

    Raises:
        ValueError: 文本中没有合法 JSON 对象。
    """
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = [
            line for line in cleaned.splitlines() if not line.strip().startswith("```")
        ]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("响应中未找到 JSON 对象")
    payload = json.loads(cleaned[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("JSON 顶层不是对象")
    return payload


def chat_json(
    prompt: str,
    system: str | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    node_name: str = "unknown",
) -> tuple[dict[str, Any], Usage]:
    """发起一次对话并把响应解析为 JSON 对象。

    Args:
        prompt: 用户输入。
        system: 可选的 system 提示词。
        temperature: 采样温度，默认 0.2。
        node_name: 发起调用的节点名，透传给 :func:`chat`。

    Returns:
        ``(parsed_json, 本次 Token 用量)``。

    Raises:
        LLMError: 配置缺失或调用失败。
        ValueError: 响应不是合法 JSON 对象。
        BudgetExceededError: 本次调用后累计成本或当日成本超出预算。
        CallLimitExceededError: 当日调用次数超过熔断上限
            （:class:`BudgetExceededError` 的子类）。
    """
    text, usage = chat(
        prompt,
        system=system,
        temperature=temperature,
        node_name=node_name,
    )
    return _parse_json_object(text), usage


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


def _usage_values(usage: Usage | Mapping[str, Any] | None) -> tuple[int, int, int]:
    """提取输入、输出与总 Token 数。

    Args:
        usage: :class:`Usage`、字典或 ``None``。

    Returns:
        ``(prompt_tokens, completion_tokens, total_tokens)``。
    """
    if usage is None:
        return 0, 0, 0
    if isinstance(usage, Mapping):
        prompt_tokens = _as_int(usage.get("prompt_tokens"))
        completion_tokens = _as_int(usage.get("completion_tokens"))
        total_tokens = _as_int(usage.get("total_tokens"))
    else:
        prompt_tokens = _as_int(usage.prompt_tokens)
        completion_tokens = _as_int(usage.completion_tokens)
        total_tokens = _as_int(usage.total_tokens)
    if total_tokens == 0:
        total_tokens = prompt_tokens + completion_tokens
    return prompt_tokens, completion_tokens, total_tokens


def accumulate_usage(
    tracker: dict[str, Any],
    usage: Usage | Mapping[str, Any] | None,
) -> dict[str, Any]:
    """把一次 LLM 调用的 Token 用量累加到追踪字典。

    累加后字典固定包含 ``calls``、``prompt_tokens``、
    ``completion_tokens`` 与 ``total_tokens`` 四个字段。

    Args:
        tracker: 待更新的追踪字典，原地修改。
        usage: 单次调用用量。

    Returns:
        更新后的同一追踪字典。

    Raises:
        TypeError: ``tracker`` 不是字典。
    """
    if not isinstance(tracker, dict):
        raise TypeError("tracker 必须是 dict")
    prompt_tokens, completion_tokens, total_tokens = _usage_values(usage)
    tracker["calls"] = _as_int(tracker.get("calls")) + 1
    tracker["prompt_tokens"] = _as_int(tracker.get("prompt_tokens")) + prompt_tokens
    tracker["completion_tokens"] = (
        _as_int(tracker.get("completion_tokens")) + completion_tokens
    )
    tracker["total_tokens"] = _as_int(tracker.get("total_tokens")) + total_tokens
    return tracker
