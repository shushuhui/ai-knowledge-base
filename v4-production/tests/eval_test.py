"""AI 知识库评估测试。

覆盖三类场景（正面 / 负面 / 边界）以及 LLM-as-Judge 打分：

- 本地结构校验不调用 LLM，可随时运行。
- 其余用例调用 :func:`workflows.model_client.chat`，标记为 ``slow``，
  未配置 ``LLM_API_KEY`` 或设置 ``SKIP_SLOW=1`` 时自动跳过。

运行方式：

.. code-block:: console

    # 仅本地结构校验
    uv run pytest tests/eval_test.py -m "not slow"

    # 全量（包含 LLM 调用）
    uv run pytest tests/eval_test.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import warnings
from pathlib import Path
from typing import Any

import pytest
from dotenv import load_dotenv

warnings.filterwarnings("ignore", category=pytest.PytestUnknownMarkWarning)

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

load_dotenv(_REPO_ROOT / ".env", override=False, encoding="utf-8")

from workflows.model_client import chat

ANALYSIS_SYSTEM_PROMPT = (
    "你是 AI 知识库的分析助手，只关注 AI、LLM、Agent 等相关技术内容。"
    "请严格按用户要求的 JSON 格式输出，不要输出代码围栏或额外解释。"
)

ANALYSIS_PROMPT_TEMPLATE = (
    "分析下面的内容是否与 AI / LLM / Agent 技术相关。\n"
    "只输出一个 JSON 对象，字段如下：\n"
    '{{"relevance": 0.0, "summary": "不超过 100 字的中文摘要", '
    '"keywords": ["关键词1", "关键词2"], "filtered": false}}\n'
    "要求：\n"
    "- relevance：0 到 1 之间的相关度浮点数；\n"
    "- summary：内容摘要，与 AI 无关时可留空字符串；\n"
    "- keywords：0 到 5 个关键词；\n"
    "- filtered：是否应过滤该内容（与 AI 无关则为 true）。\n\n"
    "待分析内容：\n{text}"
)

JUDGE_SYSTEM_PROMPT = "你是严格的技术内容评审员，请只按给定 JSON 格式输出评分结果。"

JUDGE_PROMPT_TEMPLATE = (
    "请评估下面的分析结果是否忠实、完整地回答了原始内容。\n"
    "评分标准：1-3 分严重偏离，4-6 分基本可用，7-10 分优秀。\n"
    '只输出 JSON：{{"score": 7, "reason": "简要理由"}}\n\n'
    "原始内容：\n{source}\n\n"
    "分析结果：\n{analysis}"
)

SKIP_SLOW = os.getenv("SKIP_SLOW", "").strip().lower() in {"1", "true", "yes"}
_LLM_KEY_ENVS = (
    "LLM_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
    "QWEN_API_KEY",
    "OPENAI_API_KEY",
)
HAS_LLM_KEY = any(os.getenv(name) for name in _LLM_KEY_ENVS)

_llm_required = pytest.mark.skipif(
    not HAS_LLM_KEY,
    reason="未配置 LLM_API_KEY，跳过 LLM 测试",
)
_slow_optional = pytest.mark.skipif(
    SKIP_SLOW,
    reason="SKIP_SLOW 已开启，跳过 slow 测试",
)

EVAL_CASES: list[dict[str, Any]] = [
    {
        "name": "tech_article_positive",
        "input": (
            "LangGraph 1.0 发布了新的多 Agent 编排能力，支持基于状态的"
            "工作流、检查点持久化与人工介入。团队用它构建了采集、分析、"
            "审核、分发四节点的 AI 知识库流水线，并加入成本守卫控制 "
            "LLM 调用预算，避免多 Agent 协作时 Token 费用失控。"
        ),
        "expected": {
            "relevance_range": (0.7, 1.0),
            "require_summary": True,
            "min_summary_chars": 10,
            "keyword_range": (1, 5),
            "filtered": False,
        },
    },
    {
        "name": "irrelevant_content_negative",
        "input": (
            "今天天气晴朗，适合出门散步。晚饭做了番茄炒蛋和青椒土豆丝，"
            "味道不错，饭后看了一集纪录片就早早休息了。"
        ),
        "expected": {
            "relevance_range": (0.0, 0.4),
            "require_summary": False,
            "keyword_range": (0, 5),
            "filtered": True,
        },
    },
    {
        "name": "extremely_short_input_boundary",
        "input": "AI",
        "expected": {
            "relevance_range": (0.0, 1.0),
            "require_summary": False,
            "keyword_range": (0, 5),
        },
    },
]


def _extract_json_object(text: str) -> dict[str, Any]:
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
        cleaned = "\n".join(
            line for line in cleaned.splitlines() if not line.strip().startswith("```")
        ).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"响应中未找到 JSON 对象：{text[:200]!r}")
    payload = json.loads(cleaned[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("JSON 顶层不是对象")  # noqa: TRY004  # 格式/形状错误按 PEP 8 归 ValueError
    return payload


def _coerce_relevance(value: Any) -> float:
    """把模型给出的相关度归一化为 0-1 的浮点数。

    Args:
        value: 模型输出的 ``relevance`` 字段。

    Returns:
        归一化后的相关度。

    Raises:
        AssertionError: 字段不是数字。
    """
    assert isinstance(value, (int, float)) and not isinstance(value, bool), (
        f"relevance 不是数字：{value!r}"
    )
    relevance = float(value)
    if relevance > 1.0:
        relevance /= 100.0
    return relevance


def _coerce_keywords(value: Any) -> list[str]:
    """把模型给出的关键词统一为字符串列表。

    Args:
        value: 模型输出的 ``keywords`` 字段。

    Returns:
        去空后的关键词列表。
    """
    if isinstance(value, str):
        parts = re.split(r"[,，、;；\s]+", value)
        return [part.strip() for part in parts if part.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _analyze(text: str) -> tuple[dict[str, Any], int]:
    """调用 LLM 分析一段内容。

    Args:
        text: 待分析内容。

    Returns:
        ``(分析结果 JSON, 本次调用总 Token 数)``。
    """
    prompt = ANALYSIS_PROMPT_TEMPLATE.format(text=text)
    content, usage = chat(prompt, system=ANALYSIS_SYSTEM_PROMPT, temperature=0.0)
    return _extract_json_object(content), usage.total_tokens


def _assert_expected(
    case: dict[str, Any],
    payload: dict[str, Any],
    total_tokens: int,
) -> None:
    """用范围断言校验单个用例的分析结果。

    Args:
        case: ``EVAL_CASES`` 中的用例。
        payload: 模型返回的分析结果。
        total_tokens: 本次调用消耗的 Token 数。
    """
    expected = case["expected"]
    relevance = _coerce_relevance(payload.get("relevance"))
    min_relevance, max_relevance = expected["relevance_range"]
    assert 0.0 <= relevance <= 1.0, f"{case['name']} relevance 越界：{relevance}"
    assert min_relevance <= relevance <= max_relevance, (
        f"{case['name']} relevance={relevance} 不在 "
        f"[{min_relevance}, {max_relevance}] 内"
    )

    summary = str(payload.get("summary") or "").strip()
    keywords = _coerce_keywords(payload.get("keywords"))
    min_keywords, max_keywords = expected["keyword_range"]
    assert min_keywords <= len(keywords) <= max_keywords, (
        f"{case['name']} keywords 数量 {len(keywords)} 不在 "
        f"[{min_keywords}, {max_keywords}] 内"
    )

    if expected.get("require_summary"):
        min_chars = expected.get("min_summary_chars", 10)
        assert len(summary) >= min_chars, f"{case['name']} 摘要过短：{summary!r}"

    if expected.get("filtered") is False:
        assert payload.get("filtered") is False, (
            f"{case['name']} 不应被过滤：{payload.get('filtered')!r}"
        )
    if expected.get("filtered") is True:
        assert payload.get("filtered") is True or relevance <= max_relevance, (
            f"{case['name']} 应为低相关或被过滤，实际 relevance={relevance}，"
            f"filtered={payload.get('filtered')!r}"
        )

    assert total_tokens >= 0, f"{case['name']} Token 用量异常：{total_tokens}"


def test_eval_cases_structure() -> None:
    """本地校验 EVAL_CASES 结构，不调用 LLM。"""
    assert isinstance(EVAL_CASES, list)
    assert len(EVAL_CASES) >= 3, "至少需要 3 个评估用例"

    names = [case["name"] for case in EVAL_CASES]
    assert len(set(names)) == len(names), f"用例名重复：{names}"

    positive = negative = boundary = 0
    for case in EVAL_CASES:
        assert isinstance(case["name"], str) and case["name"].strip()
        assert isinstance(case["input"], str) and case["input"].strip()

        expected = case["expected"]
        assert isinstance(expected, dict)
        min_relevance, max_relevance = expected["relevance_range"]
        assert 0.0 <= min_relevance <= max_relevance <= 1.0
        min_keywords, max_keywords = expected["keyword_range"]
        assert 0 <= min_keywords <= max_keywords <= 5
        assert isinstance(expected.get("require_summary", False), bool)

        if min_relevance >= 0.6:
            positive += 1
        if max_relevance <= 0.5:
            negative += 1
        if len(case["input"].strip()) <= 5:
            boundary += 1

    assert positive >= 1, "缺少正面案例（min_relevance >= 0.6）"
    assert negative >= 1, "缺少负面案例（max_relevance <= 0.5）"
    assert boundary >= 1, "缺少极短输入的边界案例"

    analysis_prompt = ANALYSIS_PROMPT_TEMPLATE.format(text="AI")
    assert "AI" in analysis_prompt
    judge_prompt = JUDGE_PROMPT_TEMPLATE.format(source="AI", analysis="{}")
    assert "AI" in judge_prompt and '"score"' in judge_prompt


@pytest.mark.slow
@_llm_required
@_slow_optional
@pytest.mark.parametrize(
    "case",
    EVAL_CASES,
    ids=[case["name"] for case in EVAL_CASES],
)
def test_analysis_cases(case: dict[str, Any]) -> None:
    """调用 LLM 运行单个评估用例，并用范围断言校验。

    Args:
        case: ``EVAL_CASES`` 中的一个用例。
    """
    payload, total_tokens = _analyze(case["input"])
    _assert_expected(case, payload, total_tokens)


@pytest.mark.slow
@_llm_required
@_slow_optional
def test_llm_as_judge() -> None:
    """让 LLM 对正面案例的分析结果打分，并要求不低于 5 分。"""
    case = EVAL_CASES[0]
    analysis, _ = _analyze(case["input"])
    prompt = JUDGE_PROMPT_TEMPLATE.format(
        source=case["input"],
        analysis=json.dumps(analysis, ensure_ascii=False),
    )
    content, _ = chat(prompt, system=JUDGE_SYSTEM_PROMPT, temperature=0.0)
    verdict = _extract_json_object(content)

    score = verdict.get("score")
    assert isinstance(score, (int, float)) and not isinstance(score, bool), (
        f"score 不是数字：{score!r}"
    )
    score = float(score)
    assert 1 <= score <= 10, f"评分越界：{score}"
    assert score >= 5, f"LLM-as-Judge 评分过低：{score}（{verdict.get('reason')!r}）"
