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
    LLMReranker,
    LocalReranker,
    Permission,
    PermissionManager,
    SearchHistory,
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
            ("/next", Intent.NEXT, ""),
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
            ("下一页", Intent.NEXT),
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
            history_path=tmp_path / "history.jsonl",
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


class TestSynonymExpansion:
    """同义词扩展测试：``synonyms.json`` 让查询词自动扩展。"""

    @pytest.fixture()
    def synonym_articles(self, tmp_path: Path) -> Path:
        """构造一条只含中文词、一条只含英文词的条目目录。

        Args:
            tmp_path: pytest 临时目录。

        Returns:
            知识条目目录路径。
        """
        directory = tmp_path / "articles"
        directory.mkdir()
        _write_article(
            directory,
            "cn.json",
            id="gh-1",
            title="智能体工作流实践",
            summary="多智能体协作。",
            content="正文：智能体编排。",
            tags=["workflow"],
        )
        _write_article(
            directory,
            "en.json",
            id="gh-2",
            title="Agent workflow guide",
            summary="Multi-agent orchestration.",
            content="Body: agent orchestration.",
            tags=["workflow"],
        )
        return directory

    @staticmethod
    def _write_synonyms(directory: Path) -> Path:
        """在条目目录的上级写入 synonyms.json（即自动发现位置）。

        Args:
            directory: 知识条目目录。

        Returns:
            同义词文件路径。
        """
        path = directory.parent / "synonyms.json"
        path.write_text(
            json.dumps({"智能体": ["agent"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    def test_query_expands_to_synonyms(
        self, synonym_articles: Path, tmp_path: Path
    ) -> None:
        """搜「智能体」也命中只含 agent 的条目。"""
        self._write_synonyms(synonym_articles)
        engine = KnowledgeSearchEngine(synonym_articles)
        ids = {item["id"] for item in engine.search(keyword="智能体")}
        assert ids == {"gh-1", "gh-2"}

    def test_expansion_is_symmetric(
        self, synonym_articles: Path, tmp_path: Path
    ) -> None:
        """反向同样成立：搜 agent 也命中只含智能体的条目。"""
        self._write_synonyms(synonym_articles)
        engine = KnowledgeSearchEngine(synonym_articles)
        ids = {item["id"] for item in engine.search(keyword="agent")}
        assert ids == {"gh-1", "gh-2"}

    def test_without_synonyms_no_cross_match(
        self, synonym_articles: Path, tmp_path: Path
    ) -> None:
        """无同义词文件时不跨界匹配（对照组）。"""
        engine = KnowledgeSearchEngine(
            synonym_articles, synonyms_path=tmp_path / "missing.json"
        )
        assert [item["id"] for item in engine.search(keyword="智能体")] == ["gh-1"]

    def test_invalid_synonyms_json_is_ignored(self, synonym_articles: Path) -> None:
        """损坏的 synonyms.json 记警告并按无同义词运行，不抛异常。"""
        self._write_synonyms(synonym_articles).write_text(
            "{ not json", encoding="utf-8"
        )
        engine = KnowledgeSearchEngine(synonym_articles)
        assert [item["id"] for item in engine.search(keyword="智能体")] == ["gh-1"]

    def test_expand_query_lists_terms(self, synonym_articles: Path) -> None:
        """expand_query 返回原词与同义词。"""
        self._write_synonyms(synonym_articles)
        engine = KnowledgeSearchEngine(synonym_articles)
        assert set(engine.expand_query("智能体")) == {"智能体", "agent"}


class TestSearchHistory:
    """搜索历史测试：查询与点击追加到 JSONL。"""

    @staticmethod
    def _events(tmp_path: Path) -> list[dict]:
        """读取历史文件中的全部事件。

        Args:
            tmp_path: pytest 临时目录。

        Returns:
            事件字典列表。
        """
        path = tmp_path / "history.jsonl"
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def test_search_records_query_event(
        self, articles_dir: Path, tmp_path: Path
    ) -> None:
        """每次搜索追加一条 query 事件，含用户、查询串与结果数。"""
        bot = KnowledgeBot(
            articles_dir=articles_dir,
            subscriptions_path=tmp_path / "subs.json",
            history_path=tmp_path / "history.jsonl",
        )
        bot.handle_message("u1", "/search Agent")
        [event] = self._events(tmp_path)
        assert event["event"] == "query"
        assert event["user_id"] == "u1"
        assert event["query"] == "Agent"
        assert event["results"] >= 1
        assert event["ts"]

    def test_click_recorded(self, articles_dir: Path, tmp_path: Path) -> None:
        """record_click 追加 click 事件。"""
        bot = KnowledgeBot(
            articles_dir=articles_dir,
            subscriptions_path=tmp_path / "subs.json",
            history_path=tmp_path / "history.jsonl",
        )
        bot.record_click("u1", "gh-1", query="Agent")
        [event] = self._events(tmp_path)
        assert event["event"] == "click"
        assert event["article_id"] == "gh-1"
        assert event["query"] == "Agent"

    def test_non_search_not_recorded(self, articles_dir: Path, tmp_path: Path) -> None:
        """非搜索消息不产生历史事件。"""
        bot = KnowledgeBot(
            articles_dir=articles_dir,
            subscriptions_path=tmp_path / "subs.json",
            history_path=tmp_path / "history.jsonl",
        )
        bot.handle_message("u1", "/help")
        assert self._events(tmp_path) == []

    def test_default_path_is_home(self) -> None:
        """默认历史文件位于 ~/.knowledge_bot_history.jsonl。"""
        assert SearchHistory().path == Path.home() / ".knowledge_bot_history.jsonl"

    def test_write_failure_does_not_raise(
        self, articles_dir: Path, tmp_path: Path
    ) -> None:
        """历史文件不可写时只记日志，不影响消息处理。"""
        blocked = tmp_path / "history.jsonl"
        blocked.mkdir()
        bot = KnowledgeBot(
            articles_dir=articles_dir,
            subscriptions_path=tmp_path / "subs.json",
            history_path=blocked,
        )
        reply = bot.handle_message("u1", "/search Agent")
        assert "【搜索结果" in reply


class TestPagination:
    """/next 翻页与用户级查询状态测试。"""

    @pytest.fixture()
    def paged_bot(self, articles_dir: Path, tmp_path: Path) -> KnowledgeBot:
        """构造每页 2 条的机器人（共 3 条测试条目）。

        Args:
            articles_dir: 知识条目目录。
            tmp_path: pytest 临时目录。

        Returns:
            KnowledgeBot 实例。
        """
        return KnowledgeBot(
            articles_dir=articles_dir,
            subscriptions_path=tmp_path / "subs.json",
            history_path=tmp_path / "history.jsonl",
            page_size=2,
        )

    def test_next_pages_through_results(self, paged_bot: KnowledgeBot) -> None:
        """搜索两页翻完，第三页提示没有更多。"""
        first = paged_bot.handle_message("u1", "/search")
        assert "（共 2 条）" in first
        assert "/next" in first
        second = paged_bot.handle_message("u1", "/next")
        assert "（共 1 条）" in second
        third = paged_bot.handle_message("u1", "/next")
        assert "没有更多" in third

    def test_next_without_search_hints(self, paged_bot: KnowledgeBot) -> None:
        """没有搜索记录时 /next 提示先搜索。"""
        assert "请先搜索" in paged_bot.handle_message("u1", "/next")

    def test_new_search_resets_offset(self, paged_bot: KnowledgeBot) -> None:
        """重新搜索回到第一页。"""
        paged_bot.handle_message("u1", "/search")
        paged_bot.handle_message("u1", "/next")
        first = paged_bot.handle_message("u1", "/search")
        assert "（共 2 条）" in first

    def test_state_is_per_user(self, paged_bot: KnowledgeBot) -> None:
        """查询状态按用户隔离。"""
        paged_bot.handle_message("u1", "/search")
        assert "请先搜索" in paged_bot.handle_message("u2", "/next")

    def test_next_intent_recognized(self) -> None:
        """命令与自然语言都识别为 NEXT。"""
        assert recognize_intent("/next") == (Intent.NEXT, "")
        assert recognize_intent("下一页")[0] is Intent.NEXT


class TestDiscardedExcluded:
    """已丢弃（discarded）条目不参与任何检索。"""

    @pytest.fixture()
    def mixed_articles(self, tmp_path: Path) -> Path:
        """构造正常条目与垃圾条目各一。

        Args:
            tmp_path: pytest 临时目录。

        Returns:
            知识条目目录路径。
        """
        directory = tmp_path / "articles"
        directory.mkdir()
        _write_article(directory, "ok.json", id="gh-1", title="Agent 正常条目")
        _write_article(
            directory,
            "spam.json",
            id="gh-2",
            title="Agent 垃圾条目",
            status="discarded",
            discard_reason="spam: 测试用垃圾条目",
        )
        return directory

    def test_search_excludes_discarded(self, mixed_articles: Path) -> None:
        """搜索不返回 discarded 条目。"""
        engine = KnowledgeSearchEngine(mixed_articles)
        assert [item["id"] for item in engine.search(keyword="Agent")] == ["gh-1"]

    def test_top_and_today_exclude_discarded(self, mixed_articles: Path) -> None:
        """热榜与今日同样排除 discarded 条目。"""
        engine = KnowledgeSearchEngine(mixed_articles)
        assert [item["id"] for item in engine.top(5)] == ["gh-1"]
        assert [item["id"] for item in engine.today(date(2026, 12, 1))] == ["gh-1"]


class _RecordingReranker:
    """假重排器：记录调用参数，按给定 id 顺序返回候选子集。"""

    def __init__(
        self, order: list[str] | None = None, top_n: int | None = None
    ) -> None:
        """初始化假重排器。

        Args:
            order: 期望返回的条目 id 顺序；为 ``None`` 时保持原顺序。
            top_n: 截取条数；为 ``None`` 时不截取。
        """
        self.calls: list[tuple[str, list[str]]] = []
        self._order = order
        self._top_n = top_n

    def rerank(self, query: str, candidates: list[dict]) -> list[dict]:
        """按预设顺序返回候选子集。

        Args:
            query: 用户查询。
            candidates: 候选条目。

        Returns:
            重排（或挑选）后的条目列表。
        """
        self.calls.append((query, [item["id"] for item in candidates]))
        if self._order is None:
            picked = list(candidates)
        else:
            by_id = {item["id"]: item for item in candidates}
            picked = [by_id[i] for i in self._order if i in by_id]
        if self._top_n is not None:
            picked = picked[: self._top_n]
        return picked


class TestRerank:
    """搜索重排测试：LLM 选条与本地模型排序。"""

    @pytest.fixture()
    def ai_articles(self, tmp_path: Path) -> Path:
        """构造三条都含「ai」的条目，规则排序为 gh-1 > gh-2 > gh-3。

        Args:
            tmp_path: pytest 临时目录。

        Returns:
            知识条目目录路径。
        """
        directory = tmp_path / "articles"
        directory.mkdir()
        rows = [("gh-1", "AI 工具一"), ("gh-2", "AI 工具二"), ("gh-3", "AI 工具三")]
        for index, (pid, title) in enumerate(rows):
            _write_article(
                directory,
                f"{pid}.json",
                id=pid,
                title=title,
                summary="ai 相关",
                content="正文：ai 实践。",
                score=(3 - index) * 100,
                collected_at=f"2026-12-0{index + 1}T10:00:00+08:00",
            )
        return directory

    @staticmethod
    def _bot(articles_dir: Path, tmp_path: Path, reranker: object) -> KnowledgeBot:
        """构造带重排器的机器人。

        Args:
            articles_dir: 知识条目目录。
            tmp_path: pytest 临时目录。
            reranker: 重排器实例。

        Returns:
            KnowledgeBot 实例。
        """
        return KnowledgeBot(
            articles_dir=articles_dir,
            subscriptions_path=tmp_path / "subs.json",
            history_path=tmp_path / "history.jsonl",
            reranker=reranker,
        )

    def test_reranker_reorders_first_page(
        self, ai_articles: Path, tmp_path: Path
    ) -> None:
        """第一页顺序由重排器决定（与规则排序相反）。"""
        reranker = _RecordingReranker(order=["gh-3", "gh-2", "gh-1"])
        bot = self._bot(ai_articles, tmp_path, reranker)
        reply = bot.handle_message("u1", "/search ai")
        assert reply.index("AI 工具三") < reply.index("AI 工具二")
        assert reply.index("AI 工具二") < reply.index("AI 工具一")

    def test_reranker_not_called_without_keyword(
        self, ai_articles: Path, tmp_path: Path
    ) -> None:
        """无关键词（纯浏览）时不调用重排器。"""
        reranker = _RecordingReranker()
        bot = self._bot(ai_articles, tmp_path, reranker)
        bot.handle_message("u1", "/search")
        assert reranker.calls == []

    def test_reranker_subset_replaces_top_block(
        self, ai_articles: Path, tmp_path: Path
    ) -> None:
        """重排器只挑 1 条时，结果就只剩该条（LLM 选条语义）。"""
        reranker = _RecordingReranker(order=["gh-2"], top_n=1)
        bot = self._bot(ai_articles, tmp_path, reranker)
        reply = bot.handle_message("u1", "/search ai")
        assert "（共 1 条）" in reply
        assert "AI 工具二" in reply

    def test_llm_reranker_parses_indices(self) -> None:
        """LLM 输出序号解析为条目子集，提示词含查询与标题。"""
        prompts: list[str] = []

        def complete(prompt: str) -> str:
            prompts.append(prompt)
            return "3 1"

        reranker = LLMReranker(complete)
        candidates = [
            {"id": "a", "title": "甲", "summary": "s1"},
            {"id": "b", "title": "乙", "summary": "s2"},
            {"id": "c", "title": "丙", "summary": "s3"},
        ]
        result = reranker.rerank("查询词", candidates)
        assert [item["id"] for item in result] == ["c", "a"]
        assert "查询词" in prompts[0]
        assert "丙" in prompts[0]

    def test_llm_reranker_picks_top_n(self) -> None:
        """LLM 选条按 top_n 截取。"""
        reranker = LLMReranker(lambda prompt: "1 2 3", top_n=2)
        candidates = [
            {"id": chr(97 + i), "title": "t", "summary": ""} for i in range(3)
        ]
        result = reranker.rerank("q", candidates)
        assert [item["id"] for item in result] == ["a", "b"]

    def test_llm_reranker_bad_output_falls_back(self) -> None:
        """LLM 输出无法解析时回退规则排序。"""
        reranker = LLMReranker(lambda prompt: "抱歉，我无法排序")
        candidates = [
            {"id": "a", "title": "甲", "summary": ""},
            {"id": "b", "title": "乙", "summary": ""},
        ]
        result = reranker.rerank("q", candidates)
        assert [item["id"] for item in result] == ["a", "b"]

    def test_llm_reranker_ignores_invalid_indices(self) -> None:
        """越界或重复序号被忽略。"""
        reranker = LLMReranker(lambda prompt: "9 1 1 0 2")
        candidates = [
            {"id": "a", "title": "甲", "summary": ""},
            {"id": "b", "title": "乙", "summary": ""},
        ]
        result = reranker.rerank("q", candidates)
        assert [item["id"] for item in result] == ["a", "b"]

    def test_local_reranker_sorts_by_score(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """本地重排器按模型得分倒序返回全部候选。"""
        reranker = LocalReranker()

        class _FakeModel:
            """固定得分的假模型。"""

            @staticmethod
            def predict(pairs: list) -> list[float]:
                return [0.1, 0.9, 0.5]

        monkeypatch.setattr(reranker, "_load", lambda: _FakeModel())
        candidates = [
            {"id": "a", "title": "甲", "summary": ""},
            {"id": "b", "title": "乙", "summary": ""},
            {"id": "c", "title": "丙", "summary": ""},
        ]
        result = reranker.rerank("q", candidates)
        assert [item["id"] for item in result] == ["b", "c", "a"]
