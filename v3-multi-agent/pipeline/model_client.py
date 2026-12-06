"""统一的 LLM 调用客户端。

通过环境变量在 DeepSeek、Qwen、OpenAI、MiMo 等 OpenAI 兼容服务之间切换，
使用 ``httpx`` 直接访问 ``/chat/completions`` 接口，统一返回
:class:`LLMResponse` 并附带用量与成本估算能力。

环境变量：

- ``LLM_PROVIDER``：提供商名称，默认 ``deepseek``。
- ``DEEPSEEK_API_KEY`` / ``DASHSCOPE_API_KEY`` / ``OPENAI_API_KEY`` /
  ``MIMO_API_KEY``：各提供商对应的 API Key，均可回退到 ``LLM_API_KEY``。
- ``LLM_BASE_URL`` / ``LLM_MODEL``：全局覆盖 Base URL 与模型名；
  也支持 ``DEEPSEEK_BASE_URL`` 等按提供商覆盖。

仓库根目录的 ``.env`` 会被自动加载，且不会覆盖已存在的环境变量。
"""

from __future__ import annotations

import logging
import math
import os
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

DEFAULT_PROVIDER = "deepseek"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_TEMPERATURE = 0.2
DEFAULT_BASE_DELAY_SECONDS = 1.0

_CHAT_COMPLETIONS_PATH = "/chat/completions"
_PRICING_TOKEN_UNIT = 1_000_000
_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3040, 0x30FF),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xAC00, 0xD7AF),
    (0xF900, 0xFAFF),
)


class LLMError(RuntimeError):
    """LLM 调用相关错误的基类。"""


class LLMConfigurationError(LLMError):
    """配置缺失或非法（如 API Key 未设置）时抛出。"""


class LLMCallError(LLMError):
    """上游 API 返回错误或响应无法解析时抛出。

    Attributes:
        retryable: 是否属于可重试的瞬时错误（如 HTTP 429、5xx）。
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        """初始化调用异常。

        Args:
            message: 异常描述。
            retryable: 是否允许上层重试。
        """
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class ModelPrice:
    """模型计价信息（美元 / 百万 Token）。

    Attributes:
        input_per_million: 输入 Token 单价。
        output_per_million: 输出 Token 单价。
    """

    input_per_million: float
    output_per_million: float


_MODEL_PRICING: dict[str, ModelPrice] = {
    "deepseek-chat": ModelPrice(0.27, 1.10),
    "deepseek-reasoner": ModelPrice(0.55, 2.19),
    "qwen-plus": ModelPrice(0.40, 1.20),
    "qwen-turbo": ModelPrice(0.05, 0.20),
    "qwen-max": ModelPrice(1.60, 6.40),
    "gpt-4o-mini": ModelPrice(0.15, 0.60),
    "gpt-4o": ModelPrice(2.50, 10.00),
    "gpt-4.1-mini": ModelPrice(0.40, 1.60),
    "gpt-4.1": ModelPrice(2.00, 8.00),
    "gpt-3.5-turbo": ModelPrice(0.50, 1.50),
    # MiMo 包月订阅，边际成本为 0
    "mimo-v2.6-pro": ModelPrice(0.0, 0.0),
    "mimo-v2.6-flash": ModelPrice(0.0, 0.0),
    "mimo-v2.6-pro-ultraspeed": ModelPrice(0.0, 0.0),
}

_CNY_PRICE_PER_MILLION: dict[str, tuple[float, float]] = {
    "deepseek": (1.0, 2.0),
    "qwen": (4.0, 12.0),
    "openai": (150.0, 600.0),
    "mimo": (0.0, 0.0),
}
"""各提供商人民币单价（输入 / 输出，元 / 百万 Token）。

