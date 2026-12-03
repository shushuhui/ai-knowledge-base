"""``pipeline.pipeline`` 分析阶段单元测试。

覆盖 LLM 响应 JSON 提取，以及解析/校验失败后的纠正重试。运行::

    python -m pytest tests/test_pipeline_analysis.py -v
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pytest

from pipeline import pipeline as pp
from pipeline.model_client import LLMCallError, LLMProvider, LLMResponse, Usage


class _ScriptedProvider(LLMProvider):
    """按脚本依次返回固定响应的假提供商。

    Attributes:
        calls: 每次 ``chat`` 收到的消息列表，按调用顺序记录。
    """

    def __init__(self, contents: Sequence[str]) -> None:
        """初始化假提供商。

        Args:
            contents: 依次返回的模型输出文本。
        """
        self._contents = list(contents)
        self.calls: list[list[dict[str, str]]] = []

    @property
    def name(self) -> str:
        """返回提供商名称。"""
        return "fake"

    @property
    def default_model(self) -> str:
        """返回默认模型名称。"""
        return "fake-model"

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        timeout: float = 60.0,
    ) -> LLMResponse:
        """记录消息并返回脚本中的下一个响应。

        Args:
            messages: OpenAI 风格消息序列。
            model: 覆盖默认模型（忽略）。
            temperature: 采样温度（忽略）。
            max_tokens: 最大输出 Token 数（忽略）。
            timeout: 请求超时（忽略）。

        Returns:
            脚本中下一则文本构成的响应。
        """
        self.calls.append([dict(message) for message in messages])
        content = self._contents.pop(0) if self._contents else "{}"
        return LLMResponse(
            content=content,
            usage=Usage(),
            model=self.default_model,
            provider=self.name,
        )


class _FailingProvider(_ScriptedProvider):
    """``chat`` 一律抛出调用错误的假提供商。"""

    def __init__(self) -> None:
        """初始化空脚本提供商。"""
        super().__init__([])

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        timeout: float = 60.0,
    ) -> LLMResponse:
        """直接抛出不可重试的调用错误。

        Args:
            messages: OpenAI 风格消息序列（忽略）。
            model: 覆盖默认模型（忽略）。
            temperature: 采样温度（忽略）。
            max_tokens: 最大输出 Token 数（忽略）。
            timeout: 请求超时（忽略）。

        Raises:
            LLMCallError: 恒定抛出的调用错误。
        """
        raise LLMCallError("boom", retryable=False)


def _make_item() -> pp.CollectedItem:
    """构造一个测试用采集条目。"""
    return pp.CollectedItem(
        source="hacker_news",
        source_item_id="50743906",
        title="Test LLM agent framework",
        source_url="https://news.ycombinator.com/item?id=50743906",
        description="A test item",
        collected_at="2026-12-03T20:11:50+08:00",
        run_id="20261203T201150-ffcb8245",
        score=42,
        raw={"points": 42},
    )


def _make_settings() -> pp.PipelineSettings:
    """构造测试用运行配置。"""
    return pp.PipelineSettings(
        topics=(),
        lookback_days=7,
        rss_feeds=(),
        temperature=0.2,
        max_retries=0,
    )


def _valid_analysis_json() -> str:
    """构造一份能通过全部校验的分析结果 JSON。"""
    payload = {
        "summary": "测试摘要",
        "content": "这是一段用于测试的正文。" * 20,
        "quality_score": 8,
        "score_reason": "事实充分",
        "tags": ["llm"],
    }
    return json.dumps(payload, ensure_ascii=False)


class TestParseAnalysisResponse:
    """``_parse_analysis_response`` 的提取与解析行为。"""

    def test_plain_json(self) -> None:
        """裸 JSON 对象直接解析。"""
        data = pp._parse_analysis_response('{"summary": "ok"}')
        assert data == {"summary": "ok"}

    def test_fenced_json(self) -> None:
        """Markdown 代码块包裹的 JSON 可解析。"""
        data = pp._parse_analysis_response('```json\n{"summary": "ok"}\n```')
        assert data == {"summary": "ok"}

    def test_trailing_prose(self) -> None:
        """JSON 之后的说明文字不影响解析。"""
        data = pp._parse_analysis_response('{"summary": "ok"} 希望有帮助！')
        assert data == {"summary": "ok"}

    def test_leading_noise_with_brace(self) -> None:
        """JSON 之前的花括号噪声会继续向后扫描。"""
        raw = '{note} {"summary": "ok"}'
        data = pp._parse_analysis_response(raw)
        assert data == {"summary": "ok"}

    def test_no_json(self) -> None:
        """完全没有 JSON 时报错。"""
        with pytest.raises(pp.PipelineError, match="没有 JSON 对象"):
            pp._parse_analysis_response("没有结构化结果")

    def test_broken_json(self) -> None:
        """语法错误（如未转义引号）报解析失败。"""
        broken = '{"summary": "he said "hi"", "quality_score": 8}'
        with pytest.raises(pp.PipelineError, match="JSON 解析失败"):
            pp._parse_analysis_response(broken)


class TestAnalyzeOne:
    """``_analyze_one`` 的成功路径与纠正重试。"""

    def test_success_first_try(self) -> None:
        """首次输出合法时一次调用即成功。"""
        provider = _ScriptedProvider([_valid_analysis_json()])
        result = pp._analyze_one(_make_item(), provider, {"llm"}, _make_settings())
        assert result is not None
        assert result.summary == "测试摘要"
        assert result.quality_score == 8
        assert result.tags == ("llm",)
        assert result.model == "fake-model"
        assert len(provider.calls) == 1

    def test_repair_retry_after_invalid_json(self) -> None:
        """输出非法 JSON 后带纠正提示重试并成功。"""
        provider = _ScriptedProvider(["{broken json", _valid_analysis_json()])
        result = pp._analyze_one(_make_item(), provider, {"llm"}, _make_settings())
        assert result is not None
        assert len(provider.calls) == 2
        follow_up = provider.calls[1]
        assert follow_up[-2]["role"] == "assistant"
        assert follow_up[-2]["content"] == "{broken json"
        assert follow_up[-1]["role"] == "user"
        assert "JSON" in follow_up[-1]["content"]

    def test_gives_up_after_repair_attempts(self) -> None:
        """重试耗尽后放弃并返回 ``None``。"""
        provider = _ScriptedProvider(["{broken"] * 3)
        result = pp._analyze_one(_make_item(), provider, {"llm"}, _make_settings())
        assert result is None
        assert len(provider.calls) == 1 + pp._ANALYSIS_REPAIR_ATTEMPTS

    def test_validation_failure_also_retries(self) -> None:
        """JSON 合法但字段校验失败同样触发纠正重试。"""
        invalid = json.dumps({"summary": "", "quality_score": 8})
        provider = _ScriptedProvider([invalid, _valid_analysis_json()])
        result = pp._analyze_one(_make_item(), provider, {"llm"}, _make_settings())
        assert result is not None
        assert len(provider.calls) == 2

    def test_llm_error_skips(self) -> None:
        """LLM 调用失败直接跳过，不再纠正重试。"""
        provider = _FailingProvider()
        result = pp._analyze_one(_make_item(), provider, {"llm"}, _make_settings())
        assert result is None
