"""知识条目 JSON 文件校验脚本。

支持单个文件、多个文件以及通配符（如 ``*.json``）输入。默认按 ``auto`` 模式
自动识别并校验两套契约：

- ``repo``：与 ``schema/article.schema.json`` 及 ``AGENTS.md`` 对齐，用于校验
  ``knowledge/articles/`` 下的真实知识条目（``id`` 为 ``gh-<数字>`` /
  ``hn-<数字>``，``status`` 为 analyzed/reviewed/published/discarded 等）。
- ``legacy``：通用简化契约（``id`` 为 ``{source}-{YYYYMMDD}-{NNN}``，
  ``status`` 为 draft/review/published/archived，``score`` 为 1-10 等）。

仅依赖标准库，可作为命令行钩子使用。

用法::

    python hooks/validate_json.py <json_file> [json_file2 ...]
    python hooks/validate_json.py "knowledge/articles/*.json"
    python hooks/validate_json.py --profile repo "knowledge/articles/*.json"

校验全部通过时退出码为 0，否则打印错误列表与汇总统计并返回 1。
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections.abc import Sequence
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

GLOB_CHARS = frozenset("*?[")
TAGS_FILE = Path(__file__).resolve().parents[1] / "knowledge" / "tags.yaml"


# ---------------------------------------------------------------------------
# legacy 契约：通用简化规则
# ---------------------------------------------------------------------------

LEGACY_REQUIRED_FIELDS: dict[str, type] = {
    "id": str,
    "title": str,
    "source_url": str,
    "summary": str,
    "tags": list,
    "status": str,
}

LEGACY_STATUSES: frozenset[str] = frozenset(
    {"draft", "review", "published", "archived"}
)

LEGACY_AUDIENCES: frozenset[str] = frozenset({"beginner", "intermediate", "advanced"})

LEGACY_ID_PATTERN = re.compile(
    r"^(?P<source>[a-z][a-z0-9_]*)-(?P<date>\d{8})-(?P<seq>\d{3})$"
)

MIN_LEGACY_SUMMARY_LENGTH = 20
MIN_LEGACY_TAGS = 1
MIN_LEGACY_SCORE = 1
MAX_LEGACY_SCORE = 10


# ---------------------------------------------------------------------------
# repo 契约：与 schema/article.schema.json + AGENTS.md 对齐
# ---------------------------------------------------------------------------

REPO_REQUIRED_FIELDS: dict[str, type] = {
    "id": str,
    "title": str,
    "source": str,
    "source_url": str,
    "summary": str,
    "tags": list,
    "status": str,
    "source_item_id": str,
    "collected_at": str,
}

REPO_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "title",
        "source",
        "source_url",
        "summary",
        "content",
        "tags",
        "status",
        "author",
        "score",
        "source_item_id",
        "collected_at",
        "batch_date",
        "last_seen_at",
        "analyzed_at",
        "reviewed_at",
        "published_at",
        "discard_reason",
        "model",
        "prompt_version",
        "channels",
        "deliveries",
    }
)

REPO_STATUSES: frozenset[str] = frozenset(
    {"analyzed", "reviewed", "published", "discarded"}
)
ANALYZED_STATUSES: frozenset[str] = frozenset({"analyzed", "reviewed", "published"})
REVIEWED_STATUSES: frozenset[str] = frozenset({"reviewed", "published"})

SOURCE_PREFIXES: dict[str, str] = {
    "github_trending": "gh",
    "hacker_news": "hn",
}

REPO_ID_PATTERN = re.compile(r"^(?P<prefix>hn|gh)-(?P<suffix>\d+)$")
SOURCE_ITEM_ID_PATTERN = re.compile(r"^\d+$")
TAG_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DATETIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CHANNELS: frozenset[str] = frozenset({"telegram", "feishu"})
DELIVERY_STATUSES: frozenset[str] = frozenset({"pending", "success", "failed"})
DELIVERY_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {"status", "message_id", "at", "error"}
)
TIMESTAMP_FIELDS: tuple[str, ...] = (
    "collected_at",
    "last_seen_at",
    "analyzed_at",
    "reviewed_at",
    "published_at",
)
REPO_TEXT_FIELDS: tuple[str, ...] = (
    "author",
    "model",
    "prompt_version",
    "discard_reason",
)
MAX_REPO_SUMMARY_LENGTH = 100
MIN_REPO_TAGS = 1
MAX_REPO_TAGS = 5
MIN_REPO_CONTENT_LENGTH = 200


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _is_valid_url(value: str) -> bool:
    """判断 URL 是否为合法的 ``http`` / ``https`` 地址。

    Args:
        value: 待检查的 URL 字符串。

    Returns:
        协议为 http/https、主机非空且不含空白字符时返回 ``True``。
    """
    if any(char.isspace() for char in value):
        return False
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _is_valid_datetime(value: str) -> bool:
    """判断字符串是否为带时区的 ISO 8601 日期时间。

    Args:
        value: 待检查的字符串。

    Returns:
        符合 ``YYYY-MM-DDTHH:MM:SS`` 且带时区时返回 ``True``。
    """
    if DATETIME_PATTERN.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


@lru_cache(maxsize=1)
def _load_tag_vocabulary() -> frozenset[str] | None:
    """读取 ``knowledge/tags.yaml`` 中的受控标签词表。

    为保持零第三方依赖，这里只解析顶层 ``tags:`` 下的 ``- item`` 列表或
    单行 ``tags: [a, b]`` 形式。

    Returns:
        标签集合；文件缺失、不可读或为空时返回 ``None``（跳过白名单校验）。
    """
    if not TAGS_FILE.exists():
        logger.warning("未找到标签词表 %s，跳过 tags 白名单校验", TAGS_FILE)
        return None
    try:
        text = TAGS_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("读取标签词表失败 %s: %s，跳过白名单校验", TAGS_FILE, exc)
        return None

    tags: set[str] = set()
    in_block = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("tags:"):
            rest = line.partition(":")[2].strip()
            in_block = not rest
            if rest.startswith("[") and rest.endswith("]"):
                tags.update(
                    item.strip().strip("\"'")
                    for item in rest[1:-1].split(",")
                    if item.strip()
                )
            continue
        if in_block and line.startswith("-"):
            item = line[1:].strip().strip("\"'")
            if item:
                tags.add(item)
    return frozenset(tags) if tags else None


def _append_required_errors(
    entry: dict[str, Any],
    required: dict[str, type],
    errors: list[str],
) -> None:
    """检查必填字段的存在性与类型。

    Args:
        entry: 知识条目。
        required: 字段名到期望类型的映射。
        errors: 错误信息收集列表，就地追加。
    """
    for field, expected_type in required.items():
        if field not in entry:
            errors.append(f"缺少必填字段: {field}")
        elif not isinstance(entry[field], expected_type):
            errors.append(
                f"字段 {field!r} 类型错误: 期望 {expected_type.__name__}，"
                f"实际 {type(entry[field]).__name__}"
            )


# ---------------------------------------------------------------------------
# legacy 校验
# ---------------------------------------------------------------------------


def _is_valid_legacy_id(value: str) -> bool:
    """判断 ``id`` 是否符合 ``{source}-{YYYYMMDD}-{NNN}`` 格式。

    Args:
        value: 待检查的 ``id`` 字符串。

    Returns:
        格式与日期均合法时返回 ``True``，否则返回 ``False``。
    """
    match = LEGACY_ID_PATTERN.fullmatch(value)
    if match is None:
        return False
    try:
        datetime.strptime(match.group("date"), "%Y%m%d")
    except ValueError:
        return False
    return True


def _validate_legacy_entry(entry: dict[str, Any], errors: list[str]) -> None:
    """按 legacy 简化契约校验条目。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    _append_required_errors(entry, LEGACY_REQUIRED_FIELDS, errors)

    entry_id = entry.get("id")
    if isinstance(entry_id, str) and not _is_valid_legacy_id(entry_id):
        errors.append(
            f"字段 'id' 格式非法: {entry_id!r}，"
            "期望 {source}-{YYYYMMDD}-{NNN}（如 github-20260317-001）"
        )

    status = entry.get("status")
    if isinstance(status, str) and status not in LEGACY_STATUSES:
        allowed = "/".join(sorted(LEGACY_STATUSES))
        errors.append(f"字段 'status' 取值非法: {status!r}，可选 {allowed}")

    source_url = entry.get("source_url")
    if isinstance(source_url, str) and not _is_valid_url(source_url):
        errors.append(f"字段 'source_url' 不是合法的 http(s) URL: {source_url!r}")

    summary = entry.get("summary")
    if isinstance(summary, str):
        length = len(summary.strip())
        if length < MIN_LEGACY_SUMMARY_LENGTH:
            errors.append(
                f"字段 'summary' 过短: 至少 {MIN_LEGACY_SUMMARY_LENGTH} 字，"
                f"实际 {length} 字"
            )

    tags = entry.get("tags")
    if isinstance(tags, list) and len(tags) < MIN_LEGACY_TAGS:
        errors.append(
            f"字段 'tags' 至少需要 {MIN_LEGACY_TAGS} 个标签，实际 {len(tags)} 个"
        )

    score = entry.get("score")
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            errors.append(
                f"字段 'score' 类型错误: 期望 {MIN_LEGACY_SCORE}-"
                f"{MAX_LEGACY_SCORE} 的数字，实际 {type(score).__name__}"
            )
        elif not MIN_LEGACY_SCORE <= score <= MAX_LEGACY_SCORE:
            errors.append(
                f"字段 'score' 超出范围 {MIN_LEGACY_SCORE}-{MAX_LEGACY_SCORE}: {score}"
            )

    audience = entry.get("audience")
    if audience is not None and audience not in LEGACY_AUDIENCES:
        allowed = "/".join(sorted(LEGACY_AUDIENCES))
        errors.append(f"字段 'audience' 取值非法: {audience!r}，可选 {allowed}")


