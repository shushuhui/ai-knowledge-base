"""知识库交互模块：意图识别、检索、订阅与三级权限控制的聊天入口。

面向单机知识库的轻量交互层，职责是「用户消息 → 知识库查询 / 订阅操作
→ 文本回复」。真实编排由 LangGraph 流水线承担（见 ``pipeline/``），
本模块不采集、不分析、不分发，只读 ``knowledge/articles/`` 真相源。

能力一览：
- ``recognize_intent``：规则式意图识别（命令前缀优先，其次自然语言
  关键词），返回 ``(Intent, 参数字符串)``。
- ``KnowledgeSearchEngine``：关键词 / 标签 / 日期范围过滤的条目检索，
  关键词命中按加权相关度排序（标题 > 摘要 / 标签 > 正文）。
- ``format_search_results``：把搜索结果渲染为纯文本。
- 同义词扩展：``synonyms.json`` 自动扩展查询词（「智能体」↔「agent」）。
- ``SearchHistory``：查询 / 点击历史，JSONL 追加到
  ``~/.knowledge_bot_history.jsonl``。
- 重排（可选）：``LLMReranker`` 让 LLM 从规则 top 10 挑选 top 5；
  ``LocalReranker`` 用 bge-reranker-base 本地打分排序。
- ``SubscriptionManager``：用户订阅增删查，可选 JSON 文件持久化。
- ``PermissionManager``：READ / WRITE / DELETE 三级权限控制。
- ``KnowledgeBot``：整合以上组件的统一入口 ``handle_message``，
  搜索结果默认每页 5 条，``/next`` 按用户级查询状态翻页。

权限约定：搜索 / 今日 / 热榜 / 翻页 / 帮助只需 READ；订阅与退订需要
WRITE；DELETE 保留给未来的内容删除类操作。

用法示例::

    bot = KnowledgeBot()
    reply = bot.handle_message("u-42", "/search agent")
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any, ClassVar, Protocol

logger = logging.getLogger(__name__)

#: 项目统一时区：Asia/Shanghai (+08:00)，与知识条目时间戳一致。
PROJECT_TZ = timezone(timedelta(hours=8), name="+08:00")

#: 默认知识条目目录：本模块所在项目根（v4-production）下的 knowledge/articles。
DEFAULT_ARTICLES_DIR = Path(__file__).resolve().parents[1] / "knowledge" / "articles"

#: 搜索参数中的过滤键：``tag:xxx``、``after:YYYY-MM-DD``、``before:YYYY-MM-DD``。
_FILTER_TOKEN_RE = re.compile(r"(tag|after|before):(\S+)", re.IGNORECASE)


class Permission(IntEnum):
    """三级权限，数值越大权限越高，可直接比较。"""

    READ = 1
    WRITE = 2
    DELETE = 3


class Intent(Enum):
    """用户消息意图类型。"""

    SEARCH = "search"
    BROWSE_TODAY = "today"
    BROWSE_TOP = "top"
    SUBSCRIBE = "subscribe"
    UNSUBSCRIBE = "unsubscribe"
    NEXT = "next"
    HELP = "help"
    UNKNOWN = "unknown"


#: 命令前缀 → 意图映射（不含斜杠，小写）。
_COMMAND_INTENTS: dict[str, Intent] = {
    "search": Intent.SEARCH,
    "find": Intent.SEARCH,
    "today": Intent.BROWSE_TODAY,
    "top": Intent.BROWSE_TOP,
    "subscribe": Intent.SUBSCRIBE,
    "unsubscribe": Intent.UNSUBSCRIBE,
    "next": Intent.NEXT,
    "more": Intent.NEXT,
    "help": Intent.HELP,
    "start": Intent.HELP,
}

#: 命令消息解析：``/cmd[@botname] 参数...``。
_COMMAND_RE = re.compile(r"^/([a-zA-Z]+)(?:@\w+)?\s*(.*)$", re.DOTALL)

#: 自然语言关键词规则，按特异性从高到低排列，先命中先生效。
_KEYWORD_RULES: tuple[tuple[re.Pattern[str], Intent], ...] = (
    (re.compile(r"退订|取消订阅"), Intent.UNSUBSCRIBE),
    (re.compile(r"订阅"), Intent.SUBSCRIBE),
    (re.compile(r"今天|今日|简报|日报"), Intent.BROWSE_TODAY),
    (re.compile(r"热门|热搜|排行|榜单|\btop\b", re.IGNORECASE), Intent.BROWSE_TOP),
    (re.compile(r"下一页|翻页|看更多|\bmore\b", re.IGNORECASE), Intent.NEXT),
    (re.compile(r"帮助|怎么用|怎么操作"), Intent.HELP),
    (
        re.compile(r"搜索|查询|查找|查一下|找一下|搜一下|搜搜|找找|查查|搜|找"),
        Intent.SEARCH,
    ),
)


def recognize_intent(text: str) -> tuple[Intent, str]:
    """识别用户消息意图（纯规则匹配，不调用 LLM）。

    匹配优先级：

    1. 命令前缀（``/search``、``/today``、``/top``、``/subscribe``、
       ``/unsubscribe``、``/help``），支持 Telegram 风格的 ``/cmd@bot``；
    2. 自然语言关键词，按特异性排序（退订 > 订阅 > 今天/简报 > 热门 >
       帮助 > 搜索/查询），命中后把匹配词从原文剔除，其余作为参数。

    Args:
        text: 用户原始消息文本。

    Returns:
        ``(intent, params)`` 二元组；``params`` 为去除命令 / 关键词后的
        参数字符串。无法识别时返回 ``(Intent.UNKNOWN, 原文)``。
    """
    stripped = text.strip()
    if not stripped:
        return Intent.UNKNOWN, ""

    command = _COMMAND_RE.match(stripped)
    if command:
        intent = _COMMAND_INTENTS.get(command.group(1).lower())
        if intent is not None:
            return intent, command.group(2).strip()
        return Intent.UNKNOWN, stripped

    for pattern, intent in _KEYWORD_RULES:
        hit = pattern.search(stripped)
        if hit:
            params = (stripped[: hit.start()] + stripped[hit.end() :]).strip()
            params = re.sub(r"^[关于一下的\s，,、:：]+|[\s，,、的]+$", "", params)
            return intent, params
    return Intent.UNKNOWN, stripped


def _parse_timestamp(value: object) -> datetime | None:
    """把 ISO 8601 时间戳解析为带时区的 ``datetime``。

    Args:
        value: 待解析的时间戳字段（通常来自 ``collected_at``）。

    Returns:
        解析成功返回 ``datetime``（无时区信息时按 +08:00 补齐）；
        字段缺失或格式非法返回 ``None``。
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=PROJECT_TZ)
    return parsed


