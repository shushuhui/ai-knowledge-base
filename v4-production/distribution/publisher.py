"""推送模块：把 formatter 产出的日报分发到 Telegram 与飞书。

职责边界：``formatter.py`` 只负责渲染，本模块只负责网络发送。输入为
``generate_daily_digest()`` 的返回值——当日有文章时为三种格式的 dict::

    {"markdown": str, "telegram": str, "feishu": dict}

当日无文章时为提示字符串 ``"📭 {date} 暂无新增知识条目"``。

能力一览：
- ``BasePublisher``：渠道抽象基类，定义 ``send_message`` / ``send_digest``。
- ``TelegramPublisher``：Bot API 发送 MarkdownV2 消息，aiohttp 异步、
  总超时 30 秒。
- ``FeishuPublisher``：自定义机器人 webhook 发送 interactive 卡片。
- ``FilePublisher`` / ``publish_file``：把日报落盘为 Markdown（默认
  ``exports/digest-YYYY-MM-DD.md``），零配置、无网络也能看。
- ``PublishResult``：单次发布结果（channel / success / message_id / error）。
- ``publish_daily_digest``：统一异步入口，生成日报并 ``asyncio.gather``
  并发推送全渠道，失败互不影响。

HTTP 层对 429/5xx/网络错误做指数退避重试（tenacity，至多 3 次），
重试仍失败才折算 ``PublishResult`` 失败。

环境变量：
- Telegram：``TELEGRAM_BOT_TOKEN`` 与 ``TELEGRAM_CHAT_ID``（兼容旧名
  ``TELEGRAM_TARGET_CHAT_ID``）。
- 飞书：``FEISHU_WEBHOOK_URL``。
- 代理：``HTTPS_PROXY`` 等标准变量（``trust_env`` 生效）。
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    retry_if_result,
    stop_after_attempt,
)

from distribution.formatter import generate_daily_digest

logger = logging.getLogger(__name__)

__all__ = [
    "BasePublisher",
    "FeishuPublisher",
    "FilePublisher",
    "PublishResult",
    "PublisherConfigError",
    "TelegramPublisher",
    "build_default_publishers",
    "publish_daily_digest",
    "publish_file",
]

# 单次 HTTP 请求总超时（秒）。
_TIMEOUT_SECONDS = 30.0
_TELEGRAM_API_BASE = "https://api.telegram.org"
_REDACTED = "***"

# 失败重试：至多 3 次，指数退避 base * 2^(n-1)，封顶 _RETRY_MAX_DELAY。
_RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY = 1.0
_RETRY_MAX_DELAY = 8.0
# 这些状态码视为暂时性错误（限流 / 网关抖动），值得退避重试。
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True)
class PublishResult:
    """单次发布结果。

    Attributes:
        channel: 渠道名，如 ``telegram`` / ``feishu``。
        success: 是否发布成功。
        message_id: 渠道侧消息 ID；飞书 webhook 不返回 ID 时为 ``None``。
        error: 失败原因（已脱敏）；成功时为 ``None``。
    """

    channel: str
    success: bool
    message_id: str | None = None
    error: str | None = None


class PublisherConfigError(RuntimeError):
    """推送渠道配置缺失或非法时抛出。"""


class BasePublisher(ABC):
    """推送渠道抽象基类。

    子类实现 ``send_message``（单条消息）与 ``send_digest``（整份日报）。
    两者均不得把网络异常抛给调用方：失败统一折算为 ``success=False``
    的 ``PublishResult``，便于上层 ``asyncio.gather`` 汇总。
    """

    channel: str = "base"

    @abstractmethod
    async def send_message(self, message: Any) -> PublishResult:
        """发送单条消息。

        Args:
            message: 渠道原生消息体：Telegram 为 MarkdownV2 字符串，
                飞书为消息 dict（纯文本会自动包成卡片）。

        Returns:
            本次发布结果。
        """

    @abstractmethod
    async def send_digest(self, digest: dict[str, Any] | str) -> PublishResult:
        """发送 ``generate_daily_digest()`` 产出的日报。

        Args:
            digest: 三格式 dict，或无文章时的提示字符串。

        Returns:
            本次发布结果。
        """

    def _failure(self, error: str) -> PublishResult:
        """构造失败结果并记录告警日志。

        Args:
            error: 失败原因，提交前自动脱敏。

        Returns:
            ``success=False`` 的发布结果。
        """
        error = self._redact(error)
        logger.warning("[Publisher] %s 发送失败：%s", self.channel, error)
        return PublishResult(channel=self.channel, success=False, error=error)

    def _redact(self, text: str) -> str:
        """对错误文本脱敏；默认原样返回，子类覆盖以擦除自身密钥。

        Args:
            text: 原始错误文本。

        Returns:
            脱敏后的文本。
        """
        return text


async def _http_post_once(url: str, payload: dict[str, Any]) -> tuple[int, Any]:
    """单次 POST JSON，不做重试（供重试包装层调用）。

    Args:
        url: 请求地址。
        payload: JSON 消息体。

    Returns:
        ``(status, body)``；``body`` 已按 JSON 解析（可能非 dict）。

    Raises:
        aiohttp.ClientError: 连接或协议错误。
        TimeoutError: 总耗时超过 30 秒。
        ValueError: 响应体不是合法 JSON。
    """
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS)
    # trust_env=True：代理遵循 HTTP_PROXY / HTTPS_PROXY 等标准环境变量。
    async with (
        aiohttp.ClientSession(timeout=timeout, trust_env=True) as session,
        session.post(url, json=payload) as response,
    ):
        body = await response.json(content_type=None)
        return response.status, body


def _retry_wait(retry_state: RetryCallState) -> float:
    """指数退避策略：``base * 2^(n-1)``，封顶 ``_RETRY_MAX_DELAY``。

    Args:
        retry_state: tenacity 重试状态。

    Returns:
        本次重试前的等待秒数。
    """
    delay = _RETRY_BASE_DELAY * (2 ** (retry_state.attempt_number - 1))
    return min(delay, _RETRY_MAX_DELAY)


def _is_transient_outcome(outcome: tuple[int, Any]) -> bool:
    """判断响应状态码是否为暂时性错误。

    Args:
        outcome: ``_http_post_once`` 的返回值。

    Returns:
        状态码属于 ``_RETRY_STATUSES`` 时为 ``True``。
    """
    return outcome[0] in _RETRY_STATUSES


def _retry_error_outcome(retry_state: RetryCallState) -> Any:
    """重试耗尽时的收尾：返回最后一次结果，最后一次是异常则原样抛出。

    Args:
        retry_state: tenacity 重试状态。

    Returns:
        最后一次调用的结果。

    Raises:
        BaseException: 最后一次调用以异常结束时，抛出该异常。
    """
    outcome = retry_state.outcome
    return outcome.result() if outcome is not None else None


@retry(
    stop=stop_after_attempt(_RETRY_ATTEMPTS),
    wait=_retry_wait,
    retry=(
        retry_if_result(_is_transient_outcome)
        | retry_if_exception_type((aiohttp.ClientError, TimeoutError, ValueError))
    ),
    retry_error_callback=_retry_error_outcome,
)
async def _http_post_json(url: str, payload: dict[str, Any]) -> tuple[int, Any]:
    """POST JSON 并返回状态码与响应体（带指数退避重试）。

    429/5xx/网络错误视为暂时性失败，退避后至多重试 3 次；重试耗尽后
    返回最后一次响应，或以最后一次异常抛出。

    Args:
        url: 请求地址。
        payload: JSON 消息体。

    Returns:
        ``(status, body)``；``body`` 已按 JSON 解析（可能非 dict）。

    Raises:
        aiohttp.ClientError: 连接或协议错误（重试耗尽后仍失败）。
        TimeoutError: 总耗时超过 30 秒（重试耗尽后仍失败）。
        ValueError: 响应体不是合法 JSON（重试耗尽后仍失败）。
    """
    return await _http_post_once(url, payload)


class TelegramPublisher(BasePublisher):
    """Telegram Bot API 推送渠道。

    通过 ``sendMessage`` 发送 MarkdownV2 消息；配置来自构造参数或环境
    变量 ``TELEGRAM_BOT_TOKEN``、``TELEGRAM_CHAT_ID``（兼容旧名
    ``TELEGRAM_TARGET_CHAT_ID``），缺失时抛出 ``PublisherConfigError``。
    网络请求使用 aiohttp，总超时 30 秒；错误信息中的 token 会被脱敏。

    渠道限制（以官方文档为准）：单条消息 ≤ 4096 字符（formatter 已做
    截断）；建议单会话 ≈ 1 条/秒、全 bot ≈ 30 条/秒，超限返回 429 并带
    ``retry_after``，本模块按指数退避重试至多 3 次；鉴权为 URL 中的
    bot token，注意勿落入日志（本类已脱敏）。
    """

    channel = "telegram"

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
    ) -> None:
        """初始化 Telegram 渠道。

        Args:
            bot_token: Bot token；缺省读 ``TELEGRAM_BOT_TOKEN``。
            chat_id: 目标会话 ID；缺省读 ``TELEGRAM_CHAT_ID``，回退
                ``TELEGRAM_TARGET_CHAT_ID``。

        Raises:
            PublisherConfigError: token 或 chat_id 均无法获得时。
        """
        self._bot_token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self._chat_id = (
            chat_id
            or os.getenv("TELEGRAM_CHAT_ID")
            or os.getenv("TELEGRAM_TARGET_CHAT_ID", "")
        ).strip()
        if not self._bot_token or not self._chat_id:
            raise PublisherConfigError(
                "TelegramPublisher 缺少配置：需要 TELEGRAM_BOT_TOKEN 与 "
                "TELEGRAM_CHAT_ID（或 TELEGRAM_TARGET_CHAT_ID）"
            )
        self._url = f"{_TELEGRAM_API_BASE}/bot{self._bot_token}/sendMessage"

    async def send_message(self, message: str) -> PublishResult:
        """发送 MarkdownV2 消息。

        Args:
            message: 已按 MarkdownV2 转义的文本（formatter 产出）。

        Returns:
            本次发布结果；失败时 ``error`` 已脱敏。
        """
        return await self._send(
            {
                "chat_id": self._chat_id,
                "text": message,
                "parse_mode": "MarkdownV2",
                "disable_web_page_preview": True,
            }
        )

    async def send_digest(self, digest: dict[str, Any] | str) -> PublishResult:
        """发送日报：dict 取 ``telegram`` 格式，字符串按纯文本发送。

        ``generate_daily_digest()`` 无文章时返回提示字符串，其中不含
        MarkdownV2 标记，按纯文本发送可免转义、最安全。

        Args:
            digest: 三格式 dict，或无文章时的提示字符串。

        Returns:
            本次发布结果。
        """
        if isinstance(digest, dict):
            text = digest.get("telegram")
            if not isinstance(text, str) or not text:
                return self._failure("日报缺少 telegram 格式内容")
            return await self.send_message(text)
        return await self._send({"chat_id": self._chat_id, "text": str(digest)})

    async def _send(self, payload: dict[str, Any]) -> PublishResult:
        """发送 Telegram 请求并映射为发布结果。

        Args:
            payload: ``sendMessage`` 请求体。

        Returns:
            本次发布结果。
        """
        try:
            status, body = await _http_post_json(self._url, payload)
        except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
            return self._failure(str(exc))
        if status != 200 or not isinstance(body, dict) or not body.get("ok"):
            if isinstance(body, dict):
                detail = str(body.get("description", body))
            else:
                detail = str(body)
            return self._failure(f"HTTP {status}: {detail}")
        result = body.get("result") or {}
        message_id = result.get("message_id")
        logger.info("[Publisher] telegram 发送成功 message_id=%s", message_id)
        return PublishResult(
            channel=self.channel,
            success=True,
            message_id=str(message_id) if message_id is not None else None,
        )

    def _redact(self, text: str) -> str:
        """把错误文本中的 bot token 替换为占位符。

        Args:
            text: 原始错误文本。

        Returns:
            脱敏后的文本。
        """
        return text.replace(self._bot_token, _REDACTED)


def _feishu_text_card(text: str) -> dict[str, Any]:
    """把纯文本包成仅正文的飞书 interactive 卡片。

    Args:
        text: lark_md 正文。

    Returns:
        可直接 POST 到 webhook 的消息 dict。
    """
    return {
        "msg_type": "interactive",
        "card": {
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": text}},
            ],
        },
    }


class FeishuPublisher(BasePublisher):
    """飞书自定义机器人 webhook 推送渠道。

    发送 interactive 卡片；配置来自构造参数或环境变量
    ``FEISHU_WEBHOOK_URL``，缺失时抛出 ``PublisherConfigError``。
    错误信息中的 webhook URL 会被脱敏。

    渠道限制（以官方文档为准）：自定义机器人 ≈ 100 次/分钟，超限返回
    非 0 code，本模块按指数退避重试至多 3 次；鉴权在 webhook URL 本身
    （可另配加签/关键词/IP 白名单），URL 勿落入日志（本类已脱敏）；
    卡片消息体积较大，注意别超平台单条上限。
    """

    channel = "feishu"

    def __init__(self, webhook_url: str | None = None) -> None:
        """初始化飞书渠道。

        Args:
            webhook_url: 自定义机器人 webhook 地址；缺省读
                ``FEISHU_WEBHOOK_URL``。

        Raises:
            PublisherConfigError: webhook 地址无法获得时。
        """
        self._webhook_url = (webhook_url or os.getenv("FEISHU_WEBHOOK_URL", "")).strip()
        if not self._webhook_url:
            raise PublisherConfigError(
                "FeishuPublisher 缺少配置：需要 FEISHU_WEBHOOK_URL"
            )

    async def send_message(self, message: dict[str, Any] | str) -> PublishResult:
        """发送卡片消息。

        Args:
            message: 飞书消息 dict（含 ``msg_type``）；传字符串时自动
                包成仅正文的 interactive 卡片。

        Returns:
            本次发布结果；webhook 不返回消息 ID，``message_id`` 为
            ``None``。
        """
        payload = (
            message if isinstance(message, dict) else _feishu_text_card(str(message))
        )
        return await self._send(payload)

    async def send_digest(self, digest: dict[str, Any] | str) -> PublishResult:
        """发送日报：dict 取 ``feishu`` 卡片，字符串自动包卡。

        Args:
            digest: 三格式 dict，或无文章时的提示字符串。

        Returns:
            本次发布结果。
        """
        if isinstance(digest, dict):
            card = digest.get("feishu")
            if not isinstance(card, dict):
                return self._failure("日报缺少 feishu 格式内容")
            return await self.send_message(card)
        return await self.send_message(str(digest))

    async def _send(self, payload: dict[str, Any]) -> PublishResult:
        """POST webhook 并映射为发布结果。

        Args:
            payload: 飞书消息 dict。

        Returns:
            本次发布结果。
        """
        try:
            status, body = await _http_post_json(self._webhook_url, payload)
        except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
            return self._failure(str(exc))
        if status != 200:
            return self._failure(f"HTTP {status}: {body}")
        if not isinstance(body, dict):
            return self._failure(f"响应格式异常：{body}")
        code = body.get("code", body.get("StatusCode"))
        if code != 0:
            detail = body.get("msg") or body.get("StatusMessage") or body
            return self._failure(f"code={code}: {detail}")
        logger.info("[Publisher] feishu 发送成功")
        return PublishResult(channel=self.channel, success=True)

    def _redact(self, text: str) -> str:
        """把错误文本中的 webhook URL 替换为占位符。

        Args:
            text: 原始错误文本。

        Returns:
            脱敏后的文本。
        """
        return text.replace(self._webhook_url, _REDACTED)


def publish_file(content: str, filename: str | Path) -> Path:
    """把文本内容写入文件（UTF-8，自动创建父目录，同名覆盖）。

    Args:
        content: 要写入的文本内容。
        filename: 目标文件路径。

    Returns:
        写入后的文件路径。

    Raises:
        OSError: 目录创建或文件写入失败。
    """
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    logger.info("[Publisher] file 已写入 %s", path)
    return path


class FilePublisher(BasePublisher):
    """文件导出渠道：把日报落盘为 Markdown，零凭据、无网络也能看。

    默认写入 ``exports/digest-YYYY-MM-DD.md``（对齐 AGENTS.md：``exports/``
    为人读派生汇总、非真相源，可随时重建，同名覆盖）。适合 Telegram 未
    配置时本地预览，或留档后另行分发。渠道限制：无（仅受本地磁盘约束）。
    成功时 ``message_id`` 为写入文件的绝对路径。
    """

    channel = "file"

    def __init__(
        self,
        output_dir: str | Path = "exports",
        date: str | datetime.date | None = None,
    ) -> None:
        """初始化文件导出渠道。

        Args:
            output_dir: 输出目录，默认 ``exports``。
            date: 文件名用的日期；``None`` 表示发送当天，也接受
                ``"YYYY-MM-DD"`` 字符串或 ``datetime.date`` 对象。
        """
        self._output_dir = Path(output_dir)
        if isinstance(date, datetime.datetime):
            date = date.date()
        self._date = date.isoformat() if isinstance(date, datetime.date) else date

    def _target(self) -> Path:
        """计算目标文件路径。

        Returns:
            ``{output_dir}/digest-{date}.md``；日期缺省取当天。
        """
        day = self._date or datetime.date.today().isoformat()
        return self._output_dir / f"digest-{day}.md"

    async def send_message(self, message: str) -> PublishResult:
        """把文本写入当日简报文件。

        Args:
            message: 纯文本内容（如 formatter 的 ``markdown`` 格式日报）。

        Returns:
            本次发布结果；成功时 ``message_id`` 为写入文件的绝对路径。
        """
        if not isinstance(message, str):
            return self._failure("FilePublisher 仅接受文本内容")
        try:
            path = publish_file(message, self._target())
        except OSError as exc:
            return self._failure(str(exc))
        return PublishResult(
            channel=self.channel, success=True, message_id=str(path.resolve())
        )

    async def send_digest(self, digest: dict[str, Any] | str) -> PublishResult:
        """把日报写入文件：dict 取 ``markdown`` 格式，字符串原样写入。

        Args:
            digest: 三格式 dict，或无文章时的提示字符串。

        Returns:
            本次发布结果；成功时 ``message_id`` 为文件路径。
        """
        if isinstance(digest, dict):
            text = digest.get("markdown")
            if not isinstance(text, str) or not text:
                return self._failure("日报缺少 markdown 格式内容")
            return await self.send_message(text)
        return await self.send_message(str(digest))


# 渠道名到构造类的注册表（dict 保序）。
_CHANNEL_FACTORIES: dict[str, type[BasePublisher]] = {
    "telegram": TelegramPublisher,
    "feishu": FeishuPublisher,
    "file": FilePublisher,
}
# 默认渠道：网络推送（file 是本地导出，需显式点名）。
_DEFAULT_CHANNELS: tuple[str, ...] = ("telegram", "feishu")


def build_default_publishers() -> list[BasePublisher]:
    """按环境变量构建可用的默认推送渠道。

    Telegram 与飞书分别构造；某渠道配置缺失时记录告警并跳过，不影响
    其它渠道。全部缺失时抛错，避免“日报生成了却无人收到”。

    Returns:
        可用渠道列表，顺序为 Telegram、飞书。

    Raises:
        PublisherConfigError: 两个渠道都未配置。
    """
    publishers: list[BasePublisher] = []
    for name in _DEFAULT_CHANNELS:
        try:
            publishers.append(_CHANNEL_FACTORIES[name]())
        except PublisherConfigError as exc:
            logger.warning("[Publisher] 跳过未配置的渠道：%s", exc)
    if not publishers:
        raise PublisherConfigError(
            "没有任何推送渠道可用：请配置 Telegram 或飞书环境变量"
        )
    return publishers


def _build_named_publishers(
    channels: Sequence[str],
    date: str | datetime.date | None = None,
) -> list[BasePublisher]:
    """按渠道名严格构建推送渠道。

    显式点名的渠道配置缺失时直接抛错（fail-fast），不静默跳过——
    调用方点名了渠道，跳过会造成“以为发了其实没发”。``file`` 渠道
    会把 ``date`` 传给 ``FilePublisher``，使文件名与日报日期一致。

    Args:
        channels: 渠道名列表，可选 ``"telegram"`` / ``"feishu"`` / ``"file"``。
        date: 统计日期，透传给 ``FilePublisher`` 命名文件；``None`` 表示
            发送当天。

    Returns:
        与入参同序的渠道实例列表。

    Raises:
        PublisherConfigError: 渠道名未知，或被点名的渠道配置缺失。
    """
    publishers: list[BasePublisher] = []
    for name in channels:
        key = str(name).strip().lower()
        factory = _CHANNEL_FACTORIES.get(key)
        if factory is None:
            known = " / ".join(sorted(_CHANNEL_FACTORIES))
            raise PublisherConfigError(f"未知渠道 {name!r}，可选：{known}")
        if key == "file":
            publishers.append(FilePublisher(date=date))
        else:
            publishers.append(factory())
    return publishers


async def publish_daily_digest(
    knowledge_dir: str | Path = "knowledge/articles",
    date: str | datetime.date | None = None,
    top_n: int = 5,
    publishers: Sequence[BasePublisher] | None = None,
    channels: Sequence[str] | None = None,
    articles: Sequence[dict[str, Any]] | None = None,
) -> list[PublishResult]:
    """生成当日日报并并发推送到所有渠道。

    调用 ``generate_daily_digest()`` 产出 Markdown / Telegram / 飞书三种
    格式，随后 ``asyncio.gather`` 并发调用各渠道 ``send_digest``。单个
    渠道失败不影响其它渠道，异常统一折算为 ``success=False`` 结果。

    Args:
        knowledge_dir: 文章目录，默认 ``knowledge/articles``。
        date: 统计日期；``None`` 表示今天，也接受 ``"YYYY-MM-DD"``
            字符串或 ``datetime.date`` 对象。
        top_n: 每个 category 收录的最大条数，默认 5。
        publishers: 目标渠道实例；与 ``channels`` 二选一，都缺省时按
            环境变量构建默认渠道（未配置的跳过并告警）。
        channels: 按名点播渠道，可选 ``"telegram"`` / ``"feishu"`` /
            ``"file"``，如 ``["telegram"]``；被点名渠道配置缺失时直接
            抛错。与 ``publishers`` 互斥。
        articles: 直接给定的文章集（如 ``daily_digest.py`` 质量过滤后
            的结果）；``None`` 表示从 ``knowledge_dir`` 加载。

    Returns:
        与目标渠道一一对应的发布结果列表。

    Raises:
        ValueError: ``publishers`` 与 ``channels`` 同时传入。
        PublisherConfigError: 渠道配置缺失或渠道名未知；或都未传且
            没有任何默认渠道可用。
    """
    if publishers is not None and channels is not None:
        raise ValueError("publishers 与 channels 只能二选一")
    digest = generate_daily_digest(
        knowledge_dir=knowledge_dir, date=date, top_n=top_n, articles=articles
    )
    if publishers is not None:
        targets = list(publishers)
    elif channels is not None:
        targets = _build_named_publishers(channels, date=date)
    else:
        targets = build_default_publishers()
    outcomes = await asyncio.gather(
        *(target.send_digest(digest) for target in targets),
        return_exceptions=True,
    )
    results: list[PublishResult] = []
    for target, outcome in zip(targets, outcomes):
        if isinstance(outcome, BaseException):
            logger.error("[Publisher] %s 推送异常：%s", target.channel, outcome)
            results.append(
                PublishResult(
                    channel=target.channel,
                    success=False,
                    error=str(outcome),
                )
            )
        else:
            results.append(outcome)
    succeeded = sum(1 for item in results if item.success)
    logger.info("[Publisher] 日报推送完成：%d/%d 渠道成功", succeeded, len(results))
    return results
