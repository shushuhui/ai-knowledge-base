"""Planner 计划模式：目标分解 + 计划校验的规划闭环。

规划分三步：

1. Planner Agent 根据目标输出 JSON 计划（整体思路 + 步骤列表）。
2. 本地校验步骤结构：去空补 ``id``、丢弃非法项、截断到 ``max_steps``。
3. LLM 不可用或输出无法解析时回退单步计划，保证总能返回可执行计划。

与 ``workflows/planner.py`` 的分工：本模块是通用的目标分解模式
（Router / Supervisor / Planner 三模式之一）；知识库流水线的采集策略
规划（lite / standard / full 三档）由 ``workflows.planner.plan_strategy``
负责，二者职责不同、互不替代。

统一入口为 :func:`plan`，返回包含 ``goal``、``rationale``、``steps``
以及可选 ``warning`` 的字典。
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from pipeline.model_client import LLMError, chat

logger = logging.getLogger(__name__)

DEFAULT_MAX_STEPS = 7

_PLANNER_SYSTEM_PROMPT = (
    "你是严谨的任务规划 Planner。请把目标分解为可执行的步骤计划，"
    "只依据任务中给出的信息规划，不得编造事实、数据或链接。"
    "只输出一个 JSON 对象，不要输出多余文字。"
)

_PLANNER_PROMPT_TEMPLATE = """请把下面的目标分解为 {max_steps} 步以内的执行计划，并输出 JSON。

目标：
{goal}

规划要求：
1. 步骤按执行顺序排列，每步可独立执行并有明确产出。
2. 步骤数量不超过 {max_steps} 步，宁少勿滥。
3. rationale 用一句话说明整体规划思路。

只输出 JSON（不要 Markdown 代码围栏）：
{{"goal": "原目标", "rationale": "整体规划思路", "steps": [
  {{"title": "步骤标题", "detail": "做什么、产出什么"}}]}}"""


def _response_text(response: Any) -> str:
    """从多种 LLM 返回形态中提取文本。

    Args:
        response: 可能是 ``(text, usage)`` 元组、``LLMResponse``、
            字符串或字典。

    Returns:
        提取到的文本内容。
    """
    if isinstance(response, tuple):
        if not response:
            return ""
        return _response_text(response[0])
    if isinstance(response, str):
        return response
    content = getattr(response, "content", None)
    if content is not None:
        return str(content)
    if isinstance(response, dict) and response.get("content") is not None:
        return str(response["content"])
    return str(response)


def _parse_json_object(text: str) -> dict[str, Any]:
    """从可能带代码围栏的文本中解析 JSON 对象。

    Args:
        text: 模型返回的原始文本。

    Returns:
        解析后的 JSON 字典。

    Raises:
        ValueError: 文本中找不到合法 JSON 对象。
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
        raise ValueError("JSON 顶层不是对象")  # noqa: TRY004  # 格式/形状错误按 PEP 8 归 ValueError
    return payload


def _fallback_plan(goal: str, warning: str) -> dict[str, Any]:
    """构造回退单步计划。

    Args:
        goal: 原始目标。
        warning: 降级原因，写入结果的 ``warning`` 字段。

    Returns:
        仅含一个可执行步骤的计划字典。
    """
    return {
        "goal": goal,
        "rationale": "规划降级：未能生成多步计划，请直接执行原始目标。",
        "steps": [{"id": 1, "title": "执行原始目标", "detail": goal}],
        "warning": warning,
    }