def _relevance(article: dict, words: list[str]) -> float:
    """计算关键词对知识条目的加权相关度。

    权重：标题命中 3 分、摘要或标签命中 2 分、正文命中 1 分，
    每个命中词累加。

    Args:
        article: 知识条目字典。
        words: 小写关键词列表。

    Returns:
        加权相关度得分。
    """
    title = str(article.get("title", "")).lower()
    summary = str(article.get("summary", "")).lower()
    tags = " ".join(article.get("tags", [])).lower()
    content = str(article.get("content", "")).lower()
    score = 0.0
    for word in words:
        if word in title:
            score += 3.0
        if word in summary or word in tags:
            score += 2.0
        if word in content:
            score += 1.0
    return score


def _load_synonym_groups(path: Path) -> dict[str, set[str]]:
    """加载同义词表并计算对称扩展组。

    ``synonyms.json`` 格式为 ``{"词": ["同义词", ...]}``；同组词条互相
    扩展（对称闭包），只需维护单向条目。文件缺失或损坏时记警告并按
    无同义词运行。

    Args:
        path: 同义词文件路径。

    Returns:
        词条 → 同组全部词条（含自身）的映射；无同义词时为空映射。
    """
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("无法读取同义词表 %s: %s，按无同义词运行", path, exc)
        return {}
    if not isinstance(raw, dict):
        logger.warning("同义词表 %s 应为 JSON 对象，按无同义词运行", path)
        return {}
    adjacency: dict[str, set[str]] = {}
    for key, values in raw.items():
        if not isinstance(values, list):
            continue
        term = str(key).lower()
        neighbors = {str(value).lower() for value in values}
        adjacency.setdefault(term, set()).update(neighbors)
        for neighbor in neighbors:
            adjacency.setdefault(neighbor, set()).add(term)
    groups: dict[str, set[str]] = {}
    for term in adjacency:
        component: set[str] = set()
        stack = [term]
        while stack:
            current = stack.pop()
            if current in component:
                continue
            component.add(current)
            stack.extend(adjacency[current] - component)
        groups[term] = component
    return groups


def _parse_search_params(
    params: str,
) -> tuple[str, list[str], date | None, date | None]:
    """解析搜索参数中的过滤键与关键词。

    支持 ``tag:标签``、``after:YYYY-MM-DD``、``before:YYYY-MM-DD``，
    其余文本作为关键词。

    Args:
        params: 意图识别产出的参数字符串。

    Returns:
        ``(keyword, tags, date_from, date_to)``。

    Raises:
        ValueError: 日期格式非法（应为 YYYY-MM-DD）。
    """
    tags: list[str] = []
    date_from: date | None = None
    date_to: date | None = None
    for match in _FILTER_TOKEN_RE.finditer(params):
        key, value = match.group(1).lower(), match.group(2)
        if key == "tag":
            tags.append(value)
        else:
            try:
                parsed = date.fromisoformat(value)
            except ValueError:
                raise ValueError(
                    f"日期「{value}」格式不对，应为 YYYY-MM-DD。"
                ) from None
            if key == "after":
                date_from = parsed
            else:
                date_to = parsed
    keyword = _FILTER_TOKEN_RE.sub(" ", params).strip()
    return keyword, tags, date_from, date_to


