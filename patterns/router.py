"""Router 路由模式：两层意图分类 + 意图处理器。

意图分类分两层：

1. 关键词快速匹配：零成本，不调用 LLM。
2. LLM 分类兜底：仅在关键词无法判定时调用，处理模糊意图。

支持的意图：

- ``github_search``：调用 GitHub Search API 搜索仓库。
- ``knowledge_query``：检索本地知识库文章索引。
- ``general_chat``：交给 LLM 直接回答。

统一入口为 :func:`route`，按意图分发到对应处理器并返回字符串。
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from pipeline.model_client import LLMError, chat  # noqa: E402

try:  # pragma: no cover - 当前仓库可能尚未提供 chat_json
    from pipeline.model_client import chat_json as _chat_json_impl
except ImportError:  # pragma: no cover - 回退到本地 JSON 解析
    _chat_json_impl = None

logger = logging.getLogger(__name__)

GITHUB_SEARCH = "github_search"
KNOWLEDGE_QUERY = "knowledge_query"
GENERAL_CHAT = "general_chat"
_INTENTS = (GITHUB_SEARCH, KNOWLEDGE_QUERY, GENERAL_CHAT)

_GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
_GITHUB_RESULT_LIMIT = 5
_KNOWLEDGE_RESULT_LIMIT = 3
_HTTP_TIMEOUT_SECONDS = 20.0
_USER_AGENT = "ai-knowledge-base-router/0.1"

_ARTICLES_DIR = _REPO_ROOT / "knowledge" / "articles"
_INDEX_FILE = _ARTICLES_DIR / "index.json"

_GITHUB_HINTS = (
    "github",
    "仓库",
    "repo",
    "repository",
    "开源项目",
    "项目",
    "stars",
    "star",
)
_KNOWLEDGE_HINTS = (
    "知识库",
    "文章",
    "收录",
    "讲过",
    "提到过",
    "相关内容",
    "检索",
    "查一下",
    "有没有",
    "我之前",
)
_GITHUB_FILLERS = (
    "帮我",
    "请",
    "搜索",
    "搜一下",
    "查找",
    "找一下",
    "找",
    "一下",
    "推荐",
    "热门",
    "最火",
    "相关的",
    "关于",
    "有哪些",
    "有什么",
    "上",
)
_KNOWLEDGE_FILLERS = (
    "帮我",
    "请",
    "查一下",
    "找一下",
    "看一下",
    "关于",
    "相关的",
    "相关",
    "内容",
    "有哪些",
    "有什么",
    "吗",
    "呢",
    "的",
)
_SEPARATOR_PATTERN = re.compile(r"[\s,，。！？!?：:；;、/]+")

_GENERAL_SYSTEM_PROMPT = (
    "你是 AI 知识库助手，请用简体中文准确、简洁地回答用户问题。"
    "不确定时明确说明，不要编造事实或链接。"
)
_CLASSIFY_SYSTEM_PROMPT = "你是意图分类器。只输出一个 JSON 对象，不要输出多余文字。"
_CLASSIFY_PROMPT_TEMPLATE = """请判断下面用户输入的意图，并输出 JSON：

{{"intent": "github_search | knowledge_query | general_chat",
  "query": "用于后续处理的精简查询词",
  "reason": "一句话理由"}}

意图说明：
- github_search：想搜索 GitHub 仓库、开源项目或代码库。
- knowledge_query：想查询本地知识库中已收藏、分析过的文章。
- general_chat：普通问答、闲聊或解释概念。