# ---------------------------------------------------------------------------
# repo 校验
# ---------------------------------------------------------------------------


def _validate_repo_identity(entry: dict[str, Any], errors: list[str]) -> None:
    """校验 ``id`` / ``source`` / ``source_item_id`` 的一致性。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    entry_id = entry.get("id")
    source = entry.get("source")
    source_item_id = entry.get("source_item_id")

    if isinstance(entry_id, str):
        match = REPO_ID_PATTERN.fullmatch(entry_id)
        if match is None:
            errors.append(
                f"字段 'id' 格式非法: {entry_id!r}，"
                "仓库契约要求 (gh|hn)-<数字>（如 gh-979392131）"
            )
        else:
            expected_prefix = (
                SOURCE_PREFIXES.get(source) if isinstance(source, str) else None
            )
            if expected_prefix and match.group("prefix") != expected_prefix:
                errors.append(
                    f"id 前缀 {match.group('prefix')!r} 与 source "
                    f"{source!r} 不匹配，期望 {expected_prefix!r}"
                )
            if isinstance(source_item_id, str) and (
                source_item_id != match.group("suffix")
            ):
                errors.append(
                    f"id 后缀 {match.group('suffix')!r} 与 source_item_id "
                    f"{source_item_id!r} 不一致"
                )

    if isinstance(source, str) and source not in SOURCE_PREFIXES:
        allowed = "/".join(sorted(SOURCE_PREFIXES))
        errors.append(f"字段 'source' 取值非法: {source!r}，可选 {allowed}")

    if isinstance(source_item_id, str) and (
        SOURCE_ITEM_ID_PATTERN.fullmatch(source_item_id) is None
    ):
        errors.append(f"字段 'source_item_id' 必须为纯数字: {source_item_id!r}")


def _validate_repo_text_fields(entry: dict[str, Any], errors: list[str]) -> None:
    """校验标题、摘要、URL 与可选文本字段。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    title = entry.get("title")
    if isinstance(title, str) and not title.strip():
        errors.append("字段 'title' 不能为空")

    summary = entry.get("summary")
    if isinstance(summary, str):
        if not summary.strip():
            errors.append("字段 'summary' 不能为空")
        elif len(summary) > MAX_REPO_SUMMARY_LENGTH:
            errors.append(
                f"字段 'summary' 过长: 最多 {MAX_REPO_SUMMARY_LENGTH} 字，"
                f"实际 {len(summary)} 字"
            )

    source_url = entry.get("source_url")
    if isinstance(source_url, str) and not _is_valid_url(source_url):
        errors.append(f"字段 'source_url' 不是合法的 http(s) URL: {source_url!r}")

    content = entry.get("content")
    if isinstance(content, str):
        if len(content) < MIN_REPO_CONTENT_LENGTH:
            errors.append(
                f"字段 'content' 过短: 至少 {MIN_REPO_CONTENT_LENGTH} 字，"
                f"实际 {len(content)} 字"
            )
    elif "content" in entry:
        errors.append(
            f"字段 'content' 类型错误: 期望 str，实际 {type(content).__name__}"
        )

    for field in REPO_TEXT_FIELDS:
        value = entry.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            errors.append(
                f"字段 {field!r} 类型错误: 期望 str，实际 {type(value).__name__}"
            )
        elif not value.strip():
            errors.append(f"字段 {field!r} 不能为空")


