"""Collector 节点：采集数量由 ``state["plan"]["per_source_limit"]`` 控制。

从 GitHub Search API 拉取近期 AI 相关仓库，做输入清洗与注入检测后，
把精简的仓库摘要写入 ``state["sources"]``。默认每源 10 条。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

try:
    # 本机 Windows：hosts 可能把 GitHub 域名指向本地加速器（如 Steam++），
    # 其 TLS 根证书只装在 Windows 证书库、不在 certifi。truststore 让
    # urllib 改用系统证书库，避免 GitHub 采集报 CERTIFICATE_VERIFY_FAILED。
    import truststore
except ImportError:  # 可选依赖：未安装时保持 Python 默认 CA 行为
    pass
else:
    truststore.inject_into_ssl()

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from tests.security import sanitize_input  # noqa: E402
from workflows.common import (  # noqa: E402
    _TZ,
    _as_int,
    _as_mapping,
    _load_config,
    _now_iso,
    _plan_int,
)
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
_GITHUB_USER_AGENT = "ai-knowledge-base-workflows/0.1"
_HTTP_TIMEOUT_SECONDS = 30.0
_DEFAULT_TOPICS = ("llm", "ai", "agent", "rag", "machine-learning")
_DEFAULT_LIMIT = 20
_DEFAULT_LOOKBACK_DAYS = 7
_DEFAULT_PER_SOURCE_LIMIT = 10


def _collect_settings() -> tuple[tuple[str, ...], int, int]:
    """读取采集阶段的 topic、条数与回看天数。

    Returns:
        ``(topics, limit, lookback_days)``。
    """
    config = _load_config()
    pipeline_cfg = _as_mapping(config.get("pipeline"))
    collect_cfg = _as_mapping(config.get("collect"))
    github_cfg = _as_mapping(collect_cfg.get("github_trending"))

    topics_raw = github_cfg.get("topics", _DEFAULT_TOPICS)
    topics = (
        tuple(str(topic) for topic in topics_raw)
        if isinstance(topics_raw, list) and topics_raw
        else _DEFAULT_TOPICS
    )
    limit = _as_int(pipeline_cfg.get("items_per_source", _DEFAULT_LIMIT))
    if not limit:
        limit = _DEFAULT_LIMIT
    limit = min(limit, 100)
    lookback = _as_int(github_cfg.get("lookback_days", _DEFAULT_LOOKBACK_DAYS))
    if not lookback:
        lookback = _DEFAULT_LOOKBACK_DAYS
    return topics, limit, lookback


def _github_headers() -> dict[str, str]:
    """构造 GitHub Search API 请求头。

    Returns:
        请求头字典；``GITHUB_TOKEN`` 存在时附带认证。
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": _GITHUB_USER_AGENT,
    }
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _github_search_entries(
    topic: str,
    per_page: int,
    since: str,
    headers: Mapping[str, str],
) -> list[Any]:
    """调用 GitHub Search API 搜索指定 topic。

    Args:
        topic: GitHub topic。
        per_page: 单页条数。
        since: 仓库创建时间下限，``YYYY-MM-DD``。
        headers: 请求头。

    Returns:
        原始 ``items`` 列表。

    Raises:
        urllib.error.URLError: 网络错误。
        ValueError: 响应不是合法 JSON 或缺少 ``items``。
    """
    query = f"topic:{topic} created:>{since}"
    params = urllib.parse.urlencode(
        {"q": query, "sort": "stars", "order": "desc", "per_page": per_page}
    )
    request = urllib.request.Request(
        f"{_GITHUB_SEARCH_URL}?{params}", headers=dict(headers)
    )
    with urllib.request.urlopen(  # noqa: S310 - 固定为 https URL
        request, timeout=_HTTP_TIMEOUT_SECONDS
    ) as response:
        payload = json.loads(response.read().decode("utf-8"))
    items = payload.get("items") if isinstance(payload, Mapping) else None
    if not isinstance(items, list):
        raise ValueError("GitHub 响应缺少 items 列表")
    return items