class KnowledgeSearchEngine:
    """基于 ``knowledge/articles/*.json`` 的知识条目搜索引擎。

    每个条目是一个 JSON 文件，字段契约见 ``schema/article.schema.json``。
    检索在内存中完成，适合单机知识库规模；不写入、不修改任何数据。
    """

    def __init__(
        self,
        articles_dir: str | Path,
        synonyms_path: str | Path | None = None,
    ) -> None:
        """初始化搜索引擎并加载条目与同义词表。

        Args:
            articles_dir: 知识条目目录，如 ``knowledge/articles``。
            synonyms_path: 同义词文件 ``synonyms.json`` 路径；缺省自动在
                条目目录的上级查找 ``synonyms.json``，不存在则不扩展。

        Raises:
            FileNotFoundError: 目录不存在。
        """
        self._articles_dir = Path(articles_dir)
        self._articles: list[dict] = []
        self.reload()
        if synonyms_path is None:
            synonyms_path = self._articles_dir.parent / "synonyms.json"
        self._synonyms = _load_synonym_groups(Path(synonyms_path))

    @property
    def articles_dir(self) -> Path:
        """知识条目目录路径。"""
        return self._articles_dir

    def reload(self) -> int:
        """重新加载全部知识条目。

        解析失败的文件记录警告并跳过，不中断整体加载；``status``
        为 ``discarded`` 的条目视为已清理，不参与任何检索。

        Returns:
            成功加载的条目数量。

        Raises:
            FileNotFoundError: 知识条目目录不存在。
        """
        if not self._articles_dir.is_dir():
            raise FileNotFoundError(f"知识条目目录不存在: {self._articles_dir}")
        articles: list[dict] = []
        for path in sorted(self._articles_dir.glob("*.json")):
            try:
                with path.open(encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("跳过无法解析的条目文件 %s: %s", path, exc)
                continue
            if isinstance(data, dict) and data.get("status") != "discarded":
                articles.append(data)
        self._articles = articles
        logger.info("已加载 %d 条知识条目", len(articles))
        return len(articles)

    def expand_query(self, query: str) -> list[str]:
        """把查询串扩展为含同义词的词条列表。

        同义词按 ``synonyms.json`` 的对称扩展组计算：同组词条互相扩展。

        Args:
            query: 原始查询串，空格分隔。

        Returns:
            原词在前、同义词在后的去重词条列表；无同义词时等于原词列表。
        """
        words = [word.lower() for word in query.split() if word.strip()]
        expanded: list[str] = []
        seen: set[str] = set()
        for word in words:
            for term in [word, *sorted(self._synonyms.get(word, set()))]:
                if term not in seen:
                    seen.add(term)
                    expanded.append(term)
        return expanded

    def search(
        self,
        keyword: str = "",
        tags: list[str] | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int | None = 20,
    ) -> list[dict]:
        """按关键词、标签与日期范围检索知识条目（加权排序）。

        关键词自动做同义词扩展（见 ``expand_query``），扩展词与原词同等
        参与匹配与加权。

        Args:
            keyword: 空格分隔的关键词，大小写不敏感，匹配标题 / 摘要 /
                正文 / 标签，命中任意关键词即入选（OR 语义）。
            tags: 标签列表，需全部命中（AND 语义）。
            date_from: ``collected_at`` 起始日期（含当天）。
            date_to: ``collected_at`` 结束日期（含当天）。
            limit: 返回条数上限；``None`` 表示不限条数。

        Returns:
            知识条目字典列表。带关键词时按加权相关度倒序（标题 3 分、
            摘要 / 标签 2 分、正文 1 分，逐词累加），同分依次按 ``score``、
            ``collected_at`` 倒序；无关键词时按 ``collected_at`` 倒序。
        """
        wanted_tags = {tag.strip().lower() for tag in (tags or []) if tag.strip()}
        words = self.expand_query(keyword)
        results = [
            article
            for article in self._articles
            if self._matches(article, words, wanted_tags, date_from, date_to)
        ]
        if words:
            results.sort(
                key=lambda item: (
                    _relevance(item, words),
                    item.get("score") or 0,
                    item.get("collected_at") or "",
                ),
                reverse=True,
            )
        else:
            results.sort(key=lambda item: item.get("collected_at") or "", reverse=True)
        if limit is None:
            return results
        return results[: max(limit, 0)]

    def today(self, ref: date | None = None) -> list[dict]:
        """返回指定日期采集的知识条目（今日简报数据源）。

        Args:
            ref: 参考日期，按 +08:00 时区取 ``collected_at`` 的日期部分；
                缺省为 +08:00 时区的当天。

        Returns:
            当天采集的条目，按 ``score`` 倒序排列。
        """
        target = ref or datetime.now(PROJECT_TZ).date()
        results = []
        for article in self._articles:
            timestamp = _parse_timestamp(article.get("collected_at"))
            if timestamp is not None and timestamp.date() == target:
                results.append(article)
        results.sort(key=lambda item: item.get("score") or 0, reverse=True)
        return results

    def top(self, n: int = 5) -> list[dict]:
        """返回按热度（``score``）排序的前 N 条知识条目。

        Args:
            n: 返回条数上限。

        Returns:
            按 ``score`` 倒序排列的知识条目字典列表。
        """
        ranked = sorted(
            self._articles,
            key=lambda item: item.get("score") or 0,
            reverse=True,
        )
        return ranked[: max(n, 0)]

    @staticmethod
    def _matches(
        article: dict,
        words: list[str],
        tags: set[str],
        date_from: date | None,
        date_to: date | None,
    ) -> bool:
        """判断单条知识条目是否满足全部过滤条件。

        Args:
            article: 知识条目字典。
            words: 小写关键词列表（OR 语义，空列表表示不过滤）。
            tags: 小写标签集合（AND 语义）。
            date_from: ``collected_at`` 起始日期（含当天）。
            date_to: ``collected_at`` 结束日期（含当天）。

        Returns:
            满足全部条件返回 ``True``。
        """
        haystack = " ".join(
            str(article.get(field, "")) for field in ("title", "summary", "content")
        ).lower()
        haystack = f"{haystack} {' '.join(article.get('tags', []))}".lower()
        if words and not any(word in haystack for word in words):
            return False
        article_tags = {str(tag).lower() for tag in article.get("tags", [])}
        if not tags.issubset(article_tags):
            return False
        if date_from is not None or date_to is not None:
            timestamp = _parse_timestamp(article.get("collected_at"))
            if timestamp is None:
                return False
            if date_from is not None and timestamp.date() < date_from:
                return False
            if date_to is not None and timestamp.date() > date_to:
                return False
        return True


class SubscriptionManager:
    """用户订阅管理（增 / 删 / 查），可选 JSON 文件持久化。

    订阅按「用户 → 主题集合」建模；主题可以是标签或任意关键词。
    提供 ``storage_path`` 时每次变更后写入 JSON，重启不丢订阅。
    """

    def __init__(self, storage_path: str | Path | None = None) -> None:
        """初始化订阅管理器。

        Args:
            storage_path: 订阅持久化文件路径；为 ``None`` 时仅保存在内存。
        """
        self._storage_path = Path(storage_path) if storage_path else None
        self._subscriptions: dict[str, set[str]] = {}
        self._load()

    def subscribe(self, user_id: str, topic: str) -> bool:
        """为用户新增一个订阅主题。

        Args:
            user_id: 用户标识。
            topic: 订阅主题（标签或关键词）。

        Returns:
            新增成功返回 ``True``；主题已存在返回 ``False``。

        Raises:
            ValueError: ``user_id`` 或 ``topic`` 为空。
        """
        self._validate(user_id, topic)
        topics = self._subscriptions.setdefault(user_id, set())
        if topic in topics:
            return False
        topics.add(topic)
        self._save()
        return True

    def unsubscribe(self, user_id: str, topic: str) -> bool:
        """移除用户的一个订阅主题。

        Args:
            user_id: 用户标识。
            topic: 要退订的主题。

        Returns:
            移除成功返回 ``True``；原订阅不存在返回 ``False``。

        Raises:
            ValueError: ``user_id`` 或 ``topic`` 为空。
        """
        self._validate(user_id, topic)
        topics = self._subscriptions.get(user_id)
        if not topics or topic not in topics:
            return False
        topics.discard(topic)
        if not topics:
            self._subscriptions.pop(user_id, None)
        self._save()
        return True

    def list_subscriptions(self, user_id: str) -> list[str]:
        """查询用户的全部订阅主题。

        Args:
            user_id: 用户标识。

        Returns:
            按字典序排列的主题列表；用户无订阅时返回空列表。
        """
        return sorted(self._subscriptions.get(user_id, set()))

    @staticmethod
    def _validate(user_id: str, topic: str) -> None:
        """校验用户标识与主题非空。

        Args:
            user_id: 用户标识。
            topic: 订阅主题。

        Raises:
            ValueError: ``user_id`` 或 ``topic`` 为空字符串。
        """
        if not user_id or not user_id.strip():
            raise ValueError("user_id 不能为空")
        if not topic or not topic.strip():
            raise ValueError("topic 不能为空")

    def _load(self) -> None:
        """从持久化文件恢复订阅；文件缺失或损坏时按空订阅启动。"""
        if self._storage_path is None or not self._storage_path.is_file():
            return
        try:
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "无法读取订阅存储 %s: %s，按空订阅启动", self._storage_path, exc
            )
            return
        if isinstance(raw, dict):
            self._subscriptions = {
                str(user_id): {str(topic) for topic in topics}
                for user_id, topics in raw.items()
                if isinstance(topics, list)
            }

    def _save(self) -> None:
        """把订阅写入持久化文件；失败仅记录错误，不影响内存状态。"""
        if self._storage_path is None:
            return
        payload = {
            user_id: sorted(topics) for user_id, topics in self._subscriptions.items()
        }
        try:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            self._storage_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.error("订阅持久化失败 %s: %s", self._storage_path, exc)


