"""Supervisor 监督模式：Worker 生成 + Supervisor 审核的迭代闭环。

流程：

1. Worker Agent 根据任务输出 JSON 分析报告。
2. Supervisor Agent 从准确性、深度、格式三个维度评分（1-10）。
3. 得分 ``>= 7`` 视为通过并返回；否则携带反馈让 Worker 重做。
4. 重做达到 ``max_retries`` 轮仍未通过时强制返回，并附带 ``warning``。

统一入口为 :func:`supervisor`，返回包含 ``output``、``attempts``、
``final_score``，以及可选 ``warning`` 的字典。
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

PASS_SCORE = 7
DEFAULT_MAX_RETRIES = 3
_MIN_SCORE = 1
_MAX_SCORE = 10

_WORKER_SYSTEM_PROMPT = (
    "你是严谨的技术分析 Worker。只依据任务中给出的信息分析，"
    "不得编造事实、数据或链接。只输出一个 JSON 对象，不要输出多余文字。"
)
_SUPERVISOR_SYSTEM_PROMPT = (
    "你是严格的质量审核 Supervisor。请从准确性、深度、格式三个维度"
    "评估 Worker 的报告，并只输出一个 JSON 对象，不要输出多余文字。"
)

_WORKER_PROMPT_TEMPLATE = """请完成下面的分析任务，并输出 JSON 分析报告。

任务：
{task}
{feedback_block}
输出格式（只输出 JSON，不要 Markdown 代码围栏）：
{{
  "summary": "一句话结论",
  "key_points": ["要点1", "要点2", "要点3"],
  "analysis": "不少于 200 字的分析正文",
  "risks": ["风险或局限1", "风险或局限2"],
  "conclusion": "结论与建议"
}}"""

_WORKER_FEEDBACK_BLOCK = """
上一轮审核未通过，反馈如下，请针对性改进：
{feedback}
"""

_SUPERVISOR_PROMPT_TEMPLATE = """请审核下面 Worker 的分析报告。

任务：
{task}

Worker 报告：
{report}

评分维度（各 1-10 分）：
1. 准确性：事实是否正确，是否存在编造或无依据的断言。
2. 深度：分析是否充分，是否覆盖关键权衡、风险与适用场景。
3. 格式：是否为合法 JSON，字段是否完整，结构是否清晰。

请给出总体 score（1-10 的整数），并以 score >= 7 作为是否通过的标准。
feedback 需具体、可执行；通过时可简要指出可改进点。

