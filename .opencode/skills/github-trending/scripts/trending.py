"""GitHub Trending 采集 CLI。

抓取 ``https://github.com/trending`` 列表页 Top 50，并发抓取各仓库页面读取
topics，仅保留 topics 命中 ``ai`` / ``llm`` / ``agent`` / ``ml`` 的仓库，并向
stdout 输出 JSON 数组。任何网络或解析失败都退回空数组，不向上抛异常。

输出字段：``name``、``url``、``stars``、``topics``、``description``。
输出契约见同目录 ``output.schema.json``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from html import unescape
from pathlib import Path
from typing import Any

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

logger = logging.getLogger(__name__)

TRENDING_URL = "https://github.com/trending?since=daily"
TOP_N = 50
AI_TOPIC_TOKENS = frozenset({"ai", "llm", "agent", "agents", "ml"})
REQUEST_TIMEOUT_SECONDS = 8.0
TOTAL_TIMEOUT_SECONDS = 9.0
MAX_CONCURRENCY = 10
USER_AGENT = "ai-knowledge-base-github-trending/0.1"

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "output.schema.json"

_ARTICLE_RE = re.compile(r"<article\b([^>]*)>(.*?)</article>", re.DOTALL)
_H2_RE = re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.DOTALL)
_REPO_HREF_RE = re.compile(r'href="/([^/"?#\s]+/[^/"?#\s]+)"')
_DESCRIPTION_RE = re.compile(
    r'<p\b[^>]*class="[^"]*\bcol-9\b[^"]*"[^>]*>(.*?)</p>', re.DOTALL
)
_STARS_RE = re.compile(
    r'href="/[^"]*/stargazers"[^>]*>(.*?)</a>', re.DOTALL
)
_LANGUAGE_RE = re.compile(
    r'<span\b[^>]*itemprop="programmingLanguage"[^>]*>(.*?)</span>', re.DOTALL
)
_TOPIC_HREF_RE = re.compile(r'href="/topics/([^"?#/]+)"')
_TAG_RE = re.compile(r"<[^>]+>")


def clean_html_text(fragment: str) -> str:
    """去掉 HTML 标签与实体，返回压缩空白后的纯文本。

    Args:
        fragment: 可能包含标签与实体的 HTML 片段。

    Returns:
        去除标签、反转义并压缩空白后的文本。
    """
    return " ".join(unescape(_TAG_RE.sub(" ", fragment)).split())


def parse_stars(text: str) -> int:
    """把展示用的 star 文本解析为整数。

    Args:
        text: 形如 ``1,234`` 或 ``12.3k`` 的展示文本。

    Returns:
        解析出的非负整数；无法解析时返回 ``0``。
    """
    cleaned = clean_html_text(text).replace(",", "").strip().lower()
    if not cleaned:
        return 0
    multiplier = 1
    if cleaned.endswith("k"):
        multiplier, cleaned = 1_000, cleaned[:-1]
    elif cleaned.endswith("m"):
        multiplier, cleaned = 1_000_000, cleaned[:-1]
    try:
        return max(int(float(cleaned) * multiplier), 0)
    except ValueError:
        return 0


def parse_trending(html_text: str, limit: int = TOP_N) -> list[dict[str, Any]]:
    """解析 Trending 列表页，提取前 ``limit`` 个仓库的基础信息。

    Args:
        html_text: Trending 列表页 HTML。
        limit: 最多解析的仓库数量。

    Returns:
        每项含 ``name`` / ``url`` / ``stars`` / ``description`` 的字典列表。
    """
    items: list[dict[str, Any]] = []
    for attrs, body in _ARTICLE_RE.findall(html_text):
        if "Box-row" not in attrs:
            continue
        h2_match = _H2_RE.search(body)
        if h2_match is None:
            continue
        name_match = _REPO_HREF_RE.search(h2_match.group(1))
        if name_match is None:
            continue
        name = name_match.group(1)
        description_match = _DESCRIPTION_RE.search(body)
        stars_match = _STARS_RE.search(body)
        items.append(
            {
                "name": name,
                "url": f"https://github.com/{name}",
                "stars": parse_stars(stars_match.group(1) if stars_match else ""),
                "description": (
                    clean_html_text(description_match.group(1))
                    if description_match
                    else ""
                ),
            }
        )
        if len(items) >= limit:
            break
    return items


def parse_topics(html_text: str) -> list[str]:
    """从仓库页面提取 topics，保序去重。

    Args:
        html_text: 仓库首页 HTML。

    Returns:
        去重后的小写 topics 列表；无 topics 时为空列表。
    """
    topics: list[str] = []
    seen: set[str] = set()
    for match in _TOPIC_HREF_RE.finditer(html_text):
        topic = unescape(match.group(1)).strip().lower()
        if topic and topic not in seen:
            seen.add(topic)
            topics.append(topic)
    return topics


def has_ai_topic(topics: list[str]) -> bool:
    """判断 topics 是否命中 AI 相关词。

    按 ``-`` / ``_`` 等非字母数字字符切分 topic 后逐词比对，避免
    ``html`` 之类的子串误命中 ``ml``。

    Args:
        topics: 仓库 topics 列表。

    Returns:
        任一词命中 ``ai`` / ``llm`` / ``agent`` / ``ml`` 时为 ``True``。
    """
    for topic in topics:
        tokens = re.split(r"[^a-z0-9]+", topic.lower())
        if any(token in AI_TOPIC_TOKENS for token in tokens):
            return True
    return False


def validate_output(items: list[dict[str, Any]]) -> None:
    """按 ``output.schema.json`` 校验输出。

    Args:
        items: 待校验的输出数组。

    Raises:
        ValidationError: 输出不符合契约。
    """
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(items)


async def _fetch_text(client: httpx.AsyncClient, url: str) -> str:
    """GET 一个页面并返回文本，非 2xx 或超时抛 ``httpx.HTTPError``。

    Args:
        client: 复用的异步 HTTP 客户端。
        url: 目标地址。

    Returns:
        响应文本。

    Raises:
        httpx.HTTPError: 网络错误、超时或非 2xx 状态码。
    """
    response = await client.get(url)
    response.raise_for_status()
    return response.text


async def _attach_topics(
    client: httpx.AsyncClient,
    item: dict[str, Any],
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    """抓取单个仓库页并附加 topics；单仓库失败时 topics 为空。

    Args:
        client: 复用的异步 HTTP 客户端。
        item: 含 ``url`` 的仓库基础信息。
        semaphore: 并发控制信号量。

    Returns:
        补充 ``topics`` 字段后的新字典。
    """
    async with semaphore:
        try:
            page = await _fetch_text(client, item["url"])
        except httpx.HTTPError as exc:
            logger.warning("仓库页抓取失败 %s: %s", item["url"], exc)
            return {**item, "topics": []}
    return {**item, "topics": parse_topics(page)}


async def collect() -> list[dict[str, Any]]:
    """执行完整采集流程并返回命中 AI topics 的仓库数组。

    Returns:
        按 Trending 顺序排列的仓库字典列表；无命中时为空列表。
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html"}
    async with httpx.AsyncClient(
        headers=headers,
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        trending_html = await _fetch_text(client, TRENDING_URL)
        base_items = parse_trending(trending_html)
        semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
        enriched = await asyncio.gather(
            *(_attach_topics(client, item, semaphore) for item in base_items)
        )
    return [item for item in enriched if has_ai_topic(item["topics"])]


def build_output() -> list[dict[str, Any]]:
    """运行采集并校验，失败时返回空数组。

    Returns:
        通过 schema 校验的输出数组，或失败时的空数组。
    """
    try:
        items = asyncio.run(
            asyncio.wait_for(collect(), timeout=TOTAL_TIMEOUT_SECONDS)
        )
    except Exception as exc:  # noqa: BLE001 - 顶层兜底，保证失败不抛异常
        logger.error("采集失败，返回空数组: %s", exc)
        return []
    try:
        validate_output(items)
    except ValidationError as exc:
        logger.error("输出未通过 schema 校验，返回空数组: %s", exc)
        return []
    return items


def _configure_streams() -> None:
    """尽量把 stdout / stderr 切到 UTF-8，避免 Windows 默认 GBK 编码报错。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            logger.debug("无法重设流编码，保留默认值")


def _emit(payload: str) -> None:
    """向 stdout 写出 UTF-8 文本，兼容被重定向到无 ``buffer`` 的流。

    Args:
        payload: 已序列化好的文本内容。
    """
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(payload)
        return
    buffer.write(payload.encode("utf-8"))
    buffer.flush()


def main() -> int:
    """CLI 入口：向 stdout 输出 JSON 数组，始终返回 0。

    Returns:
        进程退出码，固定为 ``0``。
    """
    _configure_streams()
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    items = build_output()
    _emit(json.dumps(items, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