class PermissionManager:
    """三级权限（READ / WRITE / DELETE）管理。

    未显式授权的用户获得默认权限（默认 READ）；授权可随时撤销，
    撤销后回落到默认权限。
    """

    def __init__(self, default: Permission = Permission.READ) -> None:
        """初始化权限管理器。

        Args:
            default: 未显式授权用户的默认权限级别。
        """
        self._default = Permission(default)
        self._grants: dict[str, Permission] = {}

    @property
    def default(self) -> Permission:
        """默认权限级别。"""
        return self._default

    def grant(self, user_id: str, permission: Permission) -> None:
        """为用户显式授予权限。

        Args:
            user_id: 用户标识。
            permission: 要授予的权限级别。
        """
        self._grants[user_id] = Permission(permission)

    def revoke(self, user_id: str) -> bool:
        """撤销用户的显式授权，回落到默认权限。

        Args:
            user_id: 用户标识。

        Returns:
            撤销成功返回 ``True``；用户本无显式授权返回 ``False``。
        """
        return self._grants.pop(user_id, None) is not None

    def get(self, user_id: str) -> Permission:
        """查询用户的当前权限级别。

        Args:
            user_id: 用户标识。

        Returns:
            显式授权优先，否则返回默认权限。
        """
        return self._grants.get(user_id, self._default)

    def has_permission(self, user_id: str, required: Permission) -> bool:
        """判断用户是否拥有不低于 ``required`` 的权限。

        Args:
            user_id: 用户标识。
            required: 操作所需的最低权限级别。

        Returns:
            满足要求返回 ``True``。
        """
        return self.get(user_id) >= Permission(required)

    def require(self, user_id: str, required: Permission) -> None:
        """校验用户权限，不满足时抛出异常。

        Args:
            user_id: 用户标识。
            required: 操作所需的最低权限级别。

        Raises:
            PermissionError: 用户权限不足。
        """
        if not self.has_permission(user_id, required):
            raise PermissionError(
                f"用户 {user_id} 缺少 {Permission(required).name} 权限"
            )