用户输入：{query}"""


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
        raise ValueError("JSON 顶层不是对象")
    return payload


def _coerce_json_payload(payload: Any) -> dict[str, Any]:
    """把 ``chat_json`` 的返回结果归一化为字典。

    Args:
        payload: ``chat_json`` 的任意返回形态。

    Returns:
        解析后的字典。

    Raises:
        ValueError: 无法解析为 JSON 对象。
    """
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, tuple):
        payload = payload[0] if payload else ""
    return _parse_json_object(_response_text(payload))


def _strip_hints(query: str, hints: tuple[str, ...]) -> str:
    """移除查询中的提示词与填充词。

    Args:
        query: 原始查询。
        hints: 需要剔除的词语。

    Returns:
        以空格分隔的精简查询。
    """
    term = query
    for hint in hints:
        term = term.replace(hint, " ")
    return _SEPARATOR_PATTERN.sub(" ", term).strip()


def _classify_with_llm(query: str) -> tuple[str, str]:
    """使用 LLM 对模糊意图进行分类。

    Args:
        query: 用户原始输入。

    Returns:
        ``(intent, refined_query)``；无法识别时回退到 ``general_chat``。
    """
    prompt = _CLASSIFY_PROMPT_TEMPLATE.format(query=query)
    if _chat_json_impl is not None:
        payload = _coerce_json_payload(
            _chat_json_impl(prompt, system=_CLASSIFY_SYSTEM_PROMPT)
        )
    else:
        text = _response_text(chat(prompt, system=_CLASSIFY_SYSTEM_PROMPT))
        payload = _parse_json_object(text)

    intent = str(payload.get("intent", "")).strip()
    refined = str(payload.get("query") or query).strip()
    if intent not in _INTENTS:
        logger.warning("LLM 返回未知意图 %r，回退到 general_chat", intent)
        intent = GENERAL_CHAT
    return intent, refined or query


def classify_intent(query: str) -> tuple[str, str]:
    """两层策略识别用户意图。

    第一层关键词零成本匹配；无法明确判定时进入第二层 LLM 兜底。

    Args:
        query: 用户原始输入。

    Returns:
        ``(intent, refined_query)``。
    """
    cleaned = query.strip()
    lowered = cleaned.lower()
    github_hits = sum(1 for hint in _GITHUB_HINTS if hint in lowered)
    knowledge_hits = sum(1 for hint in _KNOWLEDGE_HINTS if hint in lowered)

    if github_hits > knowledge_hits:
        return GITHUB_SEARCH, cleaned
    if knowledge_hits > github_hits:
        return KNOWLEDGE_QUERY, cleaned

    try:
        return _classify_with_llm(cleaned)
    except (LLMError, OSError, ValueError) as exc:
        logger.warning("LLM 意图分类失败，回退到 general_chat：%s", exc)
        return GENERAL_CHAT, cleaned


def _github_search_term(query: str) -> str:
    """从用户输入中提取 GitHub 搜索关键词。

    Args:
        query: 用户原始输入或 LLM 精简后的查询。

    Returns:
        去掉触发词后的搜索词；为空时返回原始输入。
    """
    term = _strip_hints(query, _GITHUB_HINTS)
    term = _strip_hints(term, _GITHUB_FILLERS)
    return term or query.strip()


def _github_headers() -> dict[str, str]:
    """构造 GitHub Search API 请求头，密钥仅来自环境变量。

    Returns:
        请求头字典。
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": _USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def handle_github_search(query: str) -> str:
    """调用 GitHub Search API 搜索仓库。

    Args:
        query: 用户输入或精简后的查询。

    Returns:
        人类可读的搜索结果；失败时返回错误说明。
    """
    term = _github_search_term(query)
    if not term:
        return "请提供要在 GitHub 上搜索的关键词。"

    encoded = urllib.parse.quote(term, safe="")
    url = (
        f"{_GITHUB_SEARCH_URL}?q={encoded}"
        f"&sort=stars&order=desc&per_page={_GITHUB_RESULT_LIMIT}"
    )
    request = urllib.request.Request(url, headers=_github_headers())

    try:
        with urllib.request.urlopen(  # noqa: S310 - 固定为 https URL
            request, timeout=_HTTP_TIMEOUT_SECONDS
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        logger.error("GitHub 搜索失败：HTTP %s", exc.code)
        return f"GitHub 搜索失败：HTTP {exc.code}。请稍后重试。"
    except (
        urllib.error.URLError,
        OSError,
        json.JSONDecodeError,
        http.client.HTTPException,
    ) as exc:
        logger.error("GitHub 搜索失败：%s", exc)
        return f"GitHub 搜索失败：{exc}。请稍后重试。"

    items = payload.get("items", []) if isinstance(payload, dict) else []
    if not items:
        return f"GitHub 上没有找到与「{term}」相关的仓库。"

    lines = [f"GitHub 上关于「{term}」的热门仓库："]
    for index, item in enumerate(items[:_GITHUB_RESULT_LIMIT], start=1):
        name = item.get("full_name") or item.get("name") or "未知仓库"
        stars = item.get("stargazers_count", 0)
        language = item.get("language") or "未知语言"
        description = (item.get("description") or "无描述").strip()
        html_url = item.get("html_url", "")
        lines.append(
            f"{index}. {name}（stars {stars}，{language}）\n"
            f"   {description}\n"
            f"   {html_url}"
        )
    return "\n".join(lines)


def _normalize_index(data: Any) -> list[dict[str, Any]]:
    """把不同的索引结构归一化为文章列表。

    Args:
        data: ``index.json`` 的原始内容。

    Returns:
        字典列表。
    """
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("articles", "items", "entries", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return [value for value in data.values() if isinstance(value, dict)]
    return []


def _scan_articles() -> list[dict[str, Any]]:
    """在没有索引文件时扫描文章目录作为回退。

    Returns:
        文章字典列表。
    """
    if not _ARTICLES_DIR.is_dir():
        return []
    articles: list[dict[str, Any]] = []
    for path in sorted(_ARTICLES_DIR.glob("*.json")):
        if path.name == _INDEX_FILE.name:
            continue
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取文章失败 %s：%s", path.name, exc)
            continue
        if isinstance(item, dict):
            articles.append(item)
    return articles


def _load_article_index() -> list[dict[str, Any]]:
    """加载本地知识库文章索引。

    优先读取 ``knowledge/articles/index.json``；缺失或损坏时回退扫描
    ``knowledge/articles/*.json``。

    Returns:
        文章字典列表。
    """
    if _INDEX_FILE.is_file():
        try:
            data = json.loads(_INDEX_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取索引失败 %s：%s", _INDEX_FILE, exc)
        else:
            return _normalize_index(data)

    logger.warning("未找到可用索引 %s，回退扫描文章目录", _INDEX_FILE)
    return _scan_articles()


def _knowledge_terms(query: str) -> list[str]:
    """从查询中提取知识库检索词。

    Args:
        query: 用户输入。

    Returns:
        检索词列表；无法提取时回退到原始输入。
    """
    cleaned = _strip_hints(query, _KNOWLEDGE_HINTS)
    cleaned = _strip_hints(cleaned, _KNOWLEDGE_FILLERS)
    terms = [part for part in _SEPARATOR_PATTERN.split(cleaned) if part]
    return terms or [query.strip()]


def _score_article(article: dict[str, Any], terms: list[str]) -> int:
    """按字段权重为文章计算相关度。

    Args:
        article: 文章字典。
        terms: 检索词列表。

    Returns:
        相关度分数，0 表示不相关。
    """
    title = str(article.get("title", "")).lower()
    summary = str(article.get("summary", "")).lower()
    content = str(article.get("content", "")).lower()
    tags = " ".join(str(tag) for tag in article.get("tags", [])).lower()

    score = 0
    for term in terms:
        needle = term.lower()
        if not needle:
            continue
        if needle in title:
            score += 5
        if needle in tags:
            score += 3
        if needle in summary:
            score += 2
        if needle in content:
            score += 1
    return score


def handle_knowledge_query(query: str) -> str:
    """从本地知识库文章索引中检索相关内容。

    Args:
        query: 用户输入或精简后的查询。

    Returns:
        人类可读的检索结果；无命中时返回提示。
    """
    articles = _load_article_index()
    if not articles:
        return "知识库索引为空，请先运行采集与分析流水线。"

    terms = _knowledge_terms(query)
    scored = sorted(
        ((_score_article(article, terms), article) for article in articles),
        key=lambda pair: pair[0],
        reverse=True,
    )
    matches = [article for score, article in scored if score > 0][
        :_KNOWLEDGE_RESULT_LIMIT
    ]
    if not matches:
        return f"知识库中暂未找到与「{query.strip()}」相关的文章。"

    lines = [f"在知识库中找到 {len(matches)} 篇相关文章："]
    for index, article in enumerate(matches, start=1):
        title = str(article.get("title", "未命名文章"))
        source_url = str(article.get("source_url", ""))
        summary = str(article.get("summary", "")).strip()
        if len(summary) > 120:
            summary = f"{summary[:120]}…"
        tags = article.get("tags", [])
        tag_text = "、".join(str(tag) for tag in tags) if tags else "无标签"
        lines.append(
            f"{index}. {title}\n"
            f"   标签：{tag_text}\n"
            f"   摘要：{summary or '无摘要'}\n"
            f"   来源：{source_url or '无链接'}"
        )
    return "\n".join(lines)


def handle_general_chat(query: str) -> str:
    """调用 LLM 直接回答通用问题。

    Args:
        query: 用户输入。

    Returns:
        LLM 回答文本；失败时返回错误说明。
    """
    try:
        response = chat(query, system=_GENERAL_SYSTEM_PROMPT)
    except (LLMError, OSError) as exc:
        logger.error("通用问答调用失败：%s", exc)
        return f"抱歉，回答生成失败：{exc}"
    return _response_text(response).strip() or "抱歉，模型没有返回内容。"


_HANDLERS = {
    GITHUB_SEARCH: handle_github_search,
    KNOWLEDGE_QUERY: handle_knowledge_query,
    GENERAL_CHAT: handle_general_chat,
}


def route(query: str) -> str:
    """路由统一入口：分类意图并分发到对应处理器。

    Args:
        query: 用户原始输入。

    Returns:
        处理器生成的字符串结果。
    """
    if not query or not query.strip():
        return "请输入有效的问题或查询。"

    intent, refined = classify_intent(query)
    logger.info("路由意图=%s 原始查询=%r 处理后查询=%r", intent, query, refined)
    handler = _HANDLERS.get(intent, handle_general_chat)
    return handler(refined or query)


_DEMO_QUERIES = (
    "帮我搜索 GitHub 上关于 RAG 的开源项目",
    "知识库里有关于 LangGraph 的文章吗",
    "用一句话解释什么是 MCP",
)


def _main(argv: list[str] | None = None) -> int:
    """运行路由示例。

    Args:
        argv: 命令行参数；为空时使用内置示例查询。

    Returns:
        进程退出码，0 表示成功。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    queries = argv or list(_DEMO_QUERIES)
    for query in queries:
        logger.info("查询：%s", query)
        logger.info("结果：\n%s", route(query))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