MiMo 走包月订阅，边际成本为 0，故计价为 0。
"""


@dataclass(frozen=True)
class ProviderConfig:
    """单个提供商的静态配置。

    Attributes:
        name: 提供商名称。
        base_url: 默认 OpenAI 兼容 Base URL。
        default_model: 默认模型名称。
        api_key_envs: 依次尝试的 API Key 环境变量名。
    """

    name: str
    base_url: str
    default_model: str
    api_key_envs: tuple[str, ...]


_PROVIDER_CONFIGS: dict[str, ProviderConfig] = {
    "deepseek": ProviderConfig(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-flash",
        api_key_envs=("DEEPSEEK_API_KEY", "LLM_API_KEY"),
    ),
    "qwen": ProviderConfig(
        name="qwen",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_model="qwen-plus",
        api_key_envs=("DASHSCOPE_API_KEY", "QWEN_API_KEY", "LLM_API_KEY"),
    ),
    "openai": ProviderConfig(
        name="openai",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
        api_key_envs=("OPENAI_API_KEY", "LLM_API_KEY"),
    ),
    "mimo": ProviderConfig(
        name="mimo",
        base_url="https://token-plan-cn.xiaomimimo.com/v1",
        default_model="mimo-v2.6-pro",
        api_key_envs=("MIMO_API_KEY", "LLM_API_KEY"),
    ),
}


def _as_int(value: Any) -> int:
    """将任意值尽力转换为整数。

    Args:
        value: 待转换的值。

    Returns:
        转换后的整数；无法转换时返回 ``0``。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class Usage:
    """一次调用的大模型 Token 用量。

    Attributes:
        prompt_tokens: 输入 Token 数。
        completion_tokens: 输出 Token 数。
        total_tokens: 总 Token 数。
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> Usage:
        """从 OpenAI 兼容响应的 ``usage`` 字段构造用量。

        Args:
            payload: 响应中的 ``usage`` 对象，可为 ``None``。

        Returns:
            解析后的用量统计；字段缺失时按 0 处理。
        """
        if not payload:
            return cls()
        prompt_tokens = _as_int(payload.get("prompt_tokens"))
        completion_tokens = _as_int(payload.get("completion_tokens"))
        total_tokens = _as_int(payload.get("total_tokens"))
        if total_tokens == 0:
            total_tokens = prompt_tokens + completion_tokens
        return cls(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )


@dataclass(frozen=True)
class LLMResponse:
    """统一的 LLM 调用结果。

    Attributes:
        content: 模型返回的文本内容。
        usage: 本次调用的 Token 用量。
        model: 实际使用的模型名称。
        provider: 提供商名称。
    """

    content: str
    usage: Usage
    model: str
    provider: str

    def __getitem__(self, key: str) -> Any:
        """支持字典式读取，便于 ``response["content"]`` 这类写法。

        Args:
            key: 字段名，如 ``content`` / ``usage`` / ``model`` / ``provider``。

        Returns:
            对应字段值。

        Raises:
            KeyError: 字段不存在。
        """
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


@dataclass
class _ProviderCost:
    """单个提供商的累计用量与成本。

    Attributes:
        calls: 成功调用次数。
        prompt_tokens: 累计输入 Token 数。
        completion_tokens: 累计输出 Token 数。
        cost_cny: 累计估算成本，单位元。
    """

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0


class CostTracker:
    """统计各提供商 LLM 调用的 Token 用量与人民币成本。

    成本按 :data:`_CNY_PRICE_PER_MILLION` 中的单价计算，单位为元。
    未知提供商的 Token 仍会累计，但成本按 0 处理并记录警告。
    """

    def __init__(self) -> None:
        """初始化空的成本记录表。"""
        self._records: dict[str, _ProviderCost] = {}

    def record(self, usage: Usage, provider: str) -> float:
        """记录一次成功 API 调用的用量并累计成本。

        Args:
            usage: 本次调用的 Token 用量。
            provider: 提供商名称，如 ``deepseek`` / ``qwen`` / ``openai``。

        Returns:
            本次调用估算成本（元）；提供商无价格配置时为 ``0.0``。
        """
        entry = self._records.setdefault(provider, _ProviderCost())
        entry.calls += 1
        entry.prompt_tokens += usage.prompt_tokens
        entry.completion_tokens += usage.completion_tokens
        price = _CNY_PRICE_PER_MILLION.get(provider)
        if price is None:
            logger.warning("提供商 %s 无价格配置，成本按 0 处理", provider)
            return 0.0
        input_price, output_price = price
        cost = usage.prompt_tokens / _PRICING_TOKEN_UNIT * input_price
        cost += usage.completion_tokens / _PRICING_TOKEN_UNIT * output_price
        entry.cost_cny += cost
        return cost

    def estimated_cost(self, provider: str | None = None) -> float:
        """返回累计估算成本。

        Args:
            provider: 指定提供商；为 ``None`` 时返回全部提供商合计。

        Returns:
            估算成本，单位元。
        """
        if provider is None:
            return sum(entry.cost_cny for entry in self._records.values())
        entry = self._records.get(provider)
        return entry.cost_cny if entry is not None else 0.0

    def report(self, provider: str | None = None) -> None:
        """将成本报告输出到日志。

        Args:
            provider: 指定提供商；为 ``None`` 时输出全部提供商及合计。
        """
        if not self._records:
            logger.info("成本报告：暂无 LLM 调用记录")
            return
        targets = [provider] if provider is not None else sorted(self._records)
        for name in targets:
            entry = self._records.get(name)
            if entry is None:
                logger.info("成本报告 provider=%s：无调用记录", name)
                continue
            logger.info(
                "成本报告 provider=%s 调用=%d 输入token=%d 输出token=%d "
                "估算成本=%.6f 元",
                name,
                entry.calls,
                entry.prompt_tokens,
                entry.completion_tokens,
                entry.cost_cny,
            )
        if provider is None and len(targets) > 1:
            logger.info("成本报告 合计=%.6f 元", self.estimated_cost())


tracker = CostTracker()
"""全局成本追踪器，流水线结束时可调用 :meth:`CostTracker.report` 汇总。"""


class LLMProvider(ABC):
    """LLM 提供商抽象接口。

    所有具体实现都需提供名称、默认模型，并实现 :meth:`chat`。
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """返回提供商名称。"""

    @property
    @abstractmethod
    def default_model(self) -> str:
        """返回默认模型名称。"""

    @abstractmethod
    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        model: str | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        max_tokens: int | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> LLMResponse:
        """发起一次对话补全请求。

        Args:
            messages: OpenAI 风格的 ``{role, content}`` 消息序列。
            model: 覆盖默认模型；为 ``None`` 时使用默认模型。
            temperature: 采样温度。
            max_tokens: 最大输出 Token 数；为 ``None`` 时由服务端决定。
            timeout: 单次请求超时时间（秒）。

        Returns:
            统一的调用结果。

        Raises:
            LLMError: 调用失败或响应非法。
        """


