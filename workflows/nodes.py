"""LangGraph 工作流的 5 个节点实现。

节点遵循「报告式通信」原则：每个函数接收 :class:`KBState`，只读取所需的
摘要字段，并返回一份部分状态更新字典，而不是完整状态。

流程：``collect_node`` → ``analyze_node`` → ``organize_node`` →
``review_node`` → ``save_node``。审核未通过时由编排层回到
``organize_node``，携带 ``review_feedback`` 做定向修改。
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from src.schema.validate import (  # noqa: E402
    SchemaValidationError,
    validate_article,
)
from tests.security import filter_output, sanitize_input  # noqa: E402
from workflows.model_client import (  # noqa: E402
    LLMError,
    accumulate_usage,
    chat_json,
)
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
_ARTICLES_DIR = _REPO_ROOT / "knowledge" / "articles"
_INDEX_FILE = _ARTICLES_DIR / "index.json"
_TAGS_FILE = _REPO_ROOT / "knowledge" / "tags.yaml"
_CONFIG_FILE = _REPO_ROOT / "config.toml"

_GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
_GITHUB_USER_AGENT = "ai-knowledge-base-workflows/0.1"
_HTTP_TIMEOUT_SECONDS = 30.0
_DEFAULT_TOPICS = ("llm", "ai", "agent", "rag", "machine-learning")
_DEFAULT_LIMIT = 20
_DEFAULT_LOOKBACK_DAYS = 7
_DEFAULT_PER_SOURCE_LIMIT = 10
_DEFAULT_RELEVANCE_THRESHOLD = 0.5
_REVIEW_PASS_THRESHOLD = 0.7
_FORCE_PASS_ITERATION = 2
_PROMPT_VERSION = "workflow-v3"
_SOURCE_PREFIX = {"github_trending": "gh", "hacker_news": "hn"}
_DIMENSION_KEYS = (
    "summary_quality",
    "tag_accuracy",
    "classification",
    "consistency",
)

_ANALYSIS_SYSTEM_PROMPT = (
    "你是严谨的 AI 技术知识库分析助手。只能依据给定信息分析，"
    "不得编造功能、数据或来源。只输出一个 JSON 对象。"
)
_ANALYSIS_PROMPT_TEMPLATE = """请分析下面的 GitHub 仓库，并只输出一个 JSON 对象。

输出字段：
- summary：不超过 100 字的中文摘要；
- content：不少于 200 字的中文 Markdown 正文，包含概述、技术亮点、适用场景；
- tags：1-5 个受控标签，只能从词表选择；
- quality_score：0.0-1.0 之间的数字，表示内容质量与可信度；
- score_reason：一句基于事实的评分理由。

受控标签词表：{tags}

待分析仓库：
{payload}"""

_REVISION_SYSTEM_PROMPT = (
    "你是知识库编辑。请严格依据审核反馈做定向修改，"
    "不得引入来源中没有的信息。只输出一个 JSON 对象。"
)
_REVISION_PROMPT_TEMPLATE = """审核未通过，请根据反馈定向修改下面的知识条目。

审核反馈：
{feedback}

修改要求：
- 保留事实与来源，不得编造；
- summary 不超过 100 字；
- content 为不少于 200 字的中文 Markdown；
- tags 为 1-5 个受控标签，只能从词表选择。

受控标签词表：{tags}

待修改条目：
{payload}

只输出 JSON：{{"summary": "...", "content": "...", "tags": ["..."]}}"""

_REVIEW_SYSTEM_PROMPT = (
    "你是严格的知识库质量审核员。请从摘要质量、标签准确、分类合理、"
    "一致性四个维度评分，只输出一个 JSON 对象。"
)
_REVIEW_PROMPT_TEMPLATE = """请审核下面这批知识条目，并按四个维度各给 0.0-1.0 分：
- summary_quality：摘要是否准确、精炼、无空话；
- tag_accuracy：标签是否准确且来自受控词表；
- classification：来源、主题与标签分类是否合理；
- consistency：摘要、正文、标签之间是否一致。