#: 重排器参与的候选条数（规则匹配 top N）。
RERANK_CANDIDATES = 10

_RERANK_PROMPT = (
    "你是搜索结果重排器。请根据与用户查询的相关性，从下列候选条目中"
    "挑选最相关的 {top_n} 条，并按相关性从高到低排序。\n"
    "只输出被选中条目的序号（从 1 开始），用空格分隔，例如：3 1 2。\n\n"
    "用户查询：{query}\n\n候选条目：\n{items}"
)


class Reranker(Protocol):
    """重排器接口：查询 + 候选列表 → 重排（或挑选）后的子集。"""

    def rerank(self, query: str, candidates: list[dict]) -> list[dict]:
        """按查询相关性重排候选条目。

        Args:
            query: 用户查询。
            candidates: 候选知识条目列表。

        Returns:
            重排后的条目列表（可以是候选的子集）。
        """
        ...


class LLMReranker:
    """LLM 二次重排：规则 top N → 模型挑选 top_n 条。

    注入 ``complete``（提示词进、模型文本出）即可工作，不绑定具体 SDK。
    接项目自带客户端::

        from pipeline.model_client import quick_chat
        reranker = LLMReranker(lambda p: quick_chat(p, max_tokens=256).content)
    """

    def __init__(self, complete: Callable[[str], str], top_n: int = 5) -> None:
        """初始化 LLM 重排器。

        Args:
            complete: 提示词进、模型文本出的调用函数。
            top_n: 让模型挑选的条目条数。
        """
        self._complete = complete
        self._top_n = top_n

    def rerank(self, query: str, candidates: list[dict]) -> list[dict]:
        """让 LLM 从候选中挑选最相关的 top_n 条。

        Args:
            query: 用户查询。
            candidates: 候选知识条目列表。

        Returns:
            LLM 挑选并排序后的子集；输出无法解析时记警告并回退原顺序。
        """
        items = "\n".join(
            f"{index}. {item.get('title') or item.get('id') or ''}"
            f" — {str(item.get('summary', ''))[:80]}"
            for index, item in enumerate(candidates, start=1)
        )
        prompt = _RERANK_PROMPT.format(top_n=self._top_n, query=query, items=items)
        text = self._complete(prompt)
        picked: list[dict] = []
        seen: set[int] = set()
        for token in re.findall(r"\d+", text):
            index = int(token)
            if index in seen or not 1 <= index <= len(candidates):
                continue
            seen.add(index)
            picked.append(candidates[index - 1])
            if len(picked) >= self._top_n:
                break
        if not picked:
            logger.warning("LLM 重排输出无法解析，回退规则排序: %r", text[:100])
            return list(candidates)
        return picked


