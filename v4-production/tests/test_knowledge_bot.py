"""``bot.knowledge_bot`` 单元测试。

覆盖意图识别、检索过滤、订阅管理、权限控制与消息分发。运行::

    python -m pytest tests/test_knowledge_bot.py -v
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bot.knowledge_bot import (
    Intent,
    KnowledgeBot,
    KnowledgeSearchEngine,
    Permission,
    PermissionManager,
    SubscriptionManager,
    format_search_results,
    recognize_intent,
)


def _write_article(directory: Path, name: str, **overrides: object) -> None:
    """写入一条测试知识条目。

    Args:
        directory: 条目目录。
        name: 文件名（含 ``.json``）。
        overrides: 覆盖默认字段的键值。
    """
    article: dict = {
        "id": "gh-1",
        "title": "ECC 编码 Agent 框架",
        "source": "github_trending",
        "source_url": "https://example.com/ecc",
        "summary": "为编码 Agent 提供技能与记忆系统",
        "content": "正文：Agent 技能、记忆与安全扫描。",
        "tags": ["agent", "tooling"],
        "status": "analyzed",
        "source_item_id": "1",
        "collected_at": "2026-12-01T10:00:00+08:00",
        "score": 100,
    }
    article.update(overrides)
    (directory / name).write_text(
        json.dumps(article, ensure_ascii=False), encoding="utf-8"
    )


@pytest.fixture()
def articles_dir(tmp_path: Path) -> Path:
    """构造含三条条目的知识条目目录。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        知识条目目录路径。
    """
    directory = tmp_path / "articles"
    directory.mkdir()
    _write_article(directory, "a.json")
    _write_article(
        directory,
        "b.json",
        id="gh-2",
        title="LLM 推理优化",
        summary="推理加速与量化",
        content="正文：LLM 推理。",
        tags=["llm"],
        collected_at="2026-11-30T09:00:00+08:00",
        score=300,
    )
    _write_article(
        directory,
        "c.json",
        id="gh-3",
        title="飞书机器人",
        summary="消息推送实践",
        content="正文：机器人推送。",
        tags=["tooling"],
        collected_at="2026-12-02T08:00:00+08:00",
        score=200,
    )
    return directory


class TestRecognizeIntent:
    """意图识别规则测试。"""

    @pytest.mark.parametrize(
        ("text", "intent", "params"),
        [
            ("/search agent", Intent.SEARCH, "agent"),
            ("/today", Intent.BROWSE_TODAY, ""),
            ("/top 10", Intent.BROWSE_TOP, "10"),
            ("/subscribe llm", Intent.SUBSCRIBE, "llm"),
            ("/unsubscribe llm", Intent.UNSUBSCRIBE, "llm"),
            ("/help", Intent.HELP, ""),
            ("/search@mybot agent", Intent.SEARCH, "agent"),
        ],
    )
    def test_command_prefix(self, text: str, intent: Intent, params: str) -> None:
        """命令前缀优先解析并给出参数。

        Args:
            text: 用户消息。
            intent: 期望意图。
            params: 期望参数串。
        """
        assert recognize_intent(text) == (intent, params)

    @pytest.mark.parametrize(
        ("text", "intent"),
        [
            ("搜索 agent 框架", Intent.SEARCH),
            ("帮我查询一下 LLM", Intent.SEARCH),
            ("今天有什么新的", Intent.BROWSE_TODAY),
            ("给我一份简报", Intent.BROWSE_TODAY),
            ("热门项目有哪些", Intent.BROWSE_TOP),
            ("订阅 agent", Intent.SUBSCRIBE),
            ("退订 agent", Intent.UNSUBSCRIBE),
            ("取消订阅 llm", Intent.UNSUBSCRIBE),
            ("帮助", Intent.HELP),
        ],
    )
    def test_natural_language(self, text: str, intent: Intent) -> None:
        """自然语言关键词按特异性匹配。

        Args:
            text: 用户消息。
            intent: 期望意图。
        """
        assert recognize_intent(text)[0] is intent

    def test_unsubscribe_beats_subscribe(self) -> None:
        """「取消订阅」命中退订而非订阅。"""
        assert recognize_intent("取消订阅 llm") == (Intent.UNSUBSCRIBE, "llm")

    def test_keyword_removed_from_params(self) -> None:
        """命中关键词后从参数中剔除。"""
        intent, params = recognize_intent("搜索 agent 框架")
        assert intent is Intent.SEARCH
        assert "搜索" not in params
        assert "agent" in params

    @pytest.mark.parametrize("text", ["", "   ", "随便聊聊", "/unknown cmd"])
    def test_unknown(self, text: str) -> None:
        """无法识别的消息返回 UNKNOWN。

        Args:
            text: 用户消息。
        """
        assert recognize_intent(text)[0] is Intent.UNKNOWN


class TestKnowledgeSearchEngine:
    """搜索引擎过滤能力测试。"""

    def test_load_and_count(self, articles_dir: Path) -> None:
        """加载目录下全部条目。"""
        engine = KnowledgeSearchEngine(articles_dir)
        assert engine.reload() == 3

    def test_keyword_search(self, articles_dir: Path) -> None:
        """关键词命中标题 / 摘要 / 正文。"""
        engine = KnowledgeSearchEngine(articles_dir)
        results = engine.search(keyword="Agent")
        assert [item["id"] for item in results] == ["gh-1"]
        assert engine.search(keyword="不存在的词") == []

    def test_tag_filter_requires_all(self, articles_dir: Path) -> None:
        """多标签为 AND 语义。"""
        engine = KnowledgeSearchEngine(articles_dir)
        assert [item["id"] for item in engine.search(tags=["tooling"])] == [
            "gh-3",
            "gh-1",
        ]
        assert engine.search(tags=["agent", "llm"]) == []

    def test_date_range(self, articles_dir: Path) -> None:
        """日期范围过滤按 collected_at 的日期部分闭区间匹配。"""
        engine = KnowledgeSearchEngine(articles_dir)
        results = engine.search(date_from=date(2026, 11, 30), date_to=date(2026, 12, 1))
        assert [item["id"] for item in results] == ["gh-1", "gh-2"]

    def test_today(self, articles_dir: Path) -> None:
        """today 返回参考日期当天采集的条目。"""
        engine = KnowledgeSearchEngine(articles_dir)
        assert [item["id"] for item in engine.today(date(2026, 12, 1))] == ["gh-1"]
        assert engine.today(date(2026, 1, 1)) == []

    def test_top_sorted_by_score(self, articles_dir: Path) -> None:
        """top 按热度倒序取前 N 条。"""
        engine = KnowledgeSearchEngine(articles_dir)
        assert [item["id"] for item in engine.top(2)] == ["gh-2", "gh-3"]

    def test_weighted_ranking(self, tmp_path: Path) -> None:
        """标题命中加权高于摘要 / 正文命中，不受新旧与热度干扰。"""
        directory = tmp_path / "articles"
        directory.mkdir()
        _write_article(
            directory,
            "old.json",
            id="gh-10",
            title="RAG 全景指南",
            summary="综述文章。",
            content="无关键词正文。",
            collected_at="2026-11-01T10:00:00+08:00",
            score=1,
        )
        _write_article(
            directory,
            "new.json",
            id="gh-11",
            title="无关标题",
            summary="一般内容。",
            content="rag 出现在正文里。",
            collected_at="2026-12-01T10:00:00+08:00",
            score=999,
        )
        engine = KnowledgeSearchEngine(directory)
        results = engine.search(keyword="RAG")
        assert [item["id"] for item in results] == ["gh-10", "gh-11"]

    def test_format_search_results(self, articles_dir: Path) -> None:
        """公共渲染函数回显查询词并列出条目标题。"""
        engine = KnowledgeSearchEngine(articles_dir)
        results = engine.search(keyword="agent")
        text = format_search_results(results, query="agent")
        assert "【搜索结果：agent】" in text
        assert "ECC" in text

    def test_missing_dir_raises(self, tmp_path: Path) -> None:
        """目录不存在时抛出 FileNotFoundError。"""
        with pytest.raises(FileNotFoundError):
            KnowledgeSearchEngine(tmp_path / "missing")


class TestSubscriptionManager:
    """订阅管理测试。"""

    def test_subscribe_and_list(self) -> None:
        """订阅后可查询，重复订阅返回 False。"""
        manager = SubscriptionManager()
        assert manager.subscribe("u1", "agent") is True
        assert manager.subscribe("u1", "agent") is False
        assert manager.subscribe("u1", "llm") is True
        assert manager.list_subscriptions("u1") == ["agent", "llm"]
        assert manager.list_subscriptions("u2") == []

    def test_unsubscribe(self) -> None:
        """退订移除主题，未订阅返回 False。"""
        manager = SubscriptionManager()
        manager.subscribe("u1", "agent")
        assert manager.unsubscribe("u1", "agent") is True
        assert manager.unsubscribe("u1", "agent") is False
        assert manager.list_subscriptions("u1") == []

    def test_empty_arguments_raise(self) -> None:
        """空用户或空主题抛出 ValueError。"""
        manager = SubscriptionManager()
        with pytest.raises(ValueError):
            manager.subscribe("", "agent")
        with pytest.raises(ValueError):
            manager.subscribe("u1", "  ")

    def test_persistence_round_trip(self, tmp_path: Path) -> None:
        """订阅落盘后重启可恢复。"""
        storage = tmp_path / "subs.json"
        manager = SubscriptionManager(storage)
        manager.subscribe("u1", "agent")
        reloaded = SubscriptionManager(storage)
        assert reloaded.list_subscriptions("u1") == ["agent"]


class TestPermissionManager:
    """三级权限测试。"""

    def test_default_read(self) -> None:
        """未授权用户默认 READ。"""
        manager = PermissionManager()
        assert manager.get("u1") is Permission.READ
        assert manager.has_permission("u1", Permission.READ) is True
        assert manager.has_permission("u1", Permission.WRITE) is False

    def test_grant_and_revoke(self) -> None:
        """授权提升权限，撤销回落默认。"""
        manager = PermissionManager()
        manager.grant("u1", Permission.WRITE)
        assert manager.has_permission("u1", Permission.WRITE) is True
        assert manager.has_permission("u1", Permission.DELETE) is False
        assert manager.revoke("u1") is True
        assert manager.revoke("u1") is False
        assert manager.get("u1") is Permission.READ

    def test_require_raises(self) -> None:
        """权限不足时 require 抛出 PermissionError。"""
        manager = PermissionManager()
        manager.require("u1", Permission.READ)
        with pytest.raises(PermissionError):
            manager.require("u1", Permission.WRITE)


class TestKnowledgeBotHandleMessage:
    """统一入口分发与权限校验测试。"""

    @pytest.fixture()
    def bot(self, articles_dir: Path, tmp_path: Path) -> KnowledgeBot:
        """构造带订阅持久化的机器人。

        Args:
            articles_dir: 知识条目目录。
            tmp_path: pytest 临时目录。

        Returns:
            KnowledgeBot 实例。
        """
        return KnowledgeBot(
            articles_dir=articles_dir,
            subscriptions_path=tmp_path / "subs.json",
        )

    def test_search_dispatch(self, bot: KnowledgeBot) -> None:
        """搜索消息分发到搜索处理器。"""
        reply = bot.handle_message("u1", "/search Agent")
        assert "【搜索结果：Agent】" in reply
        assert "ECC" in reply

    def test_search_with_filters(self, bot: KnowledgeBot) -> None:
        """搜索支持 tag / 日期过滤键。"""
        reply = bot.handle_message("u1", "/search tag:llm")
        assert "LLM 推理优化" in reply
        assert bot.handle_message("u1", "/search after:2099-01-01") == (
            "【搜索结果】\n未找到匹配的知识条目。"
        )

    def test_search_bad_date(self, bot: KnowledgeBot) -> None:
        """日期格式非法时返回提示。"""
        reply = bot.handle_message("u1", "/search after:2026/12/01")
        assert "YYYY-MM-DD" in reply

    def test_today_dispatch(self, bot: KnowledgeBot) -> None:
        """自然语言「简报」走今日处理器。"""
        reply = bot.handle_message("u1", "简报")
        assert "【今日简报】" in reply

    def test_top_dispatch(self, bot: KnowledgeBot) -> None:
        """热榜按条数参数截取。"""
        reply = bot.handle_message("u1", "/top 1")
        assert "【热门条目】（共 1 条）" in reply
        assert "LLM 推理优化" in reply

    def test_subscribe_requires_write(self, bot: KnowledgeBot) -> None:
        """默认 READ 用户订阅被拒，授予 WRITE 后成功。"""
        denied = bot.handle_message("u1", "/subscribe agent")
        assert "WRITE" in denied
        bot.permission_manager.grant("u1", Permission.WRITE)
        reply = bot.handle_message("u1", "/subscribe agent")
        assert "已订阅「agent」" in reply
        assert "当前订阅：agent" in reply

    def test_unsubscribe_dispatch(self, bot: KnowledgeBot) -> None:
        """退订走订阅处理器的移除分支。"""
        bot.permission_manager.grant("u1", Permission.WRITE)
        bot.handle_message("u1", "/subscribe agent")
        reply = bot.handle_message("u1", "退订 agent")
        assert "已退订「agent」" in reply
        assert "（无）" in reply

    def test_subscribe_usage(self, bot: KnowledgeBot) -> None:
        """缺少主题时返回用法提示。"""
        bot.permission_manager.grant("u1", Permission.WRITE)
        assert "例如" in bot.handle_message("u1", "/subscribe")

    def test_help_and_unknown(self, bot: KnowledgeBot) -> None:
        """帮助返回指令列表，未知意图返回提示。"""
        assert "/search" in bot.handle_message("u1", "/help")
        assert "没有识别出你的意图" in bot.handle_message("u1", "随便聊聊")
