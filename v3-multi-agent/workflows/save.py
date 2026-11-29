"""Save 节点：把通过校验的文章落盘为 ``knowledge/articles/<id>.json``。

同时维护 ``index.json`` 紧凑索引；已存在的文章跳过写入，只更新索引。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from src.schema.validate import (  # noqa: E402
    SchemaValidationError,
    validate_article,
)
from workflows.common import (  # noqa: E402
    _ARTICLES_DIR,
    _INDEX_FILE,
)
from workflows.organizer import _to_article  # noqa: E402
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)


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


__all__ = ["save_node"]