class LocalReranker:
    """本地轻量重排：bge-reranker-base 交叉编码器打分排序。

    首次调用时加载模型（需 ``sentence-transformers``，CPU 即可运行），
    之后驻留内存复用。全部候选按得分倒序返回。
    """

    def __init__(self, model_name: str = "BAAI/bge-reranker-base") -> None:
        """初始化本地重排器。

        Args:
            model_name: Hugging Face 模型名或本地模型路径。
        """
        self._model_name = model_name
        self._model: Any = None

    def _load(self) -> Any:
        """懒加载交叉编码器模型。

        Returns:
            已加载的 CrossEncoder 实例。

        Raises:
            RuntimeError: 未安装 ``sentence-transformers``。
        """
        if self._model is None:
            try:
                from sentence_transformers import CrossEncoder
            except ImportError as exc:
                raise RuntimeError(
                    "LocalReranker 需要 sentence-transformers，"
                    "请先安装：uv pip install sentence-transformers"
                ) from exc
            logger.info("加载本地重排模型 %s", self._model_name)
            self._model = CrossEncoder(self._model_name)
        return self._model

    def rerank(self, query: str, candidates: list[dict]) -> list[dict]:
        """按交叉编码器相关性得分重排候选条目。

        Args:
            query: 用户查询。
            candidates: 候选知识条目列表。

        Returns:
            全部候选按得分倒序的新列表。
        """
        model = self._load()
        pairs = [
            (query, f"{item.get('title', '')} {item.get('summary', '')}")
            for item in candidates
        ]
        scores = model.predict(pairs)
        ranked = sorted(zip(candidates, scores), key=lambda pair: pair[1], reverse=True)
        return [item for item, _score in ranked]


class SearchHistory:
    """查询 / 点击历史，JSONL 追加记录。

    每行一个事件：``{"ts", "event", "user_id", ...}``。查询事件带
    ``query`` 与 ``results``（命中数，用于找低命中率查询）；点击事件带
    ``article_id``。写入失败仅记日志，不影响主流程。
    """

    def __init__(self, path: str | Path | None = None) -> None:
        """初始化历史记录。

        Args:
            path: JSONL 文件路径；缺省为 ``~/.knowledge_bot_history.jsonl``。
        """
        self._path = (
            Path(path) if path else Path.home() / ".knowledge_bot_history.jsonl"
        )

    @property
    def path(self) -> Path:
        """历史文件路径。"""
        return self._path

    def record_query(self, user_id: str, query: str, results: int) -> None:
        """记录一次搜索查询。

        Args:
            user_id: 用户标识。
            query: 查询串。
            results: 命中条数。
        """
        self._append(
            {
                "event": "query",
                "user_id": user_id,
                "query": query,
                "results": results,
            }
        )

    def record_click(self, user_id: str, article_id: str, query: str = "") -> None:
        """记录一次结果点击。

        Args:
            user_id: 用户标识。
            article_id: 被点击的知识条目 id。
            query: 来源查询串（可选）。
        """
        self._append(
            {
                "event": "click",
                "user_id": user_id,
                "article_id": article_id,
                "query": query,
            }
        )

    def _append(self, payload: dict) -> None:
        """追加一行事件；失败仅记录错误。

        Args:
            payload: 事件字段，写入时自动补 ``ts`` 时间戳。
        """
        event = {"ts": datetime.now(PROJECT_TZ).isoformat(), **payload}
        try:
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.error("搜索历史写入失败 %s: %s", self._path, exc)