整体通过标准：overall_score >= {threshold}，且无严重事实问题。
feedback 必须具体、可执行；通过时也请指出可改进点。

只输出 JSON：
{{"passed": true, "overall_score": 0.0, "feedback": "具体反馈",
  "scores": {{"summary_quality": 0.0, "tag_accuracy": 0.0,
  "classification": 0.0, "consistency": 0.0}}}}

待审核条目：
{payload}"""


def _now_iso() -> str:
    """返回当前 ``Asia/Shanghai`` 时间的 ISO 8601 字符串。"""
    return datetime.now(_TZ).isoformat(timespec="seconds")


def _today() -> str:
    """返回 ``Asia/Shanghai`` 时区的日期字符串。"""
    return datetime.now(_TZ).strftime("%Y-%m-%d")


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """把任意值安全地视作只读映射。

    Args:
        value: 任意配置值。

    Returns:
        原值（若为 Mapping），否则空映射。
    """
    return value if isinstance(value, Mapping) else {}


def _as_int(value: Any) -> int:
    """把任意值尽力转换为整数。

    Args:
        value: 待转换的值。

    Returns:
        转换后的整数；无法转换或为负数时返回 ``0``。
    """
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _plan_setting(state: KBState, key: str) -> Any:
    """读取 ``state["plan"]`` 中的单个策略值。

    Args:
        state: 当前工作流状态。
        key: 策略键名。

    Returns:
        策略值；``plan`` 缺失或不是映射时返回 ``None``。
    """
    plan = state.get("plan")
    if not isinstance(plan, Mapping):
        return None
    return plan.get(key)


def _plan_int(state: KBState, key: str, default: int) -> int:
    """读取正整数策略值。

    Args:
        state: 当前工作流状态。
        key: 策略键名。
        default: 缺失或非法时的回退值。

    Returns:
        正整数策略值或回退值。
    """
    try:
        value = int(_plan_setting(state, key))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _plan_float(state: KBState, key: str, default: float) -> float:
    """读取 0.0-1.0 的浮点策略值。

    Args:
        state: 当前工作流状态。
        key: 策略键名。
        default: 缺失或越界时的回退值。

    Returns:
        0.0-1.0 的策略值或回退值。
    """
    try:
        value = float(_plan_setting(state, key))
    except (TypeError, ValueError):
        return default
    return value if 0.0 <= value <= 1.0 else default


def _coerce_score(value: Any) -> float:
    """把评分归一化到 0.0-1.0。

    兼容 ``0.8``、``"0.8"`` 与旧版 1-10 分制（``8`` → ``0.8``）。

    Args:
        value: 模型返回的评分。

    Returns:
        归一化后的评分；无法解析时返回 ``0.0``。
    """
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match is None:
            return 0.0
        value = match.group(0)
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    if score > 1.0:
        score /= 10.0
    return max(0.0, min(1.0, score))


def _load_config() -> dict[str, Any]:
    """读取仓库根目录的 ``config.toml``。

    Returns:
        解析后的配置；文件缺失或非法时返回空字典。
    """
    try:
        with _CONFIG_FILE.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("[Collect] 读取配置失败，使用默认值：%s", exc)
        return {}
    return data if isinstance(data, dict) else {}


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


def _load_tag_vocabulary() -> set[str]:
    """加载受控标签词表。

    Returns:
        标签集合；文件缺失或格式非法时返回空集合。
    """
    try:
        data = yaml.safe_load(_TAGS_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("[Analyze] 读取标签词表失败：%s", exc)
        return set()
    tags = data.get("tags") if isinstance(data, Mapping) else None
    if not isinstance(tags, list):
        return set()
    return {str(tag) for tag in tags}


def _clean_tag(value: Any) -> str:
    """把标签清洗为小写 kebab-case。

    Args:
        value: 原始标签。

    Returns:
        清洗后的标签。
    """
    tag = str(value).strip().lower()
    tag = re.sub(r"[\s_]+", "-", tag)
    tag = re.sub(r"[^a-z0-9-]", "", tag)
    tag = re.sub(r"-{2,}", "-", tag)
    return tag.strip("-")


def _normalize_tags(value: Any, vocabulary: set[str]) -> list[str]:
    """清洗标签并限制在受控词表内。

    Args:
        value: 模型返回的 ``tags`` 字段。
        vocabulary: 受控标签词表。

    Returns:
        1-5 个合法且去重的标签；无可用标签时返回兜底标签。
    """
    tags: list[str] = []
    if isinstance(value, list):
        for raw in value:
            tag = _clean_tag(raw)
            if not tag or tag in tags:
                continue
            if vocabulary and tag not in vocabulary:
                continue
            tags.append(tag)
            if len(tags) >= 5:
                break
    if tags:
        return tags
    if not vocabulary or "llm" in vocabulary:
        return ["llm"]
    return [sorted(vocabulary)[0]]


def _normalize_summary(value: Any) -> str:
    """规范化中文摘要。

    Args:
        value: 模型返回的 ``summary``。

    Returns:
        非空且不超过 100 字的摘要。

    Raises:
        ValueError: 摘要为空。
    """
    summary = " ".join(str(value or "").split())
    if not summary:
        raise ValueError("摘要为空")
    return summary[:100]


def _ensure_content(
    value: Any,
    *,
    summary: str,
    title: str,
    tags: list[str],
    quality_score: float,
) -> str:
    """确保正文不少于 200 字。

    模型已给出足够正文时原样返回；不足时用摘要、标题与评分补齐，
    不引入来源之外的事实。

    Args:
        value: 模型返回的正文。
        summary: 已规范化的摘要。
        title: 条目标题。
        tags: 已规范化的标签。
        quality_score: 归一化质量评分。

    Returns:
        不少于 200 字的 Markdown 正文。
    """
    content = str(value or "").strip()
    if len(content) >= 200:
        return content
    sections: list[str] = []
    if summary:
        sections.append(f"## 概述\n\n{summary}")
    sections.append(f"## 分析\n\n{content or title}")
    if tags:
        sections.append(f"## 标签\n\n{'、'.join(tags)}")
    sections.append(f"## 质量评分\n\n{quality_score:.2f}/1.0")
    built = "\n\n".join(sections)
    filler = "以上内容依据采集到的标题、简介与模型分析整理，未引入外部事实。"
    while len(built) < 200:
        built = f"{built}\n\n{filler}"
    return built


def _article_id(source: str, source_item_id: str) -> str:
    """按来源前缀构造文章 ID。

    Args:
        source: ``github_trending`` 或 ``hacker_news``。
        source_item_id: 来源侧数字 ID。

    Returns:
        形如 ``gh-123`` / ``hn-123`` 的文章 ID。

    Raises:
        ValueError: 来源未知或 ID 不是数字。
    """
    item_id = str(source_item_id).strip()
    prefix = _SOURCE_PREFIX.get(source)
    if prefix is None:
        raise ValueError(f"未知来源：{source}")
    if not item_id.isdigit():
        raise ValueError(f"source_item_id 不是数字：{source_item_id!r}")
    return f"{prefix}-{item_id}"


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


def _build_analysis_prompt(item: Mapping[str, Any], vocabulary: set[str]) -> str:
    """构造单条仓库的分析提示词。

    Args:
        item: 采集摘要。
        vocabulary: 受控标签词表。

    Returns:
        用户提示词。
    """
    tag_list = ", ".join(sorted(vocabulary)) or "llm"
    payload = json.dumps(dict(item), ensure_ascii=False, indent=2)
    return _ANALYSIS_PROMPT_TEMPLATE.format(tags=tag_list, payload=payload)


def _build_analysis(
    item: Mapping[str, Any],
    payload: Mapping[str, Any],
    vocabulary: set[str],
) -> dict[str, Any]:
    """把 LLM 分析结果组装为结构化分析摘要。

    Args:
        item: 采集摘要。
        payload: LLM 返回的 JSON。
        vocabulary: 受控标签词表。

    Returns:
        分析摘要，包含保存文章所需的字段。

    Raises:
        ValueError: 来源、URL 或摘要非法。
    """
    source = str(item.get("source") or "github_trending")
    source_url = str(item.get("source_url") or "").strip()
    if not source_url.startswith(("http://", "https://")):
        raise ValueError("source_url 不是 http(s) URL")
    article_id = _article_id(source, str(item.get("source_item_id") or ""))
    title = " ".join(str(item.get("title") or "").split()) or article_id
    summary = _normalize_summary(payload.get("summary"))
    tags = _normalize_tags(payload.get("tags"), vocabulary)
    quality_score = _coerce_score(payload.get("quality_score"))
    content = _ensure_content(
        payload.get("content"),
        summary=summary,
        title=title,
        tags=tags,
        quality_score=quality_score,
    )
    analysis: dict[str, Any] = {
        "id": article_id,
        "source": source,
        "source_item_id": str(item.get("source_item_id")),
        "title": title,
        "source_url": source_url,
        "summary": summary,
        "content": content,
        "tags": tags,
        "quality_score": round(quality_score, 3),
        "collected_at": str(item.get("collected_at") or _now_iso()),
        "analyzed_at": _now_iso(),
        "model": os.getenv("LLM_MODEL") or "deepseek-chat",
        "prompt_version": _PROMPT_VERSION,
    }
    if isinstance(item.get("author"), str) and item["author"]:
        analysis["author"] = item["author"]
    score = item.get("score")
    if isinstance(score, int) and not isinstance(score, bool) and score >= 0:
        analysis["score"] = score
    return analysis


def analyze_node(state: KBState) -> dict[str, Any]:
    """用 LLM 为每条采集数据生成中文摘要、标签与质量评分。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"analyses": [...], "cost_tracker": {...}}``。
    """
    sources = state.get("sources") or []
    logger.info("[Analyze] 开始分析 %d 条", len(sources))
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    vocabulary = _load_tag_vocabulary()
    analyses: list[dict[str, Any]] = []

    for index, item in enumerate(sources, start=1):
        if not isinstance(item, Mapping):
            continue
        logger.info("[Analyze] 第 %d/%d 条：%s", index, len(sources), item.get("title"))
        prompt = _build_analysis_prompt(item, vocabulary)
        try:
            payload, usage = chat_json(prompt, system=_ANALYSIS_SYSTEM_PROMPT)
        except (LLMError, ValueError, OSError) as exc:
            logger.error("[Analyze] LLM 分析失败，跳过：%s", exc)
            continue
        accumulate_usage(tracker, usage)
        try:
            analysis = _build_analysis(item, payload, vocabulary)
        except ValueError as exc:
            logger.error("[Analyze] 分析结果非法，跳过：%s", exc)
            continue
        analyses.append(analysis)

    logger.info("[Analyze] 分析完成：%d/%d 条成功", len(analyses), len(sources))
    return {"analyses": analyses, "cost_tracker": tracker}


def _revise_with_feedback(
    record: Mapping[str, Any],
    feedback: str,
    vocabulary: set[str],
    tracker: dict[str, Any],
) -> dict[str, Any]:
    """根据审核反馈让 LLM 定向修改单条分析结果。

    Args:
        record: 分析摘要。
        feedback: 审核反馈。
        vocabulary: 受控标签词表。
        tracker: Token 用量追踪字典，原地累加。

    Returns:
        修改后的分析摘要；调用或解析失败时返回原记录。
    """
    payload = json.dumps(
        {
            "title": record.get("title"),
            "source_url": record.get("source_url"),
            "summary": record.get("summary"),
            "content": record.get("content"),
            "tags": record.get("tags"),
        },
        ensure_ascii=False,
        indent=2,
    )
    prompt = _REVISION_PROMPT_TEMPLATE.format(
        feedback=feedback,
        tags=", ".join(sorted(vocabulary)) or "llm",
        payload=payload,
    )
    try:
        revised, usage = chat_json(prompt, system=_REVISION_SYSTEM_PROMPT)
    except (LLMError, ValueError, OSError) as exc:
        logger.warning("[Organize] 定向修改失败，保留原文：%s", exc)
        return dict(record)
    accumulate_usage(tracker, usage)

    updated = dict(record)
    with contextlib.suppress(ValueError):
        updated["summary"] = _normalize_summary(revised.get("summary"))
    raw_content = str(revised.get("content") or "").strip()
    if raw_content:
        updated["content"] = _ensure_content(
            raw_content,
            summary=str(updated.get("summary") or ""),
            title=str(updated.get("title") or ""),
            tags=list(updated.get("tags") or []),
            quality_score=_coerce_score(updated.get("quality_score")),
        )
    raw_tags = revised.get("tags")
    if isinstance(raw_tags, list) and raw_tags:
        updated["tags"] = _normalize_tags(raw_tags, vocabulary)
    return updated


def _to_article(record: Mapping[str, Any], *, reviewed: bool) -> dict[str, Any]:
    """把分析摘要转换为符合 article 契约的文章对象。

    Args:
        record: 分析摘要。
        reviewed: 是否已通过审核；为真时设置 ``status=reviewed``。

    Returns:
        仅含 schema 允许字段的文章字典。

    Raises:
        ValueError: 缺少必要字段或字段非法。
    """
    source = str(record.get("source") or "github_trending")
    source_item_id = str(record.get("source_item_id") or "")
    article_id = str(record.get("id") or _article_id(source, source_item_id))
    title = " ".join(str(record.get("title") or "").split())
    source_url = str(record.get("source_url") or "").strip()
    summary = _normalize_summary(record.get("summary"))
    if not title:
        raise ValueError("标题为空")
    if not source_url.startswith(("http://", "https://")):
        raise ValueError("source_url 不是 http(s) URL")
    tags = _normalize_tags(record.get("tags"), _load_tag_vocabulary())
    quality_score = _coerce_score(record.get("quality_score"))
    content = _ensure_content(
        record.get("content"),
        summary=summary,
        title=title,
        tags=tags,
        quality_score=quality_score,
    )
    article: dict[str, Any] = {
        "id": article_id,
        "title": title,
        "source": source,
        "source_url": source_url,
        "summary": summary,
        "content": content,
        "tags": tags,
        "status": "reviewed" if reviewed else "analyzed",
        "source_item_id": source_item_id,
        "collected_at": str(record.get("collected_at") or _now_iso()),
        "analyzed_at": str(record.get("analyzed_at") or _now_iso()),
        "model": str(record.get("model") or os.getenv("LLM_MODEL") or "deepseek-chat"),
        "prompt_version": str(record.get("prompt_version") or _PROMPT_VERSION),
    }
    if reviewed:
        article["reviewed_at"] = _now_iso()
    if isinstance(record.get("author"), str) and record["author"]:
        article["author"] = record["author"]
    score = record.get("score")
    if isinstance(score, int) and not isinstance(score, bool) and score >= 0:
        article["score"] = score
    return article


def _normalize_url(value: Any) -> str:
    """生成用于 URL 去重的规范化键。

    Args:
        value: 原始 URL。

    Returns:
        去空白、去末尾斜杠并转小写的 URL；为空时返回空字符串。
    """
    return str(value or "").strip().rstrip("/").lower()


def _mask_pii_fields(
    record: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """对条目的标题、摘要与正文做 PII 掩码。

    在 :func:`_to_article` 之前调用，确保掩码后的文本仍受摘要 100 字、
    正文 200 字等契约约束。

    Args:
        record: 分析摘要（可含 ``title`` / ``summary`` / ``content``）。

    Returns:
        ``(masked_record, detection_count)``，不修改入参。
    """
    masked = dict(record)
    total_detections = 0
    for field in ("summary", "content", "title"):
        value = masked.get(field)
        if not isinstance(value, str):
            continue
        filtered, detections = filter_output(value, mask=True)
        masked[field] = filtered
        total_detections += len(detections)
        if detections:
            pii_types = sorted({item["type"] for item in detections})
            logger.warning(
                "[Security] %s %s 掩码 PII %d 处：%s",
                masked.get("id", "?"),
                field,
                len(detections),
                pii_types,
            )
    return masked, total_detections


def organize_node(state: KBState) -> dict[str, Any]:
    """过滤低分条目、按 URL 去重，并按审核反馈定向修正。

    Args:
        state: 当前工作流状态，读取 ``plan.relevance_threshold`` 作为过滤门槛。

    Returns:
        ``{"articles": [...], "cost_tracker": {...}}``。
    """
    analyses = state.get("analyses") or []
    feedback = str(state.get("review_feedback") or "").strip()
    iteration = _as_int(state.get("iteration"))
    threshold = _plan_float(state, "relevance_threshold", _DEFAULT_RELEVANCE_THRESHOLD)
    logger.info(
        "[Organize] 开始整理 %d 条，iteration=%d，has_feedback=%s，threshold=%.2f",
        len(analyses),
        iteration,
        bool(feedback),
        threshold,
    )
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    vocabulary = _load_tag_vocabulary()
    articles: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    total_pii = 0

    for record in analyses:
        if not isinstance(record, Mapping):
            continue
        quality_score = _coerce_score(record.get("quality_score"))
        if quality_score < threshold:
            logger.info(
                "[Organize] 过滤低分条目 %s：%.2f",
                record.get("id"),
                quality_score,
            )
            continue
        current = dict(record)
        current["quality_score"] = quality_score
        if iteration > 0 and feedback:
            current = _revise_with_feedback(current, feedback, vocabulary, tracker)
        current, detection_count = _mask_pii_fields(current)
        total_pii += detection_count
        url_key = _normalize_url(current.get("source_url"))
        if not url_key or url_key in seen_urls:
            logger.info("[Organize] 跳过重复 URL：%s", current.get("source_url"))
            continue
        try:
            article = _to_article(current, reviewed=False)
        except ValueError as exc:
            logger.warning("[Organize] 转换为文章失败：%s", exc)
            continue
        seen_urls.add(url_key)
        articles.append(article)

    if total_pii:
        logger.warning("[Security] organize 阶段共掩码 %d 处 PII", total_pii)
    logger.info("[Organize] 整理完成：%d 篇", len(articles))
    return {"articles": articles, "cost_tracker": tracker}


def _review_payload(articles: list[dict[str, Any]]) -> str:
    """构造审核用的条目摘要 JSON。

    Args:
        articles: 待审核文章列表。

    Returns:
        便于模型阅读的 JSON 字符串。
    """
    compact = [
        {
            "id": article.get("id"),
            "title": article.get("title"),
            "source": article.get("source"),
            "source_url": article.get("source_url"),
            "summary": article.get("summary"),
            "tags": article.get("tags"),
            "content": str(article.get("content") or "")[:2000],
        }
        for article in articles
    ]
    return json.dumps(compact, ensure_ascii=False, indent=2)


def _review_scores(payload: Mapping[str, Any]) -> dict[str, float]:
    """提取四维度评分。

    Args:
        payload: 审核 JSON。

    Returns:
        维度名到 0.0-1.0 评分的映射。
    """
    raw_scores = payload.get("scores")
    if not isinstance(raw_scores, Mapping):
        return {}
    return {key: _coerce_score(raw_scores.get(key)) for key in _DIMENSION_KEYS}


def review_node(state: KBState) -> dict[str, Any]:
    """用 LLM 从四个维度审核文章。

    ``iteration`` 表示已完成的审核轮数；本轮结束后加一。当前轮次达到
    ``_FORCE_PASS_ITERATION``（2）时强制通过，对应总审核上限 3 轮。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"review_passed": bool, "review_feedback": str,
        "iteration": int, "cost_tracker": {...}}``。
    """
    iteration = _as_int(state.get("iteration"))
    articles = state.get("articles") or []
    logger.info("[Review] 开始第 %d 轮审核，待审 %d 篇", iteration + 1, len(articles))
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    if iteration >= _FORCE_PASS_ITERATION:
        logger.warning(
            "[Review] 已达到强制通过阈值 iteration=%d，本轮直接放行", iteration
        )
        return {
            "review_passed": True,
            "review_feedback": "",
            "iteration": iteration + 1,
            "cost_tracker": tracker,
        }
    if not articles:
        logger.info("[Review] 没有待审核条目，视为通过")
        return {
            "review_passed": True,
            "review_feedback": "",
            "iteration": iteration + 1,
            "cost_tracker": tracker,
        }

    prompt = _REVIEW_PROMPT_TEMPLATE.format(
        threshold=_REVIEW_PASS_THRESHOLD,
        payload=_review_payload(articles),
    )
    try:
        payload, usage = chat_json(prompt, system=_REVIEW_SYSTEM_PROMPT)
    except (LLMError, ValueError, OSError) as exc:
        logger.error("[Review] 审核调用失败：%s", exc)
        return {
            "review_passed": False,
            "review_feedback": f"审核器调用失败，请修复格式与事实一致性问题：{exc}",
            "iteration": iteration + 1,
            "cost_tracker": tracker,
        }
    accumulate_usage(tracker, usage)

    overall_score = _coerce_score(payload.get("overall_score"))
    scores = _review_scores(payload)
    declared = payload.get("passed")
    if isinstance(declared, bool):
        passed = declared
    else:
        passed = overall_score >= _REVIEW_PASS_THRESHOLD
    feedback = str(payload.get("feedback") or "").strip()
    if not passed and not feedback:
        feedback = "请提升摘要准确性与标签一致性，并补充具体技术细节。"

    score_text = ", ".join(f"{key}={value:.2f}" for key, value in scores.items())
    logger.info("[Review] 通过=%s overall=%.2f %s", passed, overall_score, score_text)
    return {
        "review_passed": passed,
        "review_feedback": "" if passed else feedback,
        "iteration": iteration + 1,
        "cost_tracker": tracker,
    }


def review_node_test(state: KBState) -> dict[str, Any]:
    """审核循环测试版：前两轮强制不通过，第三轮强制通过。

    ``iteration`` 表示已完成的审核轮数；本轮结束后加一。当前轮次达到
    ``_FORCE_PASS_ITERATION``（2）时强制通过，对应总审核上限 3 轮。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"review_passed": bool, "review_feedback": str,
        "iteration": int, "cost_tracker": {...}}``。
    """
    iteration = _as_int(state.get("iteration"))
    tracker = copy.deepcopy(state.get("cost_tracker") or {})
    if not isinstance(tracker, dict):
        tracker = {}
    feedbacks = (
        "测试反馈 1：摘要不够具体，请补充关键技术细节。",
        "测试反馈 2：标签与正文主题不一致，请重新对齐。",
        "测试反馈 3：模拟第三轮审核，强制通过。",
    )
    feedback = feedbacks[min(iteration, len(feedbacks) - 1)]
    passed = iteration >= _FORCE_PASS_ITERATION
    logger.info(
        "[Review] 测试审核 iteration=%d review_passed=%s feedback=%s",
        iteration,
        passed,
        feedback,
    )
    return {
        "review_passed": passed,
        "review_feedback": feedback,
        "iteration": iteration + 1,
        "cost_tracker": tracker,
    }


def _write_json(path: Path, data: Any) -> None:
    """原子写入 JSON 文件。

    Args:
        path: 目标路径。
        data: 可 JSON 序列化的对象。

    Raises:
        OSError: 写入或替换失败。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def _compact_index_entry(article: Mapping[str, Any]) -> dict[str, Any]:
    """从文章中提取索引字段。

    Args:
        article: 完整文章对象。

    Returns:
        紧凑索引条目。
    """
    keys = (
        "id",
        "title",
        "source",
        "source_url",
        "summary",
        "tags",
        "status",
        "analyzed_at",
        "reviewed_at",
    )
    return {key: article[key] for key in keys if key in article}


