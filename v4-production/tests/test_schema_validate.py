"""``src/schema/validate.py`` 的回归测试。

覆盖两个历史缺陷：
1. 目录扫描把派生目录页 ``index.json``（顶层为数组）当条目校验并崩溃；
2. 非对象输入触发 ``AttributeError`` 而非可读的校验错误。
"""

import json
from pathlib import Path

import pytest

from src.schema import validate
from src.schema.validate import SchemaValidationError


def _valid_article() -> dict:
    """构造一条满足契约的 ``analyzed`` 条目。

    Returns:
        可通过 ``validate_article`` 的条目字典。
    """
    return {
        "id": "hn-12345",
        "title": "测试条目",
        "source": "hacker_news",
        "source_url": "https://news.ycombinator.com/item?id=12345",
        "summary": "测试摘要。",
        "content": "测" * 220,
        "tags": ["llm"],
        "status": "analyzed",
        "source_item_id": "12345",
        "collected_at": "2026-12-03T10:00:00+08:00",
        "analyzed_at": "2026-12-03T10:05:00+08:00",
        "model": "test-model",
        "prompt_version": "test-v1",
    }


def test_dir_scan_skips_derived_index(tmp_path: Path) -> None:
    """目录扫描应跳过 ``index.json``，不把它当知识条目校验。"""
    (tmp_path / "index.json").write_text(
        json.dumps([{"id": "hn-12345"}]), encoding="utf-8"
    )
    (tmp_path / "hn-12345.json").write_text(
        json.dumps(_valid_article(), ensure_ascii=False), encoding="utf-8"
    )
    assert validate.main([str(tmp_path)]) == 0


def test_non_object_entry_reports_error_not_crash(tmp_path: Path) -> None:
    """条目文件顶层不是对象时应报校验错误，而不是 AttributeError 崩溃。"""
    (tmp_path / "hn-12345.json").write_text(json.dumps([1, 2]), encoding="utf-8")
    assert validate.main([str(tmp_path)]) == 1


def test_validate_article_rejects_non_object() -> None:
    """``validate_article`` 收到非对象输入时抛 ``SchemaValidationError``。"""
    with pytest.raises(SchemaValidationError, match="必须是 JSON 对象"):
        validate.validate_article([1, 2])


def test_validate_article_accepts_batch_date() -> None:
    """``batch_date``（采集计划日）为可选合法字段，缺省时也合法。"""
    validate.validate_article(_valid_article())
    validate.validate_article({**_valid_article(), "batch_date": "2026-12-04"})


def test_validate_article_rejects_bad_batch_date() -> None:
    """``batch_date`` 非 ``YYYY-MM-DD`` 时应报校验错误。"""
    with pytest.raises(SchemaValidationError, match="batch_date"):
        validate.validate_article({**_valid_article(), "batch_date": "2026/12/04"})