只输出 JSON：
{{"passed": true, "score": 8, "feedback": "具体反馈"}}"""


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


def _parse_worker_output(text: str) -> dict[str, Any] | str:
    """解析 Worker 输出，失败时保留原始文本。

    Args:
        text: Worker 返回的原始文本。

    Returns:
        解析后的字典；无法解析时返回原始文本。
    """
    try:
        return _parse_json_object(text)
    except (ValueError, json.JSONDecodeError) as exc:
        logger.warning("Worker 输出不是合法 JSON：%s", exc)
        return text


def _coerce_score(value: Any) -> int:
    """把审核分数归一化为 1-10 的整数。

    Args:
        value: 模型返回的分数，可能是数字或字符串。

    Returns:
        合法分数；无法解析时返回 0。
    """
    try:
        score = round(float(value))
    except (TypeError, ValueError):
        return 0
    return max(_MIN_SCORE, min(_MAX_SCORE, score))


def _run_worker(task: str, feedback: str | None = None) -> str:
    """调用 Worker Agent 生成分析报告。

    Args:
        task: 用户任务。
        feedback: 上一轮审核反馈；首轮为 ``None``。

    Returns:
        Worker 的原始文本输出。

    Raises:
        LLMError: LLM 调用失败。
    """
    feedback_block = (
        _WORKER_FEEDBACK_BLOCK.format(feedback=feedback) if feedback else ""
    )
    prompt = _WORKER_PROMPT_TEMPLATE.format(
        task=task.strip(),
        feedback_block=feedback_block,
    )
    response = chat(prompt, system=_WORKER_SYSTEM_PROMPT)
    return _response_text(response).strip()


def _run_supervisor(task: str, report: str) -> tuple[int, str]:
    """调用 Supervisor Agent 审核报告。

    Args:
        task: 原始任务，用于判断报告是否切题。
        report: Worker 的原始输出。

    Returns:
        ``(score, feedback)``；分数已归一化到 1-10，无法解析时为 0。

    Raises:
        LLMError: LLM 调用失败。
    """
    prompt = _SUPERVISOR_PROMPT_TEMPLATE.format(task=task.strip(), report=report)
    response = chat(prompt, system=_SUPERVISOR_SYSTEM_PROMPT)
    try:
        payload = _parse_json_object(_response_text(response))
    except (ValueError, json.JSONDecodeError) as exc:
        logger.warning("Supervisor 输出不是合法 JSON：%s", exc)
        return 0, "审核结果无法解析，请重新组织报告后再次提交。"

    score = _coerce_score(payload.get("score"))
    feedback = str(payload.get("feedback") or "").strip()
    declared_passed = payload.get("passed")
    if isinstance(declared_passed, bool) and declared_passed != (score >= PASS_SCORE):
        logger.warning(
            "Supervisor 的 passed=%s 与 score=%d 不一致，以 score 为准",
            declared_passed,
            score,
        )
    return score, feedback


def supervisor(task: str, max_retries: int = DEFAULT_MAX_RETRIES) -> dict[str, Any]:
    """运行 Worker + Supervisor 审核闭环。

    首次生成后最多重做 ``max_retries`` 轮；总尝试次数为
    ``max_retries + 1``。得分 ``>= 7`` 即通过。

    Args:
        task: 待完成的分析任务。
        max_retries: 审核不通过后的最大重做轮数，必须为非负整数。

    Returns:
        包含以下键的字典：

        - ``output``: 最终报告，可解析时为字典，否则为原始文本。
        - ``attempts``: 实际 Worker 调用次数。
        - ``final_score``: 最后一次审核得分（0 表示无法解析）。
        - ``warning``: 仅在强制返回等异常情况下出现。

    Raises:
        ValueError: ``task`` 为空或 ``max_retries`` 为负数。
    """
    if not task or not task.strip():
        raise ValueError("task 不能为空")
    if max_retries < 0:
        raise ValueError("max_retries 不能为负数")

    total_attempts = max_retries + 1
    feedback: str | None = None
    output: dict[str, Any] | str = ""
    final_score = 0
    attempts = 0

    for attempt in range(1, total_attempts + 1):
        attempts = attempt
        logger.info("Worker 第 %d/%d 次执行", attempt, total_attempts)
        try:
            raw_report = _run_worker(task, feedback)
        except (LLMError, OSError) as exc:
            logger.error("Worker 调用失败：%s", exc)
            return {
                "output": output,
                "attempts": attempt,
                "final_score": final_score,
                "warning": f"Worker 调用失败：{exc}",
            }

        output = _parse_worker_output(raw_report)

        try:
            final_score, feedback = _run_supervisor(task, raw_report)
        except (LLMError, OSError) as exc:
            logger.error("Supervisor 调用失败：%s", exc)
            final_score = 0
            feedback = f"审核器调用失败，请重新提交更完整的报告。错误：{exc}"
            continue

        logger.info(
            "Supervisor 得分=%d 通过=%s",
            final_score,
            final_score >= PASS_SCORE,
        )
        if final_score >= PASS_SCORE:
            logger.info("审核通过，返回结果")
            return {
                "output": output,
                "attempts": attempt,
                "final_score": final_score,
            }

        if not feedback:
            feedback = (
                f"得分 {final_score} 未达到 {PASS_SCORE}，"
                "请提升准确性、分析深度与 JSON 格式完整性。"
            )

    warning = (
        f"已达到最大重做轮数 {max_retries}（共 {attempts} 次尝试），"
        f"最终得分 {final_score}，强制返回。"
    )
    logger.warning(warning)
    return {
        "output": output,
        "attempts": attempts,
        "final_score": final_score,
        "warning": warning,
    }


_DEMO_TASKS = (
    "分析 LangGraph 与 CrewAI 的差异，并给出选型建议。",
    "总结 RAG 的主要挑战与缓解方案。",
)


def _format_output(output: dict[str, Any] | str) -> str:
    """把最终输出格式化为可读文本。

    Args:
        output: 字典或原始文本。

    Returns:
        便于日志展示的字符串。
    """
    if isinstance(output, str):
        return output
    return json.dumps(output, ensure_ascii=False, indent=2)


def _main(argv: list[str] | None = None) -> int:
    """运行 Supervisor 示例。

    Args:
        argv: 命令行参数；为空时使用内置示例任务。

    Returns:
        进程退出码，0 表示成功。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    tasks = argv or list(_DEMO_TASKS)
    for task in tasks:
        logger.info("任务：%s", task)
        result = supervisor(task)
        logger.info(
            "尝试次数=%d 最终得分=%d",
            result["attempts"],
            result["final_score"],
        )
        if result.get("warning"):
            logger.warning(result["warning"])
        logger.info("输出：\n%s", _format_output(result["output"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