def _validate_repo_tags(entry: dict[str, Any], errors: list[str]) -> None:
    """校验标签数量、格式、去重与受控词表。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    tags = entry.get("tags")
    if not isinstance(tags, list):
        return
    if not MIN_REPO_TAGS <= len(tags) <= MAX_REPO_TAGS:
        errors.append(
            f"字段 'tags' 数量须为 {MIN_REPO_TAGS}-{MAX_REPO_TAGS} 个，"
            f"实际 {len(tags)} 个"
        )

    string_tags: list[str] = []
    for index, tag in enumerate(tags):
        if not isinstance(tag, str):
            errors.append(
                f"字段 'tags[{index}]' 类型错误: 期望 str，实际 {type(tag).__name__}"
            )
            continue
        string_tags.append(tag)
        if TAG_PATTERN.fullmatch(tag) is None:
            errors.append(f"字段 'tags[{index}]' 不是小写 kebab-case: {tag!r}")

    if len(set(string_tags)) != len(string_tags):
        errors.append("字段 'tags' 存在重复标签")

    vocabulary = _load_tag_vocabulary()
    if vocabulary is not None:
        unknown = sorted(set(string_tags) - vocabulary)
        if unknown:
            errors.append(f"标签不在受控词表内: {unknown}")


def _validate_repo_timestamps(entry: dict[str, Any], errors: list[str]) -> None:
    """校验时间戳与批次日期字段的类型与格式。

    时间戳字段须为 ISO 8601 日期时间；``batch_date`` 为可选的批次归属
    日期（采集计划日），须为 ``YYYY-MM-DD``。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    for field in TIMESTAMP_FIELDS:
        value = entry.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            errors.append(
                f"字段 {field!r} 类型错误: 期望 str，实际 {type(value).__name__}"
            )
        elif not _is_valid_datetime(value):
            errors.append(f"字段 {field!r} 不是合法的 ISO 8601 时间: {value!r}")
    batch_value = entry.get("batch_date")
    if batch_value is not None and (
        not isinstance(batch_value, str) or DATE_PATTERN.fullmatch(batch_value) is None
    ):
        errors.append(
            f"字段 'batch_date' 不是合法的日期（YYYY-MM-DD）: {batch_value!r}"
        )


