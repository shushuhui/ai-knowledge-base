"""``distribution.publisher`` 单元测试。

不触网：HTTP 层统一打桩为 ``_http_post_json``，异步用 ``asyncio.run``
驱动。运行::

    python -m pytest tests/test_publisher.py -v
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import aiohttp
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from distribution import publisher as pub
from distribution.publisher import (
    BasePublisher,
    FeishuPublisher,
    PublisherConfigError,
    PublishResult,
    TelegramPublisher,
    build_default_publishers,
    publish_daily_digest,
)

_TG_ENV = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_TARGET_CHAT_ID")
_FS_ENV = ("FEISHU_WEBHOOK_URL",)


def clear_env(monkeypatch):
    """清空全部推送相关环境变量，保证测试与真实配置隔离。

    Args:
        monkeypatch: pytest 的 monkeypatch 夹具。
    """
    for name in (*_TG_ENV, *_FS_ENV):
        monkeypatch.delenv(name, raising=False)


def stub_http(monkeypatch, status=200, body=None, exc=None):
    """打桩 ``_http_post_json`` 并收集请求。

    Args:
        monkeypatch: pytest 的 monkeypatch 夹具。
        status: 模拟 HTTP 状态码。
        body: 模拟响应体。
        exc: 非 ``None`` 时直接抛出该异常。

    Returns:
        收集 ``(url, payload)`` 的列表。
    """
    calls = []

    async def fake_post(url, payload):
        """模拟 HTTP POST。

        Args:
            url: 请求地址。
            payload: JSON 消息体。

        Returns:
            ``(status, body)``。

        Raises:
            Exception: 传入 ``exc`` 时抛出。
        """
        calls.append((url, payload))
        if exc is not None:
            raise exc
        return status, body

    monkeypatch.setattr(pub, "_http_post_json", fake_post)
    return calls


class StubPublisher(BasePublisher):
    """测试用渠道：记录收到的 digest，可选抛异常。"""

    channel = "stub"

    def __init__(self, exc=None):
        """初始化桩渠道。

        Args:
            exc: 非 ``None`` 时在 ``send_digest`` 抛出。
        """
        self.received = []
        self._exc = exc

    async def send_message(self, message):
        """记录单条消息。

        Args:
            message: 任意消息体。

        Returns:
            恒成功的发布结果。
        """
        self.received.append(message)
        return PublishResult(channel=self.channel, success=True)

    async def send_digest(self, digest):
        """记录 digest 或抛出预设异常。

        Args:
            digest: 日报。

        Returns:
            恒成功的发布结果。

        Raises:
            Exception: 构造时传入 ``exc``。
        """
        if self._exc is not None:
            raise self._exc
        self.received.append(digest)
        return PublishResult(channel=self.channel, success=True)


def test_publish_result_defaults():
    """PublishResult 缺省 message_id / error 均为 None。"""
    result = PublishResult(channel="telegram", success=True)
    assert result.message_id is None
    assert result.error is None


def test_missing_config_raises(monkeypatch):
    """渠道配置缺失时构造函数 fail-fast。"""
    clear_env(monkeypatch)
    with pytest.raises(PublisherConfigError):
        TelegramPublisher()
    with pytest.raises(PublisherConfigError):
        FeishuPublisher()


def test_telegram_env_fallback(monkeypatch):
    """TELEGRAM_CHAT_ID 缺失时回退 TELEGRAM_TARGET_CHAT_ID。"""
    clear_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok-123")
    monkeypatch.setenv("TELEGRAM_TARGET_CHAT_ID", "42")
    publisher = TelegramPublisher()
    assert publisher.channel == "telegram"


def test_telegram_send_message_ok(monkeypatch):
    """Telegram 成功回执映射为 success + message_id。"""
    clear_env(monkeypatch)
    calls = stub_http(monkeypatch, body={"ok": True, "result": {"message_id": 7}})
    publisher = TelegramPublisher(bot_token="tok-123", chat_id="42")
    result = asyncio.run(publisher.send_message("hello"))
    assert result == PublishResult(channel="telegram", success=True, message_id="7")
    url, payload = calls[0]
    assert "tok-123" in url
    assert payload["parse_mode"] == "MarkdownV2"
    assert payload["chat_id"] == "42"


def test_telegram_send_message_api_error(monkeypatch):
    """Telegram ok=false 时失败，error 含描述。"""
    clear_env(monkeypatch)
    stub_http(
        monkeypatch,
        status=400,
        body={"ok": False, "description": "Bad Request: chat not found"},
    )
    publisher = TelegramPublisher(bot_token="tok-123", chat_id="42")
    result = asyncio.run(publisher.send_message("hello"))
    assert result.success is False
    assert "chat not found" in result.error
    assert result.message_id is None


def test_telegram_redacts_token(monkeypatch):
    """网络异常中的 token 必须脱敏。"""
    clear_env(monkeypatch)
    exc = aiohttp.ClientError("boom at /bot(tok-123)/sendMessage")
    stub_http(monkeypatch, exc=exc)
    publisher = TelegramPublisher(bot_token="tok-123", chat_id="42")
    result = asyncio.run(publisher.send_message("hello"))
    assert result.success is False
    assert "tok-123" not in result.error
    assert "***" in result.error


def test_telegram_send_digest_variants(monkeypatch):
    """dict 取 telegram 字段发 MarkdownV2；str 按纯文本发送。"""
    clear_env(monkeypatch)
    calls = stub_http(monkeypatch, body={"ok": True, "result": {"message_id": 1}})
    publisher = TelegramPublisher(bot_token="tok-123", chat_id="42")

    result = asyncio.run(publisher.send_digest({"telegram": "digest-md2"}))
    assert result.success is True
    assert calls[0][1]["parse_mode"] == "MarkdownV2"

    result = asyncio.run(publisher.send_digest("📭 暂无新增知识条目"))
    assert result.success is True
    assert "parse_mode" not in calls[1][1]

    result = asyncio.run(publisher.send_digest({"markdown": "only-md"}))
    assert result.success is False
    assert "telegram" in result.error


def test_feishu_send_message_variants(monkeypatch):
    """dict 原样发送；str 自动包成 interactive 卡片。"""
    clear_env(monkeypatch)
    calls = stub_http(monkeypatch, body={"code": 0, "msg": "success"})
    publisher = FeishuPublisher(webhook_url="https://feishu.example/hook")

    card = {"msg_type": "interactive", "card": {"elements": []}}
    result = asyncio.run(publisher.send_message(card))
    assert result == PublishResult(channel="feishu", success=True)
    assert calls[0][1] is card

    result = asyncio.run(publisher.send_message("纯文本"))
    assert result.success is True
    wrapped = calls[1][1]
    assert wrapped["msg_type"] == "interactive"
    assert wrapped["card"]["elements"][0]["text"]["content"] == "纯文本"


def test_feishu_send_digest_variants(monkeypatch):
    """dict 取 feishu 卡片；缺字段时失败。"""
    clear_env(monkeypatch)
    stub_http(monkeypatch, body={"code": 0, "msg": "success"})
    publisher = FeishuPublisher(webhook_url="https://feishu.example/hook")

    result = asyncio.run(publisher.send_digest({"feishu": {"msg_type": "interactive"}}))
    assert result.success is True

    result = asyncio.run(publisher.send_digest({"telegram": "only-tg"}))
    assert result.success is False
    assert "feishu" in result.error

    result = asyncio.run(publisher.send_digest("📭 暂无新增知识条目"))
    assert result.success is True


def test_feishu_error_redacts_webhook(monkeypatch):
    """异常与业务失败中的 webhook URL 必须脱敏。"""
    clear_env(monkeypatch)
    hook = "https://feishu.example/hook/secret-key"
    exc = aiohttp.ClientError(f"cannot reach {hook}")
    stub_http(monkeypatch, exc=exc)
    publisher = FeishuPublisher(webhook_url=hook)
    result = asyncio.run(publisher.send_message("hi"))
    assert result.success is False
    assert hook not in result.error

    stub_http(monkeypatch, status=500, body=hook)
    result = asyncio.run(publisher.send_message("hi"))
    assert result.success is False
    assert hook not in result.error


def test_build_default_publishers_partial(monkeypatch):
    """只配一个渠道时返回该渠道；全缺时抛错。"""
    clear_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok-123")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    publishers = build_default_publishers()
    assert [p.channel for p in publishers] == ["telegram"]

    clear_env(monkeypatch)
    with pytest.raises(PublisherConfigError):
        build_default_publishers()


def test_publish_daily_digest_concurrent(monkeypatch):
    """统一入口并发推送，结果与渠道一一对应。"""
    clear_env(monkeypatch)
    digest = {"markdown": "md", "telegram": "tg", "feishu": {"msg_type": "interactive"}}
    monkeypatch.setattr(pub, "generate_daily_digest", lambda **kwargs: digest)
    first = StubPublisher()
    second = StubPublisher(exc=RuntimeError("boom"))
    results = asyncio.run(
        publish_daily_digest(date="2026-12-01", publishers=[first, second])
    )
    assert [r.channel for r in results] == ["stub", "stub"]
    assert results[0].success is True
    assert results[1].success is False
    assert results[1].error == "boom"
    assert first.received == [digest]


def test_publish_daily_digest_channels_selector(monkeypatch):
    """channels 按名点播：只发 telegram，且走真实渠道名。"""
    clear_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok-123")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    digest = {"markdown": "md", "telegram": "tg", "feishu": {"msg_type": "interactive"}}
    monkeypatch.setattr(pub, "generate_daily_digest", lambda **kwargs: digest)
    calls = stub_http(monkeypatch, body={"ok": True, "result": {"message_id": 9}})

    results = asyncio.run(
        publish_daily_digest(date="2026-11-26", channels=["telegram"])
    )
    assert [r.channel for r in results] == ["telegram"]
    assert results[0].success is True
    assert calls[0][1]["text"] == "tg"


def test_publish_daily_digest_channels_strict(monkeypatch):
    """点名渠道配置缺失或未知时 fail-fast；与 publishers 互斥。"""
    clear_env(monkeypatch)
    monkeypatch.setattr(pub, "generate_daily_digest", lambda **kwargs: {})
    with pytest.raises(PublisherConfigError):
        asyncio.run(publish_daily_digest(channels=["feishu"]))
    with pytest.raises(PublisherConfigError):
        asyncio.run(publish_daily_digest(channels=["slack"]))
    with pytest.raises(ValueError):
        asyncio.run(
            publish_daily_digest(publishers=[StubPublisher()], channels=["telegram"])
        )