def _coerce_steps(
    payload: dict[str, Any], max_steps: int
) -> tuple[list[dict[str, Any]], str | None]:
    """把模型返回的步骤列表归一化为标准结构。

    丢弃缺少 ``title`` 的非法步骤，为保留步骤补 ``id``，并截断到
    ``max_steps``。

    Args:
        payload: 模型返回的计划 JSON 字典。
        max_steps: 步骤数上限。

    Returns:
        ``(steps, warning)``；steps 中每项含 ``id`` / ``title`` /
        ``detail``，warning 仅在丢弃或截断时出现，否则为 ``None``。
    """
    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list):
        return [], "计划中缺少合法步骤列表。"

    steps: list[dict[str, Any]] = []
    dropped = 0
    for item in raw_steps:
        if not isinstance(item, dict):
            dropped += 1
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            dropped += 1
            continue
        detail = str(item.get("detail") or "").strip()
        steps.append({"id": len(steps) + 1, "title": title, "detail": detail})

    warnings: list[str] = []
    if dropped:
        warnings.append(f"已丢弃 {dropped} 个非法步骤")
    if len(steps) > max_steps:
        steps = steps[:max_steps]
        warnings.append(f"步骤数超过上限 {max_steps}，已截断")
    return steps, "；".join(warnings) or None


def plan(goal: str, max_steps: int = DEFAULT_MAX_STEPS) -> dict[str, Any]:
    """把目标分解为可执行步骤计划。

    首选 LLM 生成计划并本地校验；LLM 失败或输出无法解析时回退为
    单步计划，并在 ``warning`` 中说明降级原因。

    Args:
        goal: 待分解的目标。
        max_steps: 计划步骤数上限，必须为正整数。

    Returns:
        包含以下键的字典：

        - ``goal``: 原目标。
        - ``rationale``: 整体规划思路。
        - ``steps``: 步骤列表，每项含 ``id`` / ``title`` / ``detail``。
        - ``warning``: 仅在降级、丢弃或截断等异常情况下出现。

    Raises:
        ValueError: ``goal`` 为空或 ``max_steps`` 非正整数。
    """
    if not goal or not goal.strip():
        raise ValueError("goal 不能为空")
    if max_steps < 1:
        raise ValueError("max_steps 必须为正整数")

    goal = goal.strip()
    prompt = _PLANNER_PROMPT_TEMPLATE.format(goal=goal, max_steps=max_steps)

    try:
        response = chat(prompt, system=_PLANNER_SYSTEM_PROMPT)
        payload = _parse_json_object(_response_text(response))
    except (LLMError, OSError, ValueError) as exc:
        logger.warning("Planner 规划失败，回退单步计划：%s", exc)
        return _fallback_plan(goal, f"规划调用失败，已回退单步计划：{exc}")

    steps, warning = _coerce_steps(payload, max_steps)
    if not steps:
        return _fallback_plan(goal, warning or "计划中缺少合法步骤，已回退单步计划。")

    rationale = str(payload.get("rationale") or "").strip() or "模型未给出规划思路。"
    result: dict[str, Any] = {
        "goal": goal,
        "rationale": rationale,
        "steps": steps,
    }
    if warning:
        result["warning"] = warning
    logger.info("[Planner] 目标=%r 步骤数=%d", goal, len(steps))
    return result


__all__ = ["DEFAULT_MAX_STEPS", "plan"]

_DEMO_GOALS = (
    "调研 LangGraph 的断点续跑机制，并总结选型要点。",
    "为知识库日报设计一条端到端的自动化流水线。",
)


def _format_output(output: dict[str, Any]) -> str:
    """把最终输出格式化为可读文本。

    Args:
        output: 计划字典。

    Returns:
        便于日志展示的字符串。
    """
    return json.dumps(output, ensure_ascii=False, indent=2)


def _main(argv: list[str] | None = None) -> int:
    """运行 Planner 示例。

    Args:
        argv: 命令行参数；为空时使用内置示例目标。

    Returns:
        进程退出码，0 表示成功。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    goals = argv or list(_DEMO_GOALS)
    for goal in goals:
        logger.info("目标：%s", goal)
        result = plan(goal)
        logger.info("步骤数=%d", len(result["steps"]))
        if result.get("warning"):
            logger.warning(result["warning"])
        logger.info("输出：\n%s", _format_output(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