def _validate_repo_channels(
    entry: dict[str, Any], errors: list[str], status: str | None
) -> None:
    """校验分发渠道列表。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
        status: 条目状态，用于判断 published 的非空约束。
    """
    if "channels" not in entry:
        return
    channels = entry["channels"]
    if not isinstance(channels, list):
        errors.append(
            f"字段 'channels' 类型错误: 期望 list，实际 {type(channels).__name__}"
        )
        return
    if status == "published" and not channels:
        errors.append("published 条目的 'channels' 不能为空")

    seen: set[str] = set()
    for index, channel in enumerate(channels):
        if not isinstance(channel, str):
            errors.append(
                f"字段 'channels[{index}]' 类型错误: 期望 str，"
                f"实际 {type(channel).__name__}"
            )
            continue
        if channel not in CHANNELS:
            errors.append(f"字段 'channels[{index}]' 取值非法: {channel!r}")
        elif channel in seen:
            errors.append(f"字段 'channels' 存在重复渠道: {channel!r}")
        seen.add(channel)


def _validate_repo_deliveries(
    entry: dict[str, Any], errors: list[str], status: str | None
) -> None:
    """校验分发结果，并检查 published 条目的渠道成功约束。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
        status: 条目状态。
    """
    if "deliveries" not in entry:
        return
    deliveries = entry["deliveries"]
    if not isinstance(deliveries, dict):
        errors.append(
            f"字段 'deliveries' 类型错误: 期望 object，实际 {type(deliveries).__name__}"
        )
        return

    unknown_channels = sorted(set(deliveries) - CHANNELS)
    if unknown_channels:
        errors.append(f"字段 'deliveries' 含未知渠道: {unknown_channels}")

    for channel, delivery in deliveries.items():
        if not isinstance(delivery, dict):
            errors.append(
                f"字段 'deliveries.{channel}' 类型错误: 期望 object，"
                f"实际 {type(delivery).__name__}"
            )
            continue
        extra = sorted(set(delivery) - DELIVERY_ALLOWED_FIELDS)
        if extra:
            errors.append(f"字段 'deliveries.{channel}' 含未定义字段: {extra}")
        if "status" not in delivery:
            errors.append(f"字段 'deliveries.{channel}' 缺少 'status'")
        elif delivery["status"] not in DELIVERY_STATUSES:
            errors.append(
                f"字段 'deliveries.{channel}.status' 取值非法: {delivery['status']!r}"
            )
        for field in ("message_id", "error"):
            value = delivery.get(field)
            if value is not None and not isinstance(value, str):
                errors.append(f"字段 'deliveries.{channel}.{field}' 类型错误: 期望 str")
        at = delivery.get("at")
        if at is not None and (not isinstance(at, str) or not _is_valid_datetime(at)):
            errors.append(f"字段 'deliveries.{channel}.at' 不是合法的 ISO 8601 时间")

    if status == "published" and isinstance(entry.get("channels"), list):
        for channel in entry["channels"]:
            if not isinstance(channel, str):
                continue
            delivery = deliveries.get(channel)
            if not isinstance(delivery, dict) or delivery.get("status") != "success":
                errors.append(f"published 条目渠道 {channel!r} 的分发状态须为 success")