class KnowledgeBot:
    """整合搜索、订阅与权限控制的知识库交互入口。

    典型用法::

        bot = KnowledgeBot()
        reply = bot.handle_message("u-42", "搜索 agent")
    """

    #: 各意图所需的最低权限。
    INTENT_PERMISSIONS: ClassVar[dict[Intent, Permission]] = {
        Intent.SEARCH: Permission.READ,
        Intent.BROWSE_TODAY: Permission.READ,
        Intent.BROWSE_TOP: Permission.READ,
        Intent.NEXT: Permission.READ,
        Intent.HELP: Permission.READ,
        Intent.SUBSCRIBE: Permission.WRITE,
        Intent.UNSUBSCRIBE: Permission.WRITE,
        Intent.UNKNOWN: Permission.READ,
    }

    def __init__(
        self,
        articles_dir: str | Path = DEFAULT_ARTICLES_DIR,
        subscriptions_path: str | Path | None = None,
        permission_manager: PermissionManager | None = None,
        history_path: str | Path | None = None,
        synonyms_path: str | Path | None = None,
        page_size: int = 5,
        reranker: Reranker | None = None,
    ) -> None:
        """初始化知识库机器人。

        Args:
            articles_dir: 知识条目目录；缺省为项目根下 ``knowledge/articles``。
            subscriptions_path: 订阅持久化文件路径；为 ``None`` 时仅存内存。
            permission_manager: 自定义权限管理器；缺省新建
                ``PermissionManager()``（默认 READ）。
            history_path: 搜索历史文件路径；缺省为
                ``~/.knowledge_bot_history.jsonl``。
            synonyms_path: 同义词文件路径；缺省自动在条目目录上级查找
                ``synonyms.json``。
            page_size: 搜索结果每页条数，``/next`` 翻页用。
            reranker: 搜索重排器（如 ``LLMReranker`` / ``LocalReranker``）；
                缺省不重排，按规则加权序返回。

        Raises:
            ValueError: ``page_size`` 小于 1。
        """
        if page_size < 1:
            raise ValueError("page_size 必须为正整数")
        self.search_engine = KnowledgeSearchEngine(
            articles_dir, synonyms_path=synonyms_path
        )
        self.subscription_manager = SubscriptionManager(subscriptions_path)
        self.permission_manager = permission_manager or PermissionManager()
        self.history = SearchHistory(history_path)
        self._page_size = page_size
        self._reranker = reranker
        self._search_state: dict[str, dict] = {}

    def record_click(self, user_id: str, article_id: str, query: str = "") -> None:
        """记录用户对搜索结果的点击（供平台回调调用）。

        Args:
            user_id: 用户标识。
            article_id: 被点击的知识条目 id。
            query: 来源查询串（可选）。
        """
        self.history.record_click(user_id, article_id, query=query)

    def handle_message(self, user_id: str, text: str) -> str:
        """处理一条用户消息并返回回复文本（统一入口）。

        流程：``recognize_intent`` 识别意图 → 按 ``INTENT_PERMISSIONS``
        校验权限 → 分发到对应处理器。权限不足时返回提示而非抛出异常。

        Args:
            user_id: 用户标识。
            text: 用户消息原文。

        Returns:
            面向用户的回复文本。
        """
        intent, params = recognize_intent(text)
        required = self.INTENT_PERMISSIONS[intent]
        if not self.permission_manager.has_permission(user_id, required):
            logger.info(
                "用户 %s 执行 %s 被拒绝，缺少 %s 权限",
                user_id,
                intent.value,
                required.name,
            )
            return (
                f"抱歉，执行「{intent.value}」需要 {required.name} 权限，"
                "请联系管理员开通。"
            )

        if intent is Intent.SEARCH:
            return self._handle_search(user_id, params)
        if intent is Intent.BROWSE_TODAY:
            return self._handle_today(user_id, params)
        if intent is Intent.BROWSE_TOP:
            return self._handle_top(user_id, params)
        if intent is Intent.NEXT:
            return self._handle_next(user_id, params)
        if intent is Intent.SUBSCRIBE:
            return self._handle_subscribe(user_id, params)
        if intent is Intent.UNSUBSCRIBE:
            return self._handle_subscribe(user_id, params, removing=True)
        if intent is Intent.HELP:
            return self._handle_help(user_id, params)
        return (
            "没有识别出你的意图。输入 /help 查看可用指令，或直接说「搜索 <关键词>」。"
        )

    def _handle_search(self, user_id: str, params: str) -> str:
        """处理搜索请求（第一页），并记录查询历史。

        支持过滤键：``tag:标签``、``after:YYYY-MM-DD``、``before:YYYY-MM-DD``，
        其余文本作为关键词。搜索条件按用户记录，供 ``/next`` 翻页。

        Args:
            user_id: 用户标识。
            params: 意图识别产出的参数字符串。

        Returns:
            第一页结果文本；无结果或参数非法时返回对应提示。
        """
        logger.debug("用户 %s 搜索: %r", user_id, params)
        try:
            keyword, tags, date_from, date_to = _parse_search_params(params)
        except ValueError as exc:
            return str(exc)
        page, has_more, total = self._search_page(
            keyword, tags, date_from, date_to, offset=0
        )
        self._search_state[user_id] = {
            "keyword": keyword,
            "tags": tags,
            "date_from": date_from,
            "date_to": date_to,
            "offset": 0,
        }
        self.history.record_query(user_id, query=params, results=total)
        return self._render_page(page, keyword, has_more)

    def _handle_next(self, user_id: str, params: str) -> str:
        """处理翻页请求，沿用用户上次的搜索条件。

        Args:
            user_id: 用户标识。
            params: 意图识别产出的参数字符串（当前未使用）。

        Returns:
            下一页结果文本；无搜索记录或已翻完时返回对应提示。
        """
        logger.debug("用户 %s 翻页: %r", user_id, params)
        state = self._search_state.get(user_id)
        if state is None:
            return "还没有搜索记录，请先搜索：/search <关键词>。"
        offset = state["offset"] + self._page_size
        page, has_more, _total = self._search_page(
            state["keyword"],
            state["tags"],
            state["date_from"],
            state["date_to"],
            offset=offset,
        )
        if not page:
            return "没有更多结果了。"
        state["offset"] = offset
        return self._render_page(page, state["keyword"], has_more)

    def _search_page(
        self,
        keyword: str,
        tags: list[str],
        date_from: date | None,
        date_to: date | None,
        offset: int,
    ) -> tuple[list[dict], bool, int]:
        """按过滤条件取一页搜索结果。

        Args:
            keyword: 关键词（已含同义词扩展前的原文）。
            tags: 标签列表。
            date_from: 起始日期。
            date_to: 结束日期。
            offset: 页起始偏移（条数）。

        Returns:
            ``(page, has_more, total)``：本页条目、是否还有下一页、命中总数。
        """
        results = self.search_engine.search(
            keyword=keyword,
            tags=tags,
            date_from=date_from,
            date_to=date_to,
            limit=None,
        )
        if self._reranker is not None and keyword and results:
            candidates = results[:RERANK_CANDIDATES]
            try:
                reranked = self._reranker.rerank(keyword, candidates)
            except (RuntimeError, ValueError, OSError) as exc:
                # 重排是增强能力，失败（LLM 报错 / 模型缺失 / 输出异常）
                # 回退规则排序，不阻断搜索。LLMError 继承自 RuntimeError。
                logger.warning("重排失败，回退规则排序: %s", exc)
            else:
                results = reranked + results[RERANK_CANDIDATES:]
        page = results[offset : offset + self._page_size]
        return page, len(results) > offset + self._page_size, len(results)

    @staticmethod
    def _render_page(page: list[dict], keyword: str, has_more: bool) -> str:
        """渲染一页结果并附带翻页提示。

        Args:
            page: 本页知识条目。
            keyword: 回显用查询词。
            has_more: 是否还有下一页。

        Returns:
            渲染后的多行文本。
        """
        text = format_search_results(page, query=keyword)
        if has_more:
            text += "\n发送 /next 查看更多。"
        return text

    def _handle_today(self, user_id: str, params: str) -> str:
        """处理今日简报请求，返回当天采集的知识条目。

        Args:
            user_id: 用户标识（用于日志追踪）。
            params: 意图识别产出的参数字符串（当前未使用）。

        Returns:
            今日条目列表文本。
        """
        logger.debug("用户 %s 请求今日简报: %r", user_id, params)
        return _format_articles("【今日简报】", self.search_engine.today())

    def _handle_top(self, user_id: str, params: str) -> str:
        """处理热门榜单请求，返回按热度排序的条目。

        Args:
            user_id: 用户标识（用于日志追踪）。
            params: 意图识别产出的参数字符串，可含条数（如 ``10``）。

        Returns:
            热门条目列表文本。
        """
        logger.debug("用户 %s 请求热榜: %r", user_id, params)
        match = re.search(r"\d+", params)
        n = int(match.group()) if match else 5
        return _format_articles("【热门条目】", self.search_engine.top(n))

    def _handle_subscribe(
        self, user_id: str, params: str, removing: bool = False
    ) -> str:
        """处理订阅 / 退订请求。

        Args:
            user_id: 用户标识。
            params: 意图识别产出的参数字符串，即订阅主题。
            removing: ``True`` 表示退订，``False`` 表示订阅。

        Returns:
            操作结果与当前订阅列表文本；主题为空时返回用法提示。
        """
        topic = params.strip()
        if not topic:
            if removing:
                return "请指定要退订的主题，例如：/unsubscribe agent。"
            return "请指定要订阅的主题，例如：/subscribe agent。"
        if removing:
            removed = self.subscription_manager.unsubscribe(user_id, topic)
            headline = f"已退订「{topic}」。" if removed else f"你没有订阅「{topic}」。"
        else:
            added = self.subscription_manager.subscribe(user_id, topic)
            headline = (
                f"已订阅「{topic}」。" if added else f"你已经订阅过「{topic}」了。"
            )
        topics = self.subscription_manager.list_subscriptions(user_id)
        listing = "、".join(topics) if topics else "（无）"
        return f"{headline}当前订阅：{listing}"

    def _handle_help(self, user_id: str, params: str) -> str:
        """处理帮助请求，返回可用指令说明。

        Args:
            user_id: 用户标识（用于日志追踪）。
            params: 意图识别产出的参数字符串（当前未使用）。

        Returns:
            帮助文本。
        """
        logger.debug("用户 %s 请求帮助: %r", user_id, params)
        return (
            "【可用指令】\n"
            "/search <关键词> [tag:标签] [after:YYYY-MM-DD] [before:YYYY-MM-DD]"
            " — 搜索知识条目\n"
            "/today — 查看今日简报\n"
            "/top [N] — 查看热门条目（默认 5 条）\n"
            "/next — 查看下一页搜索结果\n"
            "/subscribe <主题> — 订阅主题（需要 WRITE 权限）\n"
            "/unsubscribe <主题> — 退订主题\n"
            "/help — 显示本帮助\n"
            "也可以直接说自然语言，如「搜索 agent」「今天有什么新的」「热门」。"
        )