class OpenAICompatibleProvider(LLMProvider):
    """基于 OpenAI Chat Completions 协议的提供商实现。"""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        default_model: str,
        client: httpx.Client | None = None,
    ) -> None:
        """初始化提供商。

        Args:
            name: 提供商名称，用于日志与响应标注。
            base_url: API Base URL，例如 ``https://api.openai.com/v1``。
            api_key: Bearer API Key，禁止硬编码，须由环境变量注入。
            default_model: 默认模型名称。
            client: 可选的 ``httpx.Client``，便于测试注入。

        Raises:
            LLMConfigurationError: ``api_key`` 为空。
        """
        if not api_key or not api_key.strip():
            raise LLMConfigurationError(f"提供商 {name} 缺少 API Key")
        self._name = name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key.strip()
        self._default_model = default_model
        self._client = client

    @property
    def name(self) -> str:
        """返回提供商名称。"""
        return self._name

    @property
    def default_model(self) -> str:
        """返回默认模型名称。"""
        return self._default_model

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        model: str | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        max_tokens: int | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> LLMResponse:
        """调用 OpenAI 兼容的 Chat Completions 接口。

        Args:
            messages: OpenAI 风格的 ``{role, content}`` 消息序列。
            model: 覆盖默认模型。
            temperature: 采样温度。
            max_tokens: 最大输出 Token 数。
            timeout: 单次请求超时时间（秒）。

        Returns:
            统一的调用结果。

        Raises:
            ValueError: ``messages`` 为空。
            LLMError: 网络错误、响应非法或上游返回错误状态码。
        """
        if not messages:
            raise ValueError("messages 不能为空")
        target_model = model or self._default_model
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": [dict(message) for message in messages],
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        url = f"{self._base_url}{_CHAT_COMPLETIONS_PATH}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        logger.debug(
            "请求 %s：url=%s model=%s messages=%d",
            self._name,
            url,
            target_model,
            len(messages),
        )
        if self._client is not None:
            response = self._client.post(
                url, json=payload, headers=headers, timeout=timeout
            )
        else:
            response = httpx.post(url, json=payload, headers=headers, timeout=timeout)
        if response.status_code >= 400:
            retryable = response.status_code == 429 or response.status_code >= 500
            raise LLMCallError(
                f"{self._name} 返回 HTTP {response.status_code}: {response.text[:200]}",
                retryable=retryable,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMCallError(f"{self._name} 响应不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise LLMCallError(f"{self._name} 响应结构非法")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMCallError(f"{self._name} 响应缺少 choices")
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise LLMCallError(f"{self._name} 响应 choices 结构非法")
        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise LLMCallError(f"{self._name} 响应缺少 message")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMCallError(f"{self._name} 返回空内容")
        raw_usage = data.get("usage")
        usage_payload = raw_usage if isinstance(raw_usage, Mapping) else None
        response_model = data.get("model")
        resolved_model = (
            response_model
            if isinstance(response_model, str) and response_model
            else target_model
        )
        response = LLMResponse(
            content=content,
            usage=Usage.from_payload(usage_payload),
            model=resolved_model,
            provider=self._name,
        )
        tracker.record(response.usage, self._name)
        return response


def _first_env(names: Sequence[str]) -> str | None:
    """返回第一个非空环境变量值。

    Args:
        names: 环境变量名序列。

    Returns:
        第一个非空值；全部为空时返回 ``None``。
    """
    for env_name in names:
        value = os.getenv(env_name)
        if value and value.strip():
            return value.strip()
    return None


def _load_env_file() -> None:
    """加载仓库根目录的 ``.env`` 文件。

    ``override=False`` 保证真实环境变量优先于 ``.env``。
    """
    load_dotenv(_ENV_FILE, override=False)


def get_provider(name: str | None = None) -> LLMProvider:
    """根据环境变量构造 LLM 提供商。

    提供商会优先从仓库根目录的 ``.env`` 读取配置，随后按 ``name`` 或
    ``LLM_PROVIDER`` 决定（默认 ``deepseek``）。API Key 依次从提供商专属
    变量与 ``LLM_API_KEY`` 读取；Base URL 与模型可由 ``LLM_BASE_URL`` /
    ``LLM_MODEL`` 或 ``<PROVIDER>_BASE_URL`` / ``<PROVIDER>_MODEL`` 覆盖。

    Args:
        name: 提供商名称，可选 ``deepseek`` / ``qwen`` / ``openai`` / ``mimo``。

    Returns:
        初始化完成的提供商实例。

    Raises:
        LLMConfigurationError: 提供商未知或 API Key 缺失。
    """
    _load_env_file()
    raw_name = name or os.getenv("LLM_PROVIDER", DEFAULT_PROVIDER)
    provider_name = raw_name.strip().lower()
    if provider_name not in _PROVIDER_CONFIGS:
        supported = ", ".join(sorted(_PROVIDER_CONFIGS))
        raise LLMConfigurationError(
            f"不支持的 LLM 提供商 {provider_name!r}，可选：{supported}"
        )
    config = _PROVIDER_CONFIGS[provider_name]
    api_key = _first_env(config.api_key_envs)
    if api_key is None:
        env_names = " / ".join(config.api_key_envs)
        raise LLMConfigurationError(
            f"提供商 {provider_name} 缺少 API Key，请设置 {env_names}"
        )
    prefix = provider_name.upper()
    base_url = (
        os.getenv(f"{prefix}_BASE_URL") or os.getenv("LLM_BASE_URL") or config.base_url
    )
    model = (
        os.getenv(f"{prefix}_MODEL") or os.getenv("LLM_MODEL") or config.default_model
    )
    return OpenAICompatibleProvider(
        name=config.name,
        base_url=base_url,
        api_key=api_key,
        default_model=model,
    )


def create_provider(name: str | None = None) -> LLMProvider:
    """按环境变量创建 LLM 提供商。

    这是 :func:`get_provider` 的公开别名，便于流水线以统一命名调用。

    Args:
        name: 提供商名称，可选 ``deepseek`` / ``qwen`` / ``openai`` / ``mimo``。

    Returns:
        初始化完成的提供商实例。

    Raises:
        LLMConfigurationError: 提供商未知或 API Key 缺失。
    """
    return get_provider(name)


def chat_with_retry(
    provider: LLMProvider,
    messages: Sequence[Mapping[str, str]],
    *,
    model: str | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_BASE_DELAY_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> LLMResponse:
    """带指数退避重试的对话调用。

    首次尝试失败后最多再重试 ``max_retries`` 次，第 n 次重试前等待
    ``base_delay * 2 ** (n - 1)`` 秒。仅对超时、连接错误、HTTP 429/5xx
    等瞬时错误重试。

    Args:
        provider: LLM 提供商实例。
        messages: OpenAI 风格消息序列。
        model: 覆盖默认模型。
        temperature: 采样温度。
        max_tokens: 最大输出 Token 数。
        max_retries: 首次尝试之外的最大重试次数，默认 3。
        base_delay: 首次重试的等待时间（秒），后续指数增长。
        timeout: 单次请求超时时间（秒），默认 60。

    Returns:
        成功的调用结果。

    Raises:
        ValueError: ``max_retries`` 或 ``base_delay`` 为负数。
        LLMError: 不可重试错误或重试耗尽。
    """
    if max_retries < 0:
        raise ValueError("max_retries 不能为负数")
    if base_delay < 0:
        raise ValueError("base_delay 不能为负数")
    attempts = max_retries + 1
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            return provider.chat(
                messages,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
            )
        except (httpx.TransportError, LLMCallError) as exc:
            last_error = exc
            retryable = not isinstance(exc, LLMCallError) or exc.retryable
            is_last = attempt == attempts - 1
            if not retryable or is_last:
                if is_last and retryable:
                    raise LLMCallError(
                        f"调用 {provider.name} 重试 {max_retries} 次后仍失败"
                    ) from exc
                raise
            delay = base_delay * (2**attempt)
            logger.warning(
                "调用 %s 失败（%s），第 %d/%d 次重试将在 %.1f 秒后开始",
                provider.name,
                exc,
                attempt + 1,
                max_retries,
                delay,
            )
            time.sleep(delay)
    raise LLMCallError(f"调用 {provider.name} 失败且没有可用结果") from last_error


def _is_cjk(char: str) -> bool:
    """判断字符是否属于中日韩文字范围。

    Args:
        char: 单个字符。

    Returns:
        属于 CJK 字符集时为 ``True``。
    """
    code = ord(char)
    return any(start <= code <= end for start, end in _CJK_RANGES)


def estimate_tokens(text: str) -> int:
    """粗略估算文本的 Token 数量。

    中日韩字符按 1 Token/字计，其余字符按约 4 字符/Token 计。

    Args:
        text: 待估算文本。

    Returns:
        估算的 Token 数，空文本返回 ``0``。
    """
    if not text:
        return 0
    cjk_count = sum(1 for char in text if _is_cjk(char))
    other_count = len(text) - cjk_count
    return max(1, cjk_count + math.ceil(other_count / 4))


def _resolve_pricing(model: str) -> ModelPrice | None:
    """按模型名查找计价信息。

    Args:
        model: 模型名称，允许带日期等后缀。

    Returns:
        匹配到的计价信息；未知模型返回 ``None``。
    """
    normalized = model.strip().lower()
    for candidate in sorted(_MODEL_PRICING, key=len, reverse=True):
        if normalized.startswith(candidate):
            return _MODEL_PRICING[candidate]
    return None


def calculate_cost(usage: Usage, model: str) -> float:
    """按模型单价估算 Token 成本（USD）。

    Args:
        usage: Token 用量。
        model: 模型名称，支持带日期后缀的前缀匹配。

    Returns:
        估算成本，单位为美元；未知模型返回 ``0.0`` 并记录警告。
    """
    price = _resolve_pricing(model)
    if price is None:
        logger.warning("未找到模型 %s 的计价信息，成本按 0 处理", model)
        return 0.0
    prompt_cost = usage.prompt_tokens / _PRICING_TOKEN_UNIT * price.input_per_million
    completion_cost = (
        usage.completion_tokens / _PRICING_TOKEN_UNIT * price.output_per_million
    )
    return prompt_cost + completion_cost


def quick_chat(
    prompt: str,
    *,
    provider: LLMProvider | None = None,
    model: str | None = None,
    system: str | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int | None = None,
) -> LLMResponse:
    """用单条用户消息快速调用 LLM。

    Args:
        prompt: 用户输入。
        provider: 已构造的提供商；为 ``None`` 时按环境变量自动创建。
        model: 覆盖默认模型。
        system: 可选的 system 提示词。
        temperature: 采样温度。
        max_tokens: 最大输出 Token 数。

    Returns:
        调用结果。

    Raises:
        LLMError: 配置缺失或调用失败。
    """
    active_provider = provider or get_provider()
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return chat_with_retry(
        active_provider,
        messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )


def chat(
    prompt: str,
    system: str | None = None,
    provider: LLMProvider | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> LLMResponse:
    """用单条用户消息发起一次对话。

    这是面向脚本与交互的便捷入口，成功调用后用量由底层
    :class:`OpenAICompatibleProvider` 自动写入全局 :data:`tracker`。

    Args:
        prompt: 用户输入。
        system: 可选的 system 提示词。
        provider: 已构造的提供商；为 ``None`` 时按环境变量自动创建。
        max_retries: 首次尝试失败后的最大重试次数。

    Returns:
        统一的调用结果，可用 ``result.content`` 或 ``result["content"]`` 读取。

    Raises:
        LLMError: 配置缺失或调用失败。
    """
    active_provider = provider or get_provider()
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return chat_with_retry(active_provider, messages, max_retries=max_retries)


def _main() -> int:
    """运行一个最小化的真实调用示例。

    Returns:
        进程退出码：0 表示成功，1 表示配置或调用失败。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    prompt = "用一句中文解释什么是 RAG。"
    logger.info("估算 prompt Token 数：%d", estimate_tokens(prompt))
    try:
        provider = get_provider()
    except LLMConfigurationError as exc:
        logger.error("初始化 LLM 提供商失败：%s", exc)
        return 1
    logger.info("使用提供商 %s，默认模型 %s", provider.name, provider.default_model)
    try:
        response = quick_chat(prompt, provider=provider, max_tokens=128)
    except LLMError as exc:
        logger.error("调用 LLM 失败：%s", exc)
        return 1
    cost = calculate_cost(response.usage, response.model)
    logger.info("provider=%s model=%s", response.provider, response.model)
    logger.info("content=%s", response.content)
    logger.info(
        "usage: prompt=%d completion=%d total=%d",
        response.usage.prompt_tokens,
        response.usage.completion_tokens,
        response.usage.total_tokens,
    )
    logger.info("estimated_cost_usd=%.8f", cost)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
