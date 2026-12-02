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
- ``SubscriptionManager``：用户订阅增删查，可选 JSON 文件持久化。
- ``PermissionManager``：READ / WRITE / DELETE 三级权限控制。
- ``KnowledgeBot``：整合以上组件的统一入口 ``handle_message``。

权限约定：搜索 / 今日 / 热榜 / 帮助只需 READ；订阅与退订需要 WRITE；
DELETE 保留给未来的内容删除类操作。

用法示例::

    bot = KnowledgeBot()
    reply = bot.handle_message("u-42", "/search agent")
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from enum import Enum, IntEnum
from pathlib import Path
from typing import ClassVar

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


class KnowledgeSearchEngine:
    """基于 ``knowledge/articles/*.json`` 的知识条目搜索引擎。

    每个条目是一个 JSON 文件，字段契约见 ``schema/article.schema.json``。
    检索在内存中完成，适合单机知识库规模；不写入、不修改任何数据。
    """

    def __init__(self, articles_dir: str | Path) -> None:
        """初始化搜索引擎并加载条目。

        Args:
            articles_dir: 知识条目目录，如 ``knowledge/articles``。

        Raises:
            FileNotFoundError: 目录不存在。
        """
        self._articles_dir = Path(articles_dir)
        self._articles: list[dict] = []
        self.reload()

    @property
    def articles_dir(self) -> Path:
        """知识条目目录路径。"""
        return self._articles_dir

    def reload(self) -> int:
        """重新加载全部知识条目。

        解析失败的文件记录警告并跳过，不中断整体加载。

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
            if isinstance(data, dict):
                articles.append(data)
        self._articles = articles
        logger.info("已加载 %d 条知识条目", len(articles))
        return len(articles)

    def search(
        self,
        keyword: str = "",
        tags: list[str] | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """按关键词、标签与日期范围检索知识条目（加权排序）。

        Args:
            keyword: 空格分隔的关键词，大小写不敏感，匹配标题 / 摘要 /
                正文 / 标签，命中任意关键词即入选（OR 语义）。
            tags: 标签列表，需全部命中（AND 语义）。
            date_from: ``collected_at`` 起始日期（含当天）。
            date_to: ``collected_at`` 结束日期（含当天）。
            limit: 返回条数上限。

        Returns:
            知识条目字典列表。带关键词时按加权相关度倒序（标题 3 分、
            摘要 / 标签 2 分、正文 1 分，逐词累加），同分依次按 ``score``、
            ``collected_at`` 倒序；无关键词时按 ``collected_at`` 倒序。
        """
        wanted_tags = {tag.strip().lower() for tag in (tags or []) if tag.strip()}
        words = [word.lower() for word in keyword.split() if word.strip()]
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
    ) -> None:
        """初始化知识库机器人。

        Args:
            articles_dir: 知识条目目录；缺省为项目根下 ``knowledge/articles``。
            subscriptions_path: 订阅持久化文件路径；为 ``None`` 时仅存内存。
            permission_manager: 自定义权限管理器；缺省新建
                ``PermissionManager()``（默认 READ）。
        """
        self.search_engine = KnowledgeSearchEngine(articles_dir)
        self.subscription_manager = SubscriptionManager(subscriptions_path)
        self.permission_manager = permission_manager or PermissionManager()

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
        """处理搜索请求。

        支持过滤键：``tag:标签``、``after:YYYY-MM-DD``、``before:YYYY-MM-DD``，
        其余文本作为关键词。

        Args:
            user_id: 用户标识（用于日志追踪）。
            params: 意图识别产出的参数字符串。

        Returns:
            搜索结果列表文本；无结果或参数非法时返回对应提示。
        """
        logger.debug("用户 %s 搜索: %r", user_id, params)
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
                    return f"日期「{value}」格式不对，应为 YYYY-MM-DD。"
                if key == "after":
                    date_from = parsed
                else:
                    date_to = parsed
        keyword = _FILTER_TOKEN_RE.sub(" ", params).strip()
        results = self.search_engine.search(
            keyword=keyword,
            tags=tags,
            date_from=date_from,
            date_to=date_to,
            limit=5,
        )
        return format_search_results(results, query=keyword)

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