def _validate_repo_score(entry: dict[str, Any], errors: list[str]) -> None:
    """校验热度指标 ``score`` 为非负整数。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    score = entry.get("score")
    if score is None:
        return
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        errors.append(
            f"字段 'score' 类型错误: 期望非负整数，实际 {type(score).__name__}"
        )
    elif not float(score).is_integer():
        errors.append(f"字段 'score' 必须为整数: {score}")
    elif score < 0:
        errors.append(f"字段 'score' 不能为负数: {score}")


def _validate_repo_status_dependencies(
    entry: dict[str, Any], errors: list[str]
) -> None:
    """按状态机校验条件必填字段。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    status = entry.get("status")
    if not isinstance(status, str):
        return
    if status not in REPO_STATUSES:
        allowed = "/".join(sorted(REPO_STATUSES))
        errors.append(f"字段 'status' 取值非法: {status!r}，可选 {allowed}")
        return

    if status in ANALYZED_STATUSES:
        for field in ("content", "analyzed_at", "model", "prompt_version"):
            if field not in entry:
                errors.append(f"status={status!r} 时缺少必填字段: {field}")

    if status in REVIEWED_STATUSES and "reviewed_at" not in entry:
        errors.append(f"status={status!r} 时缺少必填字段: reviewed_at")

    if status == "published":
        for field in ("published_at", "channels", "deliveries"):
            if field not in entry:
                errors.append(f"status={status!r} 时缺少必填字段: {field}")

    if status == "discarded" and "discard_reason" not in entry:
        errors.append(f"status={status!r} 时缺少必填字段: discard_reason")


def _validate_repo_entry(entry: dict[str, Any], errors: list[str]) -> None:
    """按仓库数据契约校验条目。

    Args:
        entry: 知识条目。
        errors: 错误信息收集列表，就地追加。
    """
    _append_required_errors(entry, REPO_REQUIRED_FIELDS, errors)

    unknown_fields = sorted(set(entry) - REPO_ALLOWED_FIELDS)
    if unknown_fields:
        errors.append(f"存在未定义字段: {unknown_fields}")

    _validate_repo_identity(entry, errors)
    _validate_repo_text_fields(entry, errors)
    _validate_repo_tags(entry, errors)
    _validate_repo_timestamps(entry, errors)
    _validate_repo_score(entry, errors)
    _validate_repo_status_dependencies(entry, errors)

    status = entry.get("status")
    resolved_status = status if isinstance(status, str) else None
    _validate_repo_channels(entry, errors, resolved_status)
    _validate_repo_deliveries(entry, errors, resolved_status)


# ---------------------------------------------------------------------------
# 入口与文件处理
# ---------------------------------------------------------------------------


