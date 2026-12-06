"""四步知识库自动化流水线。

流程：采集（GitHub Search / RSS）→ LLM 分析 → 去重整理与校验 → 保存文章。
原始记录只追加到 ``knowledge/raw/``，最终文章写入 ``knowledge/articles/``。

RSS 条目默认来自 Hacker News RSS，且必须能解析出 ``item?id=<数字>``，
以复用现有 ``hacker_news`` 数据契约。
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import ssl
import sys
import tempfile
import time
import tomllib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

import httpx
import yaml

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from spam_filter import detect_spam

from pipeline.model_client import (
    LLMConfigurationError,
    LLMError,
    LLMProvider,
    chat_with_retry,
    create_provider,
    tracker,
)
from src.schema.validate import (
    SchemaValidationError,
    validate_article,
    validate_raw_record,
)

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
_RAW_DIR = _REPO_ROOT / "knowledge" / "raw"
_ARTICLES_DIR = _REPO_ROOT / "knowledge" / "articles"
_TAGS_FILE = _REPO_ROOT / "knowledge" / "tags.yaml"
_CONFIG_FILE = _REPO_ROOT / "config.toml"
_LOGS_DIR = _REPO_ROOT / "logs"

_GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
_DEFAULT_TOPICS = ("llm", "ai", "agent", "rag", "machine-learning")
_DEFAULT_RSS_FEEDS = (
    "https://hnrss.org/newest?q=AI",
    "https://hnrss.org/newest?q=LLM",
    "https://hnrss.org/newest?q=agent",
)
_DEFAULT_LIMIT = 20
_DEFAULT_LOOKBACK_DAYS = 7
_DEFAULT_TEMPERATURE = 0.2
_DEFAULT_MAX_RETRIES = 3
# deepseek-flash 等推理模型先产出 reasoning_content 再写正文，上限需给推理留余量。
_ANALYSIS_MAX_TOKENS = 4000
# 分析结果解析/校验失败后，带纠正提示重新生成的额外次数。
_ANALYSIS_REPAIR_ATTEMPTS = 2
_HTTP_TIMEOUT_SECONDS = 30.0
_PROMPT_VERSION = "pipeline-v1"
_USER_AGENT = "ai-knowledge-base-pipeline/0.1"


def _client_verify() -> ssl.SSLContext | bool:
    """返回 ``httpx.Client`` 的 TLS 校验配置。

    本机 Windows 的 hosts 可能把 GitHub 域名指向本地加速器（如 Steam++），
    其根证书只装在 Windows 证书库、不在 certifi。安装了 ``truststore`` 时
    改用系统证书库；否则回退 httpx 默认（certifi）。

    Returns:
        truststore 的 SSLContext；未安装 truststore 时返回 ``True``。
    """
    try:
        import truststore
    except ImportError:  # 可选依赖：未安装时保持 httpx 默认 CA 行为
        return True
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

_SOURCE_PREFIX = {"github_trending": "gh", "hacker_news": "hn"}
_SYSTEM_PROMPT = (
    "你是严谨的 AI 技术知识库分析助手。只能基于给定信息分析，不得编造功能、数据或来源。"
)

_TAG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_RSS_ITEM_RE = re.compile(r"<item\b[^>]*>(.*?)</item>", re.IGNORECASE | re.DOTALL)
_RSS_LINK_HREF_RE = re.compile(r"<link\b[^>]*href=[\"']([^\"']+)[\"']", re.IGNORECASE)
_RSS_LINK_TEXT_RE = re.compile(r"<link\b[^>]*>(.*?)</link>", re.IGNORECASE | re.DOTALL)
_HN_ID_RE = re.compile(r"news\.ycombinator\.com/item\?id=(\d+)", re.IGNORECASE)
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_KEYWORD_TAGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("mcp", ("mcp", "model context protocol")),
    ("rag", ("rag", "retrieval augmented", "retrieval-augmented", "检索增强")),
    (
        "coding-agent",
        ("coding agent", "code agent", "claude code", "cursor", "codex"),
    ),
    ("agent", ("agent", "agents", "智能体")),
    ("orchestration", ("orchestration", "编排", "workflow", "工作流")),
    ("fine-tuning", ("fine-tuning", "finetune", "微调")),
    ("inference", ("inference", "推理")),
    ("reasoning", ("reasoning", "推理")),
    ("embedding", ("embedding", "向量")),
    ("vector-database", ("vector database", "向量数据库")),
    ("multimodal", ("multimodal", "多模态")),
    ("benchmark", ("benchmark", "基准")),
    ("evaluation", ("evaluation", "eval", "评测")),
    ("dataset", ("dataset", "数据集")),
    ("training", ("training", "训练")),
    ("safety", ("safety", "安全")),
    ("tooling", ("tooling", "tool", "工具")),
    ("open-source", ("open source", "open-source", "开源")),
    ("prompt-engineering", ("prompt engineering", "提示词", "prompt")),
    ("llm", ("llm", "llms", "large language model", "大模型", "语言模型")),
    ("framework", ("framework", "框架")),
)


class PipelineError(RuntimeError):
    """流水线无法继续时抛出。"""


@dataclass(frozen=True)
class PipelineSettings:
    """从 ``config.toml`` 解析出的运行配置。

    Attributes:
        topics: GitHub Search 使用的 topic 列表。
        lookback_days: GitHub 仓库创建时间回看天数。
        rss_feeds: RSS 源地址列表。
        temperature: LLM 采样温度。
        max_retries: LLM 重试次数。
    """

    topics: tuple[str, ...]
    lookback_days: int
    rss_feeds: tuple[str, ...]
    temperature: float
    max_retries: int


@dataclass(frozen=True)
class CollectedItem:
    """采集阶段的统一条目。

    Attributes:
        source: 数据契约中的来源，``github_trending`` 或 ``hacker_news``。
        source_item_id: 来源侧稳定数字 ID。
        title: 原始标题。
        source_url: 原始链接。
        description: 原始简介或描述。
        collected_at: 采集时间（ISO 8601）。
        run_id: 本次流水线运行 ID。
        author: 作者或仓库 owner。
        score: 热度指标（GitHub star / HN points）。
        raw: 来源原始字段快照。
    """

    source: str
    source_item_id: str
    title: str
    source_url: str
    description: str
    collected_at: str
    run_id: str
    author: str | None = None
    score: int | None = None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class AnalyzedItem:
    """分析阶段的统一条目。

    Attributes:
        item: 对应的采集条目。
        summary: 中文摘要。
        content: Markdown 正文。
        tags: 受控标签。
        quality_score: LLM 质量评分（1-10）。
        model: 产出内容的模型名。
        analyzed_at: 分析时间（ISO 8601）。
    """

    item: CollectedItem
    summary: str
    content: str
    tags: tuple[str, ...]
    quality_score: int
    model: str
    analyzed_at: str


def _now_iso() -> str:
    """返回当前 ``Asia/Shanghai`` 时间的 ISO 8601 字符串。"""
    return datetime.now(_TZ).isoformat(timespec="seconds")


def _today() -> str:
    """返回 ``Asia/Shanghai`` 时区的日期字符串。"""
    return datetime.now(_TZ).strftime("%Y-%m-%d")


def _today_compact() -> str:
    """返回 ``Asia/Shanghai`` 时区的紧凑日期字符串（YYYYMMDD）。

    用于 ``logs/run_YYYYMMDD.jsonl`` 运行日志命名，与
    ``cat logs/run_$(date +%Y%m%d).jsonl`` 对齐。
    """
    return datetime.now(_TZ).strftime("%Y%m%d")


_BATCH_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _batch_date() -> str:
    """返回批次归属日期（采集计划日，``YYYY-MM-DD``）。

    优先读取环境变量 ``COLLECT_BATCH_DATE``（由调度方注入，表示本次采集
    所属的计划日，防止调度延迟跨午夜把批次翻到第二天）；未设置或格式
    非法时回退 :func:`_today`。

    Returns:
        批次归属日期字符串。
    """
    raw = os.environ.get("COLLECT_BATCH_DATE", "").strip()
    if raw and _BATCH_DATE_PATTERN.match(raw):
        return raw
    return _today()


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """将值安全地视作只读映射。

    Args:
        value: 任意配置值。

    Returns:
        原值（若为 Mapping），否则空映射。
    """
    return value if isinstance(value, Mapping) else {}


def _load_config() -> dict[str, Any]:
    """读取 ``config.toml``。

    Returns:
        解析后的配置；文件缺失时返回空字典。

    Raises:
        PipelineError: TOML 语法错误。
    """
    try:
        with _CONFIG_FILE.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        logger.warning("未找到 %s，使用内置默认配置", _CONFIG_FILE)
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise PipelineError(f"配置文件解析失败: {exc}") from exc


def _build_settings(config: Mapping[str, Any]) -> PipelineSettings:
    """从配置构造运行设置。

    Args:
        config: ``config.toml`` 的解析结果。

    Returns:
        带默认值兜底的运行设置。
    """
    collect_cfg = _as_mapping(config.get("collect"))
    github_cfg = _as_mapping(collect_cfg.get("github_trending"))
    rss_cfg = _as_mapping(collect_cfg.get("rss"))
    llm_cfg = _as_mapping(config.get("llm"))

    topics_raw = github_cfg.get("topics", _DEFAULT_TOPICS)
    topics = (
        tuple(str(topic) for topic in topics_raw)
        if isinstance(topics_raw, list) and topics_raw
        else _DEFAULT_TOPICS
    )
    lookback_raw = github_cfg.get("lookback_days", _DEFAULT_LOOKBACK_DAYS)
    lookback_days = (
        lookback_raw
        if isinstance(lookback_raw, int) and lookback_raw > 0
        else _DEFAULT_LOOKBACK_DAYS
    )
    feeds_raw = rss_cfg.get("feeds", _DEFAULT_RSS_FEEDS)
    rss_feeds = (
        tuple(str(feed) for feed in feeds_raw)
        if isinstance(feeds_raw, list) and feeds_raw
        else _DEFAULT_RSS_FEEDS
    )
    temperature_raw = llm_cfg.get("temperature", _DEFAULT_TEMPERATURE)
    temperature = (
        float(temperature_raw)
        if isinstance(temperature_raw, (int, float))
        else _DEFAULT_TEMPERATURE
    )
    retries_raw = llm_cfg.get("max_retries", _DEFAULT_MAX_RETRIES)
    max_retries = (
        retries_raw
        if isinstance(retries_raw, int) and retries_raw >= 0
        else _DEFAULT_MAX_RETRIES
    )
    return PipelineSettings(
        topics=topics,
        lookback_days=lookback_days,
        rss_feeds=rss_feeds,
        temperature=temperature,
        max_retries=max_retries,
    )


def _load_tag_vocabulary() -> set[str]:
    """加载受控标签词表。

    Returns:
        标签集合。

    Raises:
        PipelineError: 词表缺失、无法解析或为空。
    """
    try:
        data = yaml.safe_load(_TAGS_FILE.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise PipelineError(f"读取标签词表失败: {exc}") from exc
    tags = data.get("tags") if isinstance(data, Mapping) else None
    if not isinstance(tags, list) or not tags:
        raise PipelineError("标签词表为空或格式非法")
    return {str(tag) for tag in tags}


def _clean_text(value: Any) -> str:
    """清理 XML / HTML 文本片段。

    Args:
        value: 原始文本。

    Returns:
        去标签、反转义并压缩空白后的文本。
    """
    text = _CDATA_RE.sub(r"\1", str(value))
    text = html.unescape(text)
    text = _HTML_TAG_RE.sub(" ", text)
    return " ".join(text.split()).strip()


def _extract_rss_tag(block: str, tag: str) -> str:
    """提取 RSS 条目中的指定标签文本。

    Args:
        block: 单个 ``<item>`` 内容。
        tag: 标签名，如 ``title`` 或 ``dc:creator``。

    Returns:
        清理后的标签文本；缺失时为空字符串。
    """
    pattern = re.compile(
        rf"<{re.escape(tag)}(?:\s[^>]*)?>(.*?)</{re.escape(tag)}>",
        re.IGNORECASE | re.DOTALL,
    )
    match = pattern.search(block)
    return _clean_text(match.group(1)) if match else ""


def _extract_rss_link(block: str) -> str:
    """提取 RSS 条目的链接。

    Args:
        block: 单个 ``<item>`` 内容。

    Returns:
        链接字符串；缺失时为空字符串。
    """
    match = _RSS_LINK_HREF_RE.search(block)
    if match:
        return html.unescape(match.group(1).strip())
    match = _RSS_LINK_TEXT_RE.search(block)
    return _clean_text(match.group(1)) if match else ""


def _is_http_url(value: str) -> bool:
    """判断字符串是否为 ``http(s)`` URL。"""
    return value.startswith(("http://", "https://"))


def _github_headers(token: str | None) -> dict[str, str]:
    """构造 GitHub API 请求头。

    Args:
        token: 可选 ``GITHUB_TOKEN``。

    Returns:
        GitHub API 请求头。
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _collect_github(
    client: httpx.Client,
    limit: int,
    run_id: str,
    collected_at: str,
    settings: PipelineSettings,
) -> list[CollectedItem]:
    """从 GitHub Search API 采集 AI 相关仓库。

    Args:
        client: 复用的 HTTP 客户端。
        limit: 最多返回条数。
        run_id: 本次运行 ID。
        collected_at: 采集时间。
        settings: 运行配置。

    Returns:
        去重并按 star 排序后的采集条目。
    """
    cutoff = datetime.now(_TZ) - timedelta(days=settings.lookback_days)
    since = cutoff.strftime("%Y-%m-%d")
    per_page = min(max(limit, 10), 100)
    token = os.getenv("GITHUB_TOKEN")
    headers = _github_headers(token)
    unique: dict[str, CollectedItem] = {}

    for index, topic in enumerate(settings.topics):
        query = f"topic:{topic} created:>{since}"
        params = {
            "q": query,
            "sort": "stars",
            "order": "desc",
            "per_page": per_page,
        }
        logger.debug("GitHub 搜索 topic=%s query=%s", topic, query)
        try:
            response = client.get(_GITHUB_SEARCH_URL, params=params, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("GitHub 搜索请求失败（topic=%s）：%s", topic, exc)
            continue
        if response.status_code == 403:
            logger.warning("GitHub API 限流，停止后续 GitHub 采集")
            break
        if response.status_code != 200:
            logger.warning(
                "GitHub 搜索返回 HTTP %d（topic=%s）",
                response.status_code,
                topic,
            )
            continue
        try:
            payload = response.json()
        except ValueError as exc:
            logger.warning("GitHub 响应不是合法 JSON：%s", exc)
            continue
        entries = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            repo_id = entry.get("id")
            full_name = entry.get("full_name")
            html_url = entry.get("html_url")
            if (
                not isinstance(repo_id, int)
                or not isinstance(full_name, str)
                or not isinstance(html_url, str)
            ):
                continue
            description = " ".join(str(entry.get("description") or "").split())
            title = f"{full_name} — {description}" if description else full_name
            owner = entry.get("owner")
            author = (
                owner.get("login")
                if isinstance(owner, dict) and isinstance(owner.get("login"), str)
                else None
            )
            stars_raw = entry.get("stargazers_count", 0)
            stars = stars_raw if isinstance(stars_raw, int) else 0
            topics_raw = entry.get("topics")
            topics = (
                [
                    str(topic_name)
                    for topic_name in topics_raw
                    if isinstance(topic_name, str)
                ]
                if isinstance(topics_raw, list)
                else []
            )
            source_item_id = str(repo_id)
            unique[source_item_id] = CollectedItem(
                source="github_trending",
                source_item_id=source_item_id,
                title=title,
                source_url=html_url,
                description=description,
                collected_at=collected_at,
                run_id=run_id,
                author=author,
                score=max(stars, 0),
                raw={
                    "query": query,
                    "language": entry.get("language"),
                    "topics": topics,
                    "description": description,
                    "forks_count": entry.get("forks_count"),
                },
            )
        if index < len(settings.topics) - 1:
            time.sleep(0.2)

    ordered = sorted(
        unique.values(),
        key=lambda item: (-(item.score or 0), item.source_item_id),
    )
    logger.info("GitHub 采集完成：%d 条候选", len(ordered))
    return ordered[:limit]


def _parse_rss_items(
    xml_text: str,
    feed_url: str,
    run_id: str,
    collected_at: str,
) -> list[CollectedItem]:
    """解析 RSS XML 为采集条目。

    仅接受能从 ``comments`` / ``guid`` / ``link`` 中解析出
    ``news.ycombinator.com/item?id=<数字>`` 的条目，以匹配现有数据契约。

    Args:
        xml_text: RSS 响应文本。
        feed_url: 来源 feed 地址。
        run_id: 本次运行 ID。
        collected_at: 采集时间。

    Returns:
        解析出的采集条目。
    """
    items: list[CollectedItem] = []
    for block in _RSS_ITEM_RE.findall(xml_text):
        title = _extract_rss_tag(block, "title")
        link = _extract_rss_link(block)
        comments_url = _extract_rss_tag(block, "comments")
        guid = _extract_rss_tag(block, "guid")
        id_match = (
            _HN_ID_RE.search(comments_url)
            or _HN_ID_RE.search(guid)
            or _HN_ID_RE.search(link)
            or _HN_ID_RE.search(block)
        )
        if id_match is None:
            logger.debug("跳过无 HN item id 的 RSS 条目：%s", title or link)
            continue
        source_url = link if _is_http_url(link) else comments_url
        if not title or not _is_http_url(source_url):
            continue
        description = _extract_rss_tag(block, "description")
        points_match = re.search(r"Points:\s*(\d+)", description, re.IGNORECASE)
        score = int(points_match.group(1)) if points_match else None
        author = _extract_rss_tag(block, "dc:creator") or _extract_rss_tag(
            block, "author"
        )
        items.append(
            CollectedItem(
                source="hacker_news",
                source_item_id=id_match.group(1),
                title=title,
                source_url=source_url,
                description=description,
                collected_at=collected_at,
                run_id=run_id,
                author=author or None,
                score=score,
                raw={
                    "feed": feed_url,
                    "guid": guid,
                    "comments_url": comments_url,
                    "description": description,
                    "pub_date": _extract_rss_tag(block, "pubDate"),
                },
            )
        )
    return items


def _collect_rss(
    client: httpx.Client,
    limit: int,
    run_id: str,
    collected_at: str,
    feeds: Sequence[str],
) -> list[CollectedItem]:
    """从 RSS 源采集 AI 相关内容。

    Args:
        client: 复用的 HTTP 客户端。
        limit: 最多返回条数。
        run_id: 本次运行 ID。
        collected_at: 采集时间。
        feeds: RSS 源地址列表。

    Returns:
        去重并按热度排序后的采集条目。
    """
    unique: dict[str, CollectedItem] = {}
    headers = {"Accept": "application/rss+xml, application/xml;q=0.9"}
    for feed_url in feeds:
        try:
            response = client.get(feed_url, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("RSS 请求失败（%s）：%s", feed_url, exc)
            continue
        if response.status_code != 200:
            logger.warning("RSS 返回 HTTP %d（%s）", response.status_code, feed_url)
            continue
        feed_items = _parse_rss_items(response.text, feed_url, run_id, collected_at)
        logger.info("RSS 源 %s 解析到 %d 条", feed_url, len(feed_items))
        for item in feed_items:
            unique[item.source_item_id] = item

    ordered = sorted(
        unique.values(),
        key=lambda item: (-(item.score or 0), item.source_item_id),
    )
    logger.info("RSS 采集完成：%d 条候选", len(ordered))
    return ordered[:limit]


def _raw_record(item: CollectedItem) -> dict[str, Any]:
    """将采集条目转换为 raw schema 记录。

    Args:
        item: 采集条目。

    Returns:
        可写入 JSONL 的原始记录。
    """
    record: dict[str, Any] = {
        "source": item.source,
        "source_item_id": item.source_item_id,
        "title": item.title,
        "source_url": item.source_url,
        "collected_at": item.collected_at,
        "run_id": item.run_id,
    }
    if item.author:
        record["author"] = item.author
    if item.score is not None:
        record["score"] = item.score
    if item.raw:
        record["raw"] = item.raw
    return record


def _lock_path_for(path: Path) -> Path:
    """生成目标文件对应的跨进程锁文件路径。

    Args:
        path: 需要加锁的文件。

    Returns:
        临时目录下的锁文件路径。
    """
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"ai-knowledge-base-{digest}.lock"


def _lock_file(handle: BinaryIO) -> None:
    """对锁文件加独占锁。

    Args:
        handle: 以 ``a+b`` 打开的锁文件。

    Raises:
        OSError: 无法获取锁。
    """
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _unlock_file(handle: BinaryIO) -> None:
    """释放锁文件。

    Args:
        handle: 已加锁的文件句柄。
    """
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _append_records(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    """以只追加方式写入 JSONL，并持有独占文件锁。

    Args:
        path: 目标 JSONL 路径。
        records: 待写入记录。
    """
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _lock_path_for(path)
    with lock_path.open("a+b") as lock_handle:
        _lock_file(lock_handle)
        try:
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                for record in records:
                    handle.write(json.dumps(dict(record), ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            _unlock_file(lock_handle)


def _append_raw_items(items: Sequence[CollectedItem]) -> None:
    """按来源将采集条目追加到当日 raw JSONL。

    Args:
        items: 采集条目。

    Raises:
        PipelineError: raw 记录不符合契约或写入失败。
    """
    grouped: dict[str, list[CollectedItem]] = {}
    for item in items:
        grouped.setdefault(item.source, []).append(item)
    date = _batch_date()
    for source, group in grouped.items():
        records: list[dict[str, Any]] = []
        for item in group:
            record = _raw_record(item)
            try:
                validate_raw_record(record)
            except SchemaValidationError as exc:
                logger.error("raw 记录校验失败，跳过 %s：%s", item.source_url, exc)
                continue
            records.append(record)
        path = _RAW_DIR / f"{date}_{source}.jsonl"
        try:
            _append_records(path, records)
        except OSError as exc:
            raise PipelineError(f"写入 raw 文件失败: {exc}") from exc
        logger.info("已追加 %d 条 raw 记录到 %s", len(records), path)


def _clean_tag(value: Any) -> str:
    """将标签清洗为小写 kebab-case。

    Args:
        value: 原始标签。

    Returns:
        清洗后的标签字符串。
    """
    tag = str(value).strip().lower()
    tag = re.sub(r"[\s_]+", "-", tag)
    tag = re.sub(r"[^a-z0-9-]", "", tag)
    tag = re.sub(r"-{2,}", "-", tag)
    return tag.strip("-")


def _contains_keyword(text: str, keyword: str) -> bool:
    """判断文本是否包含关键词。

    Args:
        text: 已转小写的文本。
        keyword: 关键词。

    Returns:
        命中时为 ``True``。ASCII 关键词按词边界匹配。
    """
    if keyword.isascii():
        pattern = rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return keyword in text


def _infer_tags(text: str, vocabulary: set[str]) -> list[str]:
    """根据关键词推断受控标签。

    Args:
        text: 标题与描述拼接文本。
        vocabulary: 受控标签词表。

    Returns:
        推断出的标签列表，最多 5 个。
    """
    haystack = text.lower()
    inferred: list[str] = []
    for tag, keywords in _KEYWORD_TAGS:
        if tag not in vocabulary:
            continue
        if any(_contains_keyword(haystack, keyword) for keyword in keywords):
            inferred.append(tag)
            if len(inferred) >= 5:
                break
    return inferred


def _normalize_tags(raw_tags: Any, text: str, vocabulary: set[str]) -> list[str]:
    """清洗 LLM 标签并回退到关键词推断。

    Args:
        raw_tags: LLM 返回的标签字段。
        text: 用于推断标签的标题与描述。
        vocabulary: 受控标签词表。

    Returns:
        1-5 个合法标签。

    Raises:
        PipelineError: 词表为空导致无法生成标签。
    """
    tags: list[str] = []
    if isinstance(raw_tags, list):
        for value in raw_tags:
            tag = _clean_tag(value)
            if _TAG_RE.match(tag) and tag in vocabulary and tag not in tags:
                tags.append(tag)
    if not tags:
        tags = _infer_tags(text, vocabulary)
    if not tags:
        fallback = "llm" if "llm" in vocabulary else min(vocabulary)
        tags = [fallback]
    return tags[:5]


def _normalize_summary(value: Any) -> str:
    """规范化摘要。

    Args:
        value: LLM 返回的摘要字段。

    Returns:
        非空且不超过 100 字的摘要。

    Raises:
        PipelineError: 摘要为空。
    """
    summary = " ".join(str(value or "").split())
    if not summary:
        raise PipelineError("摘要为空")
    return summary[:100]


def _normalize_quality_score(value: Any) -> int:
    """规范化 1-10 质量评分。

    Args:
        value: LLM 返回的评分字段。

    Returns:
        合法评分。

    Raises:
        PipelineError: 评分缺失、非数字或越界。
    """
    if isinstance(value, str):
        match = re.search(r"\d+", value)
        value = match.group(0) if match else value
    try:
        score = int(value)
    except (TypeError, ValueError) as exc:
        raise PipelineError("quality_score 不是整数") from exc
    if not 1 <= score <= 10:
        raise PipelineError(f"quality_score 越界: {score}")
    return score


def _parse_analysis_response(raw: str) -> Mapping[str, Any]:
    """从 LLM 响应中提取第一个可解析的 JSON 对象。

    允许响应带有 Markdown 代码块或前后说明文字：从每个 ``{`` 起用
    ``raw_decode`` 尝试解析，忽略尾部多余文本。语法错误抛出
    :class:`PipelineError`，交由上层带纠正提示重试。

    Args:
        raw: LLM 返回文本。

    Returns:
        解析后的 JSON 对象。

    Raises:
        PipelineError: 未找到 JSON 对象或全部候选解析失败。
    """
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    decoder = json.JSONDecoder()
    start = text.find("{")
    if start < 0:
        raise PipelineError("LLM 响应中没有 JSON 对象")
    last_error: json.JSONDecodeError | None = None
    while start >= 0:
        try:
            data, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError as exc:
            last_error = exc
            start = text.find("{", start + 1)
            continue
        if isinstance(data, dict):
            return data
        raise PipelineError("LLM 响应 JSON 不是对象")
    raise PipelineError(f"LLM 响应 JSON 解析失败: {last_error}")


def _compose_content(data: Mapping[str, Any], quality_score: int) -> str:
    """组装 Markdown 正文并校验最小长度。

    Args:
        data: LLM 返回的 JSON 对象。
        quality_score: 已规范化的质量评分。

    Returns:
        至少 200 字的 Markdown 正文。

    Raises:
        PipelineError: 正文为空或长度不足。
    """
    content = str(data.get("content") or "").strip()
    score_reason = " ".join(str(data.get("score_reason") or "").split())
    if f"{quality_score}/10" not in content:
        footer = f"## 质量评分\n\n{quality_score}/10"
        if score_reason:
            footer = f"{footer} — {score_reason}"
        content = f"{content}\n\n{footer}".strip()
    if len(content) < 200:
        raise PipelineError(f"正文不足 200 字，实际 {len(content)} 字")
    return content


def _build_analysis_messages(
    item: CollectedItem, vocabulary: set[str]
) -> list[dict[str, str]]:
    """构造单条内容的分析提示词。

    Args:
        item: 采集条目。
        vocabulary: 受控标签词表。

    Returns:
        OpenAI 风格消息列表。
    """
    tag_list = ", ".join(sorted(vocabulary))
    lines = [
        "请分析下面的技术内容，并只输出一个 JSON 对象，不要输出代码块。",
        "",
        "输出字段：",
        "- summary：中文摘要，不超过 100 字；",
        (
            "- content：Markdown 正文，含概述、2-3 个技术亮点、"
            "质量评分与理由，至少 200 字；"
        ),
        "- quality_score：1-10 的整数；",
        "- score_reason：一句基于事实的评分理由；",
        "- tags：1-5 个标签，只能从受控词表选择。",
        "",
        f"受控标签词表：{tag_list}",
        "",
        "待分析内容：",
        f"- 来源：{item.source}",
        f"- 标题：{item.title}",
        f"- URL：{item.source_url}",
    ]
    if item.author:
        lines.append(f"- 作者：{item.author}")
    if item.score is not None:
        lines.append(f"- 热度：{item.score}")
    if item.description:
        lines.append(f"- 简介：{item.description}")
    raw = item.raw or {}
    topics = raw.get("topics")
    if isinstance(topics, list) and topics:
        lines.append(f"- Topics：{', '.join(str(topic) for topic in topics[:10])}")
    language = raw.get("language")
    if isinstance(language, str) and language:
        lines.append(f"- 语言：{language}")
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _build_repair_message(error: str) -> dict[str, str]:
    """构造要求重新输出合法 JSON 的纠正提示。

    Args:
        error: 上一次解析或校验失败的原因。

    Returns:
        追加到对话末尾的 user 消息。
    """
    return {
        "role": "user",
        "content": (
            f"你上一次的输出无法使用（错误：{error}）。请重新输出分析结果："
            "只输出一个合法 JSON 对象，不要代码块与说明文字；"
            "字符串内的双引号必须转义，不要尾逗号，数字不要加引号。"
        ),
    }


def _analyze_one(
    item: CollectedItem,
    provider: LLMProvider,
    vocabulary: set[str],
    settings: PipelineSettings,
) -> AnalyzedItem | None:
    """分析单条内容，解析或校验失败时带纠正提示重试。

    每次重试会把上一次的模型输出与错误原因一并回传，要求重新生成；
    最多重试 :data:`_ANALYSIS_REPAIR_ATTEMPTS` 次。

    Args:
        item: 采集条目。
        provider: LLM 提供商。
        vocabulary: 受控标签词表。
        settings: 运行配置。

    Returns:
        分析成功的条目；LLM 调用失败或重试耗尽时返回 ``None``。
    """
    messages = _build_analysis_messages(item, vocabulary)
    for attempt in range(_ANALYSIS_REPAIR_ATTEMPTS + 1):
        try:
            response = chat_with_retry(
                provider,
                messages,
                temperature=settings.temperature,
                max_tokens=_ANALYSIS_MAX_TOKENS,
                max_retries=settings.max_retries,
            )
        except LLMError as exc:
            logger.error("分析失败，跳过 %s：%s", item.source_url, exc)
            return None
        try:
            data = _parse_analysis_response(response.content)
            summary = _normalize_summary(data.get("summary"))
            quality_score = _normalize_quality_score(
                data.get("quality_score", data.get("score"))
            )
            tag_text = " ".join(
                [item.title, item.description, json.dumps(item.raw, ensure_ascii=False)]
            )
            tags = _normalize_tags(data.get("tags"), tag_text, vocabulary)
            content = _compose_content(data, quality_score)
        except PipelineError as exc:
            if attempt < _ANALYSIS_REPAIR_ATTEMPTS:
                logger.warning(
                    "分析结果非法（%s），%s 第 %d/%d 次纠正重试",
                    exc,
                    item.source_url,
                    attempt + 1,
                    _ANALYSIS_REPAIR_ATTEMPTS,
                )
                messages = [
                    *messages,
                    {"role": "assistant", "content": response.content},
                    _build_repair_message(str(exc)),
                ]
                continue
            logger.error("分析结果非法，跳过 %s：%s", item.source_url, exc)
            return None
        return AnalyzedItem(
            item=item,
            summary=summary,
            content=content,
            tags=tuple(tags),
            quality_score=quality_score,
            model=response.model,
            analyzed_at=_now_iso(),
        )
    return None


def _analyze_items(
    items: Sequence[CollectedItem],
    provider: LLMProvider,
    vocabulary: set[str],
    settings: PipelineSettings,
) -> list[AnalyzedItem]:
    """逐条调用 LLM 完成摘要、评分与标签分析。

    Args:
        items: 采集条目。
        provider: LLM 提供商。
        vocabulary: 受控标签词表。
        settings: 运行配置。

    Returns:
        成功分析的条目；失败条目记录日志后跳过。
    """
    analyzed: list[AnalyzedItem] = []
    for index, item in enumerate(items, start=1):
        logger.info("分析 %d/%d：%s", index, len(items), item.title)
        result = _analyze_one(item, provider, vocabulary, settings)
        if result is not None:
            analyzed.append(result)
    logger.info("分析完成：%d/%d 条成功", len(analyzed), len(items))
    return analyzed


def _build_article(entry: AnalyzedItem) -> dict[str, Any]:
    """将分析条目转换为文章 schema 对象。

    Args:
        entry: 分析条目。

    Returns:
        符合 article schema 的文章字典。

    Raises:
        PipelineError: 来源没有对应的 ID 前缀。
    """
    item = entry.item
    prefix = _SOURCE_PREFIX.get(item.source)
    if prefix is None:
        raise PipelineError(f"未知来源: {item.source}")
    article: dict[str, Any] = {
        "id": f"{prefix}-{item.source_item_id}",
        "title": item.title,
        "source": item.source,
        "source_url": item.source_url,
        "summary": entry.summary,
        "content": entry.content,
        "tags": list(entry.tags),
        "status": "analyzed",
        "source_item_id": item.source_item_id,
        "collected_at": item.collected_at,
        "batch_date": _batch_date(),
        "analyzed_at": entry.analyzed_at,
        "model": entry.model,
        "prompt_version": _PROMPT_VERSION,
    }
    if item.author:
        article["author"] = item.author
    if item.score is not None:
        article["score"] = item.score
    return article


def _load_existing_ids() -> set[str]:
    """加载已有文章 ID 用于去重。

    Returns:
        现有文章 ID 集合。
    """
    existing: set[str] = set()
    if not _ARTICLES_DIR.exists():
        return existing
    for path in _ARTICLES_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("跳过无法解析的已有文章 %s：%s", path.name, exc)
            continue
        if isinstance(data, dict) and isinstance(data.get("id"), str):
            existing.add(data["id"])
    return existing


def _organize(
    analyzed: Sequence[AnalyzedItem], existing_ids: set[str]
) -> list[dict[str, Any]]:
    """去重、标准化并校验文章。

    Args:
        analyzed: 分析成功的条目。
        existing_ids: 已存在文章 ID。

    Returns:
        通过校验且未重复的文章列表。
    """
    articles: list[dict[str, Any]] = []
    seen = set(existing_ids)
    for entry in analyzed:
        try:
            article = _build_article(entry)
        except PipelineError as exc:
            logger.error("构建文章失败：%s", exc)
            continue
        article_id = str(article["id"])
        if article_id in seen:
            logger.info("跳过重复条目：%s", article_id)
            continue
        spam_reason = detect_spam(article)
        if spam_reason:
            article["status"] = "discarded"
            article["discard_reason"] = spam_reason
            logger.info("spam 拦截：%s（%s）", article_id, spam_reason)
        try:
            validate_article(article)
        except SchemaValidationError as exc:
            logger.error("文章校验失败 %s：%s", article_id, exc)
            continue
        seen.add(article_id)
        articles.append(article)
    logger.info("整理完成：%d 篇待保存", len(articles))
    return articles


def _write_article(path: Path, article: Mapping[str, Any]) -> None:
    """原子写入单个文章 JSON 文件。

    Args:
        path: 目标路径。
        article: 文章内容。

    Raises:
        OSError: 写入或替换失败。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(dict(article), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def _save_articles(articles: Sequence[Mapping[str, Any]]) -> int:
    """将文章保存到 ``knowledge/articles/<id>.json``。

    Args:
        articles: 待保存文章。

    Returns:
        实际保存数量。
    """
    saved = 0
    for article in articles:
        article_id = str(article.get("id", ""))
        if not article_id:
            logger.error("文章缺少 id，跳过")
            continue
        path = _ARTICLES_DIR / f"{article_id}.json"
        if path.exists():
            logger.info("文章已存在，跳过：%s", article_id)
            continue
        try:
            _write_article(path, article)
        except OSError as exc:
            logger.error("保存文章失败 %s：%s", article_id, exc)
            continue
        saved += 1
        logger.info("已保存文章：%s", path)
    return saved


def _write_run_log(record: Mapping[str, Any]) -> None:
    """将单次运行摘要追加到 ``logs/run_YYYYMMDD.jsonl``。

    每条记录一行 JSON，供 ``cat logs/run_<日期>.jsonl`` 快速查看当日运行。
    写入失败只记录警告，不影响流水线结果。

    Args:
        record: 运行摘要，序列化为 JSONL 单行。
    """
    path = _LOGS_DIR / f"run_{_today_compact()}.jsonl"
    try:
        _LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("运行日志写入失败：%s", exc)


def run_pipeline(
    sources: Sequence[str],
    limit: int,
    dry_run: bool,
    config: Mapping[str, Any],
    provider_name: str | None = None,
    no_publish: bool = False,
) -> int:
    """执行完整四步流水线。

    Args:
        sources: 启用的来源，可选 ``github`` / ``rss``。
        limit: 每个来源最多采集条数。
        dry_run: 是否只采集并展示，不写文件、不调用 LLM。
        config: ``config.toml`` 解析结果。
        provider_name: 指定 LLM 提供商（``deepseek`` / ``qwen`` / ``openai``）；
            为 ``None`` 时按环境变量决定。
        no_publish: 跳过发布/分发；为 ``True`` 时条目仅落盘为 ``analyzed``，
            不推送任何渠道。

    Returns:
        进程退出码：0 成功，1 失败。

    每次运行都会向 ``logs/run_YYYYMMDD.jsonl`` 追加一行运行摘要
    （run_id、各阶段计数、耗时与成本估算）。
    """
    settings = _build_settings(config)
    run_id = f"{datetime.now(_TZ).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
    collected_at = _now_iso()
    logger.info(
        "流水线启动 run_id=%s sources=%s limit=%d dry_run=%s provider=%s no_publish=%s",
        run_id,
        ",".join(sources),
        limit,
        dry_run,
        provider_name or "auto",
        no_publish,
    )
    started_at = time.monotonic()
    record: dict[str, Any] = {
        "run_id": run_id,
        "started_at": collected_at,
        "sources": list(sources),
        "limit": limit,
        "dry_run": dry_run,
        "no_publish": no_publish,
        "provider": provider_name or "auto",
    }

    def _finish(status: str, code: int, **extra: Any) -> int:
        """补全耗时与成本，写运行日志并返回退出码。

        Args:
            status: 运行结果状态，如 ``ok`` / ``dry_run`` / ``no_items``。
            code: 进程退出码。
            extra: 各阶段计数等附加字段。

        Returns:
            传入的退出码。
        """
        record.update(extra)
        record["status"] = status
        record["finished_at"] = _now_iso()
        record["duration_seconds"] = round(time.monotonic() - started_at, 1)
        record["estimated_cost_cny"] = round(tracker.estimated_cost(), 6)
        _write_run_log(record)
        return code

    provider: LLMProvider | None = None
    if not dry_run:
        try:
            provider = create_provider(provider_name)
        except LLMConfigurationError as exc:
            logger.error("无法创建 LLM 提供商：%s", exc)
            return _finish("provider_error", 1)
        record["provider"] = provider.name

    items: list[CollectedItem] = []
    with httpx.Client(
        timeout=_HTTP_TIMEOUT_SECONDS,
        follow_redirects=True,
        headers={"User-Agent": _USER_AGENT},
        verify=_client_verify(),
    ) as client:
        if "github" in sources:
            items.extend(_collect_github(client, limit, run_id, collected_at, settings))
        if "rss" in sources:
            items.extend(
                _collect_rss(client, limit, run_id, collected_at, settings.rss_feeds)
            )

    logger.info("采集完成：%d 条候选", len(items))
    if not items:
        logger.warning("没有采集到内容，流水线结束")
        return _finish("no_items", 0, collected=0)

    if dry_run:
        for item in items:
            logger.info(
                "[dry-run] %s %s score=%s %s",
                item.source,
                item.source_item_id,
                item.score,
                item.title,
            )
        logger.info("dry-run：跳过 raw 写入、LLM 分析与文章保存")
        return _finish("dry_run", 0, collected=len(items))

    try:
        _append_raw_items(items)
    except PipelineError as exc:
        logger.error("raw 落盘失败：%s", exc)
        return _finish("raw_error", 1, collected=len(items))

    assert provider is not None
    try:
        vocabulary = _load_tag_vocabulary()
    except PipelineError as exc:
        logger.error("加载标签词表失败：%s", exc)
        return _finish("vocab_error", 1, collected=len(items))

    analyzed = _analyze_items(items, provider, vocabulary, settings)
    articles = _organize(analyzed, _load_existing_ids())
    saved = _save_articles(articles)
    logger.info(
        "流水线完成：采集 %d，分析 %d，待保存 %d，已保存 %d",
        len(items),
        len(analyzed),
        len(articles),
        saved,
    )
    if no_publish:
        logger.info("--no-publish：本次仅落盘，未推送任何渠道（条目保持 analyzed）")
    tracker.report(provider.name if provider is not None else None)
    return _finish(
        "ok",
        0,
        collected=len(items),
        analyzed=len(analyzed),
        analyze_failed=len(items) - len(analyzed),
        saved=saved,
        saved_ids=[str(article.get("id", "")) for article in articles],
    )


def _parse_sources(value: str) -> list[str]:
    """解析逗号分隔的来源参数。

    Args:
        value: 形如 ``github,rss`` 的字符串。

    Returns:
        去重后的来源列表。

    Raises:
        argparse.ArgumentTypeError: 来源为空或包含未知值。
    """
    sources = [part.strip().lower() for part in value.split(",") if part.strip()]
    if not sources:
        raise argparse.ArgumentTypeError("至少需要一个来源")
    invalid = sorted(set(sources) - {"github", "rss"})
    if invalid:
        raise argparse.ArgumentTypeError(f"未知来源: {', '.join(invalid)}")
    return list(dict.fromkeys(sources))


def _positive_int(value: str) -> int:
    """解析正整数参数。

    Args:
        value: 命令行字符串。

    Returns:
        正整数。

    Raises:
        argparse.ArgumentTypeError: 非正整数。
    """
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是整数") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("必须是正整数")
    return number


def _configure_stdio() -> None:
    """将标准输出与错误输出切换为 UTF-8，避免 Windows 控制台乱码。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def _configure_logging(verbose: bool) -> None:
    """配置控制台日志。

    Args:
        verbose: 是否输出 DEBUG 日志。
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    Args:
        argv: 参数列表，默认取 ``sys.argv[1:]``。

    Returns:
        进程退出码：0 成功，1 失败。
    """
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="四步知识库自动化流水线：采集 → 分析 → 整理 → 保存。"
    )
    parser.add_argument(
        "--sources",
        type=_parse_sources,
        default=_parse_sources("github,rss"),
        help="采集来源，逗号分隔：github,rss（默认两者）",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=_DEFAULT_LIMIT,
        help=f"每个来源最多采集条数（默认 {_DEFAULT_LIMIT}）",
    )
    parser.add_argument(
        "--provider",
        choices=("deepseek", "qwen", "openai"),
        default=None,
        help="LLM 提供商（默认按 LLM_PROVIDER 环境变量，缺省 deepseek）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只采集并展示，不写文件、不调用 LLM",
    )
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="仅采集、分析、落盘，不发布/分发（条目保持 analyzed，不推送任何渠道）",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出 DEBUG 日志",
    )
    args = parser.parse_args(argv)
    _configure_logging(bool(args.verbose))

    try:
        config = _load_config()
        return run_pipeline(
            args.sources,
            args.limit,
            args.dry_run,
            config,
            args.provider,
            no_publish=bool(args.no_publish),
        )
    except PipelineError as exc:
        logger.error("流水线失败：%s", exc)
        return 1
    except Exception:
        logger.exception("流水线发生未预期错误")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
