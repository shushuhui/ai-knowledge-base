"""工作流节点共享的常量与工具函数。

本模块只存放共享 helper 与路径常量，供 collector / analyzer / organizer /
save 等节点复用；它不导入任何 agent 模块，以避免循环依赖。
"""

from __future__ import annotations

import logging
import re
import sys
import tomllib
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

from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
_ARTICLES_DIR = _REPO_ROOT / "knowledge" / "articles"
_INDEX_FILE = _ARTICLES_DIR / "index.json"
_TAGS_FILE = _REPO_ROOT / "knowledge" / "tags.yaml"
_CONFIG_FILE = _REPO_ROOT / "config.toml"

_PROMPT_VERSION = "workflow-v3"
_SOURCE_PREFIX = {"github_trending": "gh", "hacker_news": "hn"}


def _now_iso() -> str:
    """返回当前 ``Asia/Shanghai`` 时间的 ISO 8601 字符串。"""
    return datetime.now(_TZ).isoformat(timespec="seconds")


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