def _detect_profile(entry: dict[str, Any]) -> str:
    """根据字段特征自动识别条目使用哪套契约。

    Args:
        entry: 知识条目。

    Returns:
        ``repo`` 或 ``legacy``。
    """
    entry_id = entry.get("id")
    if isinstance(entry_id, str):
        if REPO_ID_PATTERN.fullmatch(entry_id):
            return "repo"
        if LEGACY_ID_PATTERN.fullmatch(entry_id):
            return "legacy"
    if entry.get("status") in REPO_STATUSES:
        return "repo"
    if {"source", "source_item_id", "collected_at"} & set(entry):
        return "repo"
    return "legacy"


def validate_entry(entry: Any, profile: str = "auto") -> tuple[str, list[str]]:
    """校验单个知识条目对象。

    Args:
        entry: JSON 解析后的对象。
        profile: ``auto`` / ``repo`` / ``legacy``。``auto`` 会按字段特征识别。

    Returns:
        ``(实际使用的契约, 错误信息列表)``，无错误时列表为空。
    """
    if not isinstance(entry, dict):
        return "unknown", [f"根节点必须是 JSON 对象，实际 {type(entry).__name__}"]

    resolved = _detect_profile(entry) if profile == "auto" else profile
    errors: list[str] = []
    if resolved == "repo":
        _validate_repo_entry(entry, errors)
    else:
        _validate_legacy_entry(entry, errors)
    return resolved, errors


def validate_file(path: Path, profile: str = "auto") -> tuple[str, list[str]]:
    """读取并校验单个 JSON 文件。

    Args:
        path: 目标文件路径。
        profile: ``auto`` / ``repo`` / ``legacy``。

    Returns:
        ``(实际使用的契约, 带文件名前缀的错误列表)``。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return "unknown", [f"{path}: 文件读取失败: {exc}"]

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return "unknown", [
            f"{path}: JSON 解析失败: 第 {exc.lineno} 行第 {exc.colno} 列: {exc.msg}"
        ]

    resolved, errors = validate_entry(data, profile)
    return resolved, [f"{path}: {message}" for message in errors]


def _collect_files(arguments: Sequence[str]) -> tuple[list[Path], list[str]]:
    """将命令行参数展开为待校验文件列表。

    Args:
        arguments: 命令行传入的文件路径或通配符模式。

    Returns:
        ``(文件列表, 输入错误列表)``。文件列表已去重并保持首次出现顺序。
    """
    files: list[Path] = []
    errors: list[str] = []

    for raw in arguments:
        path = Path(raw)
        if GLOB_CHARS.intersection(raw):
            matches = sorted(path.parent.glob(path.name))
            if matches:
                files.extend(matches)
            else:
                errors.append(f"未匹配到文件: {raw}")
        elif not path.exists():
            errors.append(f"文件不存在: {raw}")
        elif path.is_dir():
            errors.append(f"不是文件: {raw}")
        else:
            files.append(path)

    unique_files = list(dict.fromkeys(files))
    if not unique_files and not errors:
        errors.append("未提供任何文件")
    return unique_files, errors


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。

    Args:
        argv: 参数列表，默认取 ``sys.argv[1:]``。

    Returns:
        进程退出码：全部通过为 0，否则为 1。
    """
    parser = argparse.ArgumentParser(description="校验知识条目 JSON 文件。")
    parser.add_argument(
        "json_files",
        nargs="+",
        metavar="json_file",
        help="待校验的 JSON 文件，支持通配符（需加引号，如 '*.json'）",
    )
    parser.add_argument(
        "--profile",
        choices=["auto", "repo", "legacy"],
        default="auto",
        help="校验契约：auto 自动识别（默认）、repo 仓库契约、legacy 简化契约",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    files, input_errors = _collect_files(args.json_files)
    total_errors = 0
    passed = 0
    failed = 0
    profile_counts: dict[str, int] = {"repo": 0, "legacy": 0, "unknown": 0}

    for message in input_errors:
        logger.error("%s", message)
        total_errors += 1

    for path in files:
        resolved, errors = validate_file(path, args.profile)
        profile_counts[resolved] = profile_counts.get(resolved, 0) + 1
        if errors:
            failed += 1
            for message in errors:
                logger.error("%s", message)
            total_errors += len(errors)
        else:
            passed += 1

    logger.info(
        "汇总: 文件 %d（repo %d / legacy %d），通过 %d，失败 %d，错误 %d",
        len(files),
        profile_counts.get("repo", 0),
        profile_counts.get("legacy", 0),
        passed,
        failed,
        total_errors,
    )
    return 0 if total_errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