def _github_candidate(entry: Any, collected_at: str) -> dict[str, Any] | None:
    """把 GitHub 仓库条目转换为报告式采集摘要。

    Args:
        entry: GitHub API 返回的单个仓库对象。
        collected_at: 采集时间。

    Returns:
        结构化摘要；关键字段缺失或非法时返回 ``None``。
    """
    if not isinstance(entry, Mapping):
        return None
    repo_id = entry.get("id")
    full_name = entry.get("full_name")
    html_url = entry.get("html_url")
    if (
        isinstance(repo_id, bool)
        or not isinstance(repo_id, int)
        or not isinstance(full_name, str)
        or not isinstance(html_url, str)
        or not html_url.startswith("https://")
    ):
        return None
    description = " ".join(str(entry.get("description") or "").split())
    title = f"{full_name} — {description}" if description else full_name
    owner = entry.get("owner")
    author = (
        owner.get("login")
        if isinstance(owner, Mapping) and isinstance(owner.get("login"), str)
        else None
    )
    topics_raw = entry.get("topics")
    topics = (
        [str(topic) for topic in topics_raw if isinstance(topic, str)]
        if isinstance(topics_raw, list)
        else []
    )
    candidate: dict[str, Any] = {
        "source": "github_trending",
        "source_item_id": str(repo_id),
        "title": title,
        "source_url": html_url,
        "description": description,
        "score": _as_int(entry.get("stargazers_count")),
        "topics": topics,
        "language": entry.get("language"),
        "collected_at": collected_at,
    }
    if author:
        candidate["author"] = author
    return candidate


def _sanitize_sources(
    sources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """对采集结果的文本字段做输入清洗与注入检测。

    只清洗 ``title`` 与 ``description``；命中注入仅记录告警，不丢弃数据，
    由下游分析阶段继续处理。

    Args:
        sources: 采集摘要列表。

    Returns:
        ``(cleaned_sources, total_warnings)``，清洗不修改入参对象。
    """
    cleaned_sources: list[dict[str, Any]] = []
    total_warnings = 0
    for source in sources:
        item = dict(source)
        for field in ("title", "description"):
            value = item.get(field)
            if not isinstance(value, str):
                continue
            cleaned, warnings = sanitize_input(value)
            item[field] = cleaned
            total_warnings += len(warnings)
            if warnings:
                logger.warning(
                    "[Security] %s %s 检出可疑输入：%s",
                    item.get("source_url", "?"),
                    field,
                    warnings,
                )
        cleaned_sources.append(item)
    return cleaned_sources, total_warnings


def collect_node(state: KBState) -> dict[str, Any]:
    """采集 GitHub 上近期的 AI 相关仓库。

    Args:
        state: 当前工作流状态，读取 ``plan.per_source_limit`` 覆盖采集上限。

    Returns:
        ``{"sources": [...]}``，每个元素是精简的仓库摘要，不含完整 API 响应。
    """
    logger.info("[Collect] 开始采集，已有 sources=%d", len(state.get("sources") or []))
    topics, _, lookback = _collect_settings()
    limit = min(_plan_int(state, "per_source_limit", _DEFAULT_PER_SOURCE_LIMIT), 100)
    logger.info("[Collect] 策略 per_source_limit=%d", limit)
    cutoff = datetime.now(_TZ) - timedelta(days=lookback)
    since = cutoff.strftime("%Y-%m-%d")
    headers = _github_headers()
    collected_at = _now_iso()
    candidates: dict[str, dict[str, Any]] = {}

    for index, topic in enumerate(topics):
        try:
            entries = _github_search_entries(topic, limit, since, headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                logger.warning("[Collect] GitHub API 限流，停止后续采集")
                break
            logger.warning("[Collect] topic=%s 返回 HTTP %s", topic, exc.code)
            continue
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.warning("[Collect] topic=%s 请求失败：%s", topic, exc)
            continue

        for entry in entries:
            candidate = _github_candidate(entry, collected_at)
            if candidate is not None:
                candidates[candidate["source_item_id"]] = candidate
        if index < len(topics) - 1:
            time.sleep(0.2)

    ordered = sorted(
        candidates.values(),
        key=lambda item: (-_as_int(item.get("score")), str(item["source_item_id"])),
    )[:limit]
    cleaned, total_warnings = _sanitize_sources(ordered)
    if total_warnings:
        logger.warning("[Security] collect 阶段共发现 %d 处可疑输入", total_warnings)
    logger.info("[Collect] 采集完成：%d 条", len(cleaned))
    return {"sources": cleaned}


__all__ = ["collect_node"]