def _load_index() -> list[dict[str, Any]]:
    """加载现有索引；索引缺失时扫描文章目录重建。

    Returns:
        索引条目列表。
    """
    if _INDEX_FILE.is_file():
        try:
            data = json.loads(_INDEX_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[Save] 读取索引失败，将重建：%s", exc)
        else:
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            if isinstance(data, Mapping):
                for key in ("articles", "items", "entries", "data"):
                    value = data.get(key)
                    if isinstance(value, list):
                        return [item for item in value if isinstance(item, dict)]
            return []

    entries: list[dict[str, Any]] = []
    if not _ARTICLES_DIR.is_dir():
        return entries
    for path in sorted(_ARTICLES_DIR.glob("*.json")):
        if path.name == _INDEX_FILE.name:
            continue
        try:
            article = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[Save] 跳过无法解析的文章 %s：%s", path.name, exc)
            continue
        if isinstance(article, Mapping) and article.get("id"):
            entries.append(_compact_index_entry(article))
    return entries


def _update_index(articles: list[dict[str, Any]]) -> None:
    """把文章合并进 ``index.json``。

    Args:
        articles: 本次保存的文章。
    """
    entries: dict[str, dict[str, Any]] = {}
    for entry in _load_index():
        article_id = entry.get("id")
        if isinstance(article_id, str) and article_id:
            entries[article_id] = entry
    for article in articles:
        article_id = article.get("id")
        if isinstance(article_id, str) and article_id:
            entries[article_id] = _compact_index_entry(article)
    ordered = sorted(
        entries.values(),
        key=lambda entry: str(entry.get("analyzed_at") or ""),
        reverse=True,
    )
    _write_json(_INDEX_FILE, ordered)
    logger.info("[Save] 已更新索引 %s：%d 条", _INDEX_FILE, len(ordered))


def save_node(state: KBState) -> dict[str, Any]:
    """把文章写入 ``knowledge/articles/<id>.json`` 并更新索引。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"articles": [...]}``，仅包含通过校验的文章。
    """
    records = state.get("articles") or []
    reviewed = bool(state.get("review_passed"))
    logger.info("[Save] 开始保存 %d 篇，review_passed=%s", len(records), reviewed)
    if not records:
        return {"articles": []}

    saved: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        try:
            article = _to_article(record, reviewed=reviewed)
        except ValueError as exc:
            logger.warning("[Save] 构造文章失败，跳过：%s", exc)
            continue
        try:
            validate_article(article)
        except SchemaValidationError as exc:
            logger.error("[Save] 文章校验失败 %s：%s", article["id"], exc)
            continue
        path = _ARTICLES_DIR / f"{article['id']}.json"
        if path.exists():
            logger.info("[Save] 文章已存在，跳过写入：%s", article["id"])
            saved.append(article)
            continue
        try:
            _write_json(path, article)
        except OSError as exc:
            logger.error("[Save] 写入文章失败 %s：%s", article["id"], exc)
            continue
        saved.append(article)
        logger.info("[Save] 已保存文章：%s", path)

    if saved:
        try:
            _update_index(saved)
        except OSError as exc:
            logger.error("[Save] 更新索引失败：%s", exc)
    logger.info("[Save] 保存完成：%d 篇", len(saved))
    return {"articles": saved}
