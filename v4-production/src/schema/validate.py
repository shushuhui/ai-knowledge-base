"""知识条目与原始记录的 Schema 校验工具。

同时校验 JSON Schema 与跨字段业务规则（``id``/``source``/``source_item_id``
一致性、受控标签词表、``published`` 渠道分发完整性）。既可作为库函数调用，
也可通过 ``python -m src.schema.validate <path> [--kind ...]`` 对文件或目录
批量校验。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA_DIR = _REPO_ROOT / "schema"
_TAGS_FILE = _REPO_ROOT / "knowledge" / "tags.yaml"

_ARTICLE_SCHEMA = "article.schema.json"
_RAW_SCHEMA = "raw.schema.json"

# 派生目录页（workflows/save.py 维护、formatter/router/bot 消费），
# 顶层是紧凑索引数组而非知识条目，目录扫描时跳过。
_DERIVED_INDEX_NAME = "index.json"

_ID_PREFIX_BY_SOURCE: dict[str, str] = {
    "hacker_news": "hn",
    "github_trending": "gh",
}


class SchemaValidationError(ValueError):
    """数据不满足 Schema 或业务规则时抛出。"""


def _load_json(path: Path) -> Any:
    """读取并解析 JSON 文件。

    Args:
        path: JSON 文件路径。

    Returns:
        解析后的 Python 对象。

    Raises:
        SchemaValidationError: 文件缺失或 JSON 非法。
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SchemaValidationError(f"文件不存在: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SchemaValidationError(f"JSON 解析失败: {path}: {exc}") from exc


def _build_validator(schema_name: str) -> Draft202012Validator:
    """按名称加载 Schema 并构造校验器。

    Args:
        schema_name: Schema 文件名，如 ``article.schema.json``。

    Returns:
        已挂载格式检查器的校验器实例。
    """
    schema = _load_json(_SCHEMA_DIR / schema_name)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _load_tag_vocabulary() -> set[str] | None:
    """加载受控标签词表。

    Returns:
        词表集合；词表文件不存在时返回 ``None``（跳过词表校验）。
    """
    if not _TAGS_FILE.exists():
        logger.warning("未找到标签词表 %s，跳过 tags 白名单校验", _TAGS_FILE)
        return None
    data = yaml.safe_load(_TAGS_FILE.read_text(encoding="utf-8")) or {}
    tags = data.get("tags", [])
    return {str(tag) for tag in tags}


def _schema_errors(
    validator: Draft202012Validator, instance: Mapping[str, Any]
) -> list[str]:
    """收集 Schema 层校验错误信息。

    Args:
        validator: 目标校验器。
        instance: 待校验对象。

    Returns:
        可读的错误信息列表，无错误时为空列表。
    """
    messages: list[str] = []
    for error in validator.iter_errors(instance):
        location = "/".join(str(part) for part in error.absolute_path) or "<root>"
        messages.append(f"{location}: {error.message}")
    return messages


def _business_errors(entry: Mapping[str, Any]) -> list[str]:
    """检查 JSON Schema 无法表达的跨字段业务规则。

    Args:
        entry: 知识条目。

    Returns:
        可读的错误信息列表。
    """
    messages: list[str] = []
    entry_id = str(entry.get("id", ""))
    source = str(entry.get("source", ""))
    source_item_id = str(entry.get("source_item_id", ""))

    if "-" in entry_id:
        prefix, _, suffix = entry_id.partition("-")
        expected_prefix = _ID_PREFIX_BY_SOURCE.get(source)
        if expected_prefix and prefix != expected_prefix:
            messages.append(
                f"id 前缀 {prefix!r} 与 source {source!r} 不匹配，"
                f"期望 {expected_prefix!r}"
            )
        if suffix != source_item_id:
            messages.append(
                f"id 后缀 {suffix!r} 与 source_item_id {source_item_id!r} 不一致"
            )

    vocabulary = _load_tag_vocabulary()
    if vocabulary is not None:
        unknown = sorted({str(tag) for tag in entry.get("tags", [])} - vocabulary)
        if unknown:
            messages.append(f"标签不在受控词表内: {unknown}")

    if entry.get("status") == "published":
        channels = [str(ch) for ch in entry.get("channels", [])]
        deliveries = entry.get("deliveries", {}) or {}
        for channel in channels:
            delivery = (
                deliveries.get(channel) if isinstance(deliveries, Mapping) else None
            )
            status = delivery.get("status") if isinstance(delivery, Mapping) else None
            if status != "success":
                messages.append(
                    f"published 条目渠道 {channel!r} 的分发状态须为 success，"
                    f"实际 {status!r}"
                )
    return messages


def validate_article(entry: Mapping[str, Any]) -> None:
    """校验单个知识条目。

    Args:
        entry: 待校验的知识条目。

    Raises:
        SchemaValidationError: 存在 Schema 或业务规则错误。
    """
    if not isinstance(entry, Mapping):
        raise SchemaValidationError(
            f"知识条目必须是 JSON 对象，实际 {type(entry).__name__}"
        )
    errors = _schema_errors(_build_validator(_ARTICLE_SCHEMA), entry)
    errors.extend(_business_errors(entry))
    if errors:
        raise SchemaValidationError("知识条目校验失败:\n- " + "\n- ".join(errors))


def validate_raw_record(record: Mapping[str, Any]) -> None:
    """校验单条原始采集记录。

    Args:
        record: 待校验的原始记录（JSONL 中一行解析结果）。

    Raises:
        SchemaValidationError: 存在 Schema 错误。
    """
    errors = _schema_errors(_build_validator(_RAW_SCHEMA), record)
    if errors:
        raise SchemaValidationError("原始记录校验失败:\n- " + "\n- ".join(errors))


def _iter_files(path: Path, kind: str) -> Iterable[Path]:
    """按校验类型枚举目标文件。

    Args:
        path: 文件或目录路径。
        kind: ``article`` / ``raw`` / ``auto``。

    Yields:
        匹配的文件路径。
    """
    if path.is_file():
        yield path
        return

    if kind in ("article", "auto"):
        yield from sorted(
            item for item in path.glob("*.json") if item.name != _DERIVED_INDEX_NAME
        )
    if kind in ("raw", "auto"):
        yield from sorted(path.glob("*.jsonl"))


def _validate_file(file_path: Path, kind: str) -> list[str]:
    """校验单个文件，返回错误信息列表。

    Args:
        file_path: 文件路径。
        kind: 校验类型。

    Returns:
        该文件的错误信息列表。
    """
    resolved_kind = "raw" if file_path.suffix == ".jsonl" else "article"
    if kind != "auto":
        resolved_kind = kind

    failures: list[str] = []
    try:
        if resolved_kind == "raw":
            for line_no, line in enumerate(
                file_path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    failures.append(f"{file_path}:{line_no}: JSON 解析失败: {exc}")
                    continue
                validate_raw_record(record)
        else:
            validate_article(_load_json(file_path))
    except SchemaValidationError as exc:
        failures.append(f"{file_path}: {exc}")
    return failures


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    Args:
        argv: 参数列表，默认取 ``sys.argv[1:]``。

    Returns:
        进程退出码：全部通过为 0，否则为 1。
    """
    parser = argparse.ArgumentParser(description="校验知识条目 / 原始记录 JSON。")
    parser.add_argument("path", type=Path, help="目标文件或目录")
    parser.add_argument(
        "--kind",
        choices=["article", "raw", "auto"],
        default="auto",
        help="校验类型，默认按扩展名自动判定",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if not args.path.exists():
        logger.error("路径不存在: %s", args.path)
        return 1

    failures: list[str] = []
    for file_path in _iter_files(args.path, args.kind):
        failures.extend(_validate_file(file_path, args.kind))

    if failures:
        for message in failures:
            logger.error("%s", message)
        return 1

    logger.info("校验通过: %s", args.path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