def format_search_results(results: list[dict], query: str = "") -> str:
    """把搜索结果渲染为纯文本。

    Args:
        results: ``KnowledgeSearchEngine.search`` 返回的条目列表。
        query: 检索词，回显在标题中；为空时仅显示通用标题。

    Returns:
        渲染后的多行文本；结果为空时返回未找到提示。
    """
    header = f"【搜索结果：{query}】" if query else "【搜索结果】"
    return _format_articles(header, results)


def _format_articles(header: str, articles: list[dict]) -> str:
    """把知识条目列表渲染为纯文本回复。

    Args:
        header: 回复标题，如 ``【搜索结果】``。
        articles: 知识条目字典列表。

    Returns:
        渲染后的多行文本；列表为空时返回未找到提示。
    """
    if not articles:
        return f"{header}\n未找到匹配的知识条目。"
    lines = [f"{header}（共 {len(articles)} 条）"]
    for index, article in enumerate(articles, start=1):
        title = article.get("title") or article.get("id") or "（无标题）"
        lines.append(f"{index}. {title}")
        tags = "、".join(article.get("tags", [])) or "无"
        score = article.get("score")
        lines.append(f"   标签：{tags}；热度：{score if score is not None else '—'}")
        url = article.get("source_url") or article.get("url")
        if url:
            lines.append(f"   {url}")
        summary = article.get("summary")
        if summary:
            lines.append(f"   {summary}")
    return "\n".join(lines)
