"""知识条目质量评分脚本。

对 ``knowledge/articles/<id>.json`` 之类的知识条目做五维度加权评分，并输出
可视化进度条、各维度得分与 A/B/C 等级。支持单个文件、多个文件以及通配符
（如 ``*.json``）输入，仅依赖标准库。

评分维度（满分 100）：

- 摘要质量：25 分
- 技术深度：25 分
- 格式规范：20 分
- 标签精度：15 分
- 空洞词检测：15 分

用法::

    python hooks/check_quality.py <json_file> [json_file2 ...]
    python hooks/check_quality.py "knowledge/articles/*.json"

存在 C 级条目或文件读取/解析错误时退出码为 1，否则为 0。
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

GLOB_CHARS = frozenset("*?[")
TAGS_FILE = Path(__file__).resolve().parents[1] / "knowledge" / "tags.yaml"

SUMMARY_MAX = 25.0
DEPTH_MAX = 25.0
FORMAT_MAX = 20.0
TAGS_MAX = 15.0
HOLLOW_MAX = 15.0

SUMMARY_FULL_LENGTH = 50
SUMMARY_BASIC_LENGTH = 20
FORMAT_ITEM_SCORE = 4.0
HOLLOW_DEDUCTION = 5.0

GRADE_A_THRESHOLD = 80.0
GRADE_B_THRESHOLD = 60.0

KNOWN_STATUSES: frozenset[str] = frozenset(
    {
        "draft",
        "review",
        "published",
        "archived",
        "analyzed",
        "reviewed",
        "discarded",
    }
)

TIMESTAMP_KEYS: tuple[str, ...] = (
    "collected_at",
    "timestamp",
    "created_at",
    "published_at",
    "analyzed_at",
)

TAG_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DATETIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)

TECH_KEYWORDS: tuple[str, ...] = (
    "llm",
    "agent",
    "rag",
    "mcp",
    "api",
    "sdk",
    "gpu",
    "token",
    "embedding",
    "transformer",
    "benchmark",
    "inference",
    "fine-tuning",
    "prompt",
    "模型",
    "推理",
    "训练",
    "微调",
    "向量",
    "检索",
    "多模态",
    "上下文",
    "开源",
    "部署",
    "架构",
    "算法",
    "数据集",
    "评测",
    "性能",
    "智能体",
)

HOLLOW_WORDS_ZH: tuple[str, ...] = (
    "赋能",
    "抓手",
    "闭环",
    "打通",
    "全链路",
    "底层逻辑",
    "颗粒度",
    "对齐",
    "拉通",
    "沉淀",
    "强大的",
    "革命性的",
)

HOLLOW_WORDS_EN: tuple[str, ...] = (
    "groundbreaking",
    "revolutionary",
    "game-changing",
    "cutting-edge",
    "disruptive",
    "paradigm-shifting",
    "next-generation",
    "state-of-the-art",
    "world-class",
    "best-in-class",
    "seamless",
    "synergy",
    "supercharge",
    "turnkey",
    "holistic",
    "empower",
    "unlock",
    "leverage",
    "closed-loop",
)


@dataclass(frozen=True)
class DimensionScore:
    """单个评分维度的结果。

    Attributes:
        name: 维度名称。
        score: 实际得分。
        max_score: 该维度满分。
        detail: 可读的评分说明。
    """

    name: str
    score: float
    max_score: float
    detail: str = ""

    @property
    def ratio(self) -> float:
        """返回得分占满分的比例，取值范围 ``0.0``-``1.0``。"""
        if self.max_score <= 0:
            return 0.0
        return max(0.0, min(1.0, self.score / self.max_score))


@dataclass
class QualityReport:
    """一份知识条目的质量报告。

    Attributes:
        path: 被评分的文件路径。
        dimensions: 各维度得分。
        total: 加权总分。
        grade: 等级，``A`` / ``B`` / ``C``。
    """

    path: Path
    dimensions: tuple[DimensionScore, ...]
    total: float = field(init=False)
    grade: str = field(init=False)

    def __post_init__(self) -> None:
        self.total = round(sum(item.score for item in self.dimensions), 1)
        self.grade = _grade_for(self.total)

    @property
    def is_c(self) -> bool:
        """是否处于 C 级（低于 60 分）。"""
        return self.grade == "C"


def _grade_for(total: float) -> str:
    """按总分返回等级。

    Args:
        total: 加权总分。

    Returns:
        ``A``（>=80）、``B``（>=60）或 ``C``。
    """
    if total >= GRADE_A_THRESHOLD:
        return "A"
    if total >= GRADE_B_THRESHOLD:
        return "B"
    return "C"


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
        logger.warning("未找到标签词表 %s，跳过标准标签校验", TAGS_FILE)
        return None
    try:
        text = TAGS_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("读取标签词表失败 %s: %s，跳过标准标签校验", TAGS_FILE, exc)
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


def _matched_keywords(
    text: str,
    keywords: Sequence[str],
    prefix_ascii: bool = False,
) -> list[str]:
    """在文本中匹配关键词。

    Args:
        text: 待检查文本。
        keywords: 关键词列表；ASCII 词按单词边界匹配，中文按子串匹配。
        prefix_ascii: 为 ``True`` 时 ASCII 词只要求前缀匹配，用于覆盖词形变化。

    Returns:
        命中的关键词列表（按输入顺序，去重）。
    """
    lowered = text.lower()
    hits: list[str] = []
    for keyword in keywords:
        if keyword.isascii():
            suffix = "" if prefix_ascii else r"\b"
            pattern = rf"\b{re.escape(keyword)}{suffix}"
            if re.search(pattern, lowered):
                hits.append(keyword)
        elif keyword in text:
            hits.append(keyword)
    return hits


def _technical_keyword_hits(text: str) -> list[str]:
    """返回文本命中的技术关键词。"""
    return _matched_keywords(text, TECH_KEYWORDS)


def _hollow_word_hits(text: str) -> list[str]:
    """返回文本命中的中文/英文空洞词。"""
    hits = _matched_keywords(text, HOLLOW_WORDS_ZH)
    hits.extend(_matched_keywords(text, HOLLOW_WORDS_EN, prefix_ascii=True))
    return hits


def _score_summary(entry: dict[str, Any]) -> DimensionScore:
    """按长度与技术关键词密度给摘要质量打分。

    Args:
        entry: 知识条目。

    Returns:
        摘要质量维度得分（满分 25）。
    """
    summary = entry.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return DimensionScore("摘要质量", 0.0, SUMMARY_MAX, "缺少摘要")

    length = len(summary.strip())
    keyword_hits = _technical_keyword_hits(summary)
    if length >= SUMMARY_FULL_LENGTH:
        score = SUMMARY_MAX
        note = "达到 50 字，满分"
    elif length >= SUMMARY_BASIC_LENGTH:
        score = min(SUMMARY_MAX, 15.0 + 2.0 * len(keyword_hits))
        note = "达到 20 字但未达 50 字"
    else:
        score = 0.0
        note = "不足 20 字"
    detail = f"{length} 字（{note}），技术关键词 {len(keyword_hits)} 个"
    return DimensionScore("摘要质量", score, SUMMARY_MAX, detail)


def _score_depth(entry: dict[str, Any]) -> DimensionScore:
    """按 ``score`` 字段（1-10）换算技术深度得分。

    Args:
        entry: 知识条目。

    Returns:
        技术深度维度得分（满分 25）。缺失或非法 ``score`` 记 0 分。
    """
    raw_score = entry.get("score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        return DimensionScore("技术深度", 0.0, DEPTH_MAX, "缺少或非法 score")

    value = float(raw_score)
    clamped = max(0.0, min(10.0, value))
    score = round(clamped / 10.0 * DEPTH_MAX, 1)
    detail = f"score={value:g}"
    if value > 10:
        detail += "，超出 1-10 按 10 计"
    elif value < 1:
        detail += "，低于 1 按 0 计"
    return DimensionScore("技术深度", score, DEPTH_MAX, detail)


def _score_format(entry: dict[str, Any]) -> DimensionScore:
    """检查 id、title、source_url、status、时间戳五项格式。

    Args:
        entry: 知识条目。

    Returns:
        格式规范维度得分（满分 20，每项 4 分）。
    """
    entry_id = entry.get("id")
    title = entry.get("title")
    source_url = entry.get("source_url")
    status = entry.get("status")
    timestamp_ok = False
    for key in TIMESTAMP_KEYS:
        value = entry.get(key)
        if isinstance(value, str) and _is_valid_datetime(value):
            timestamp_ok = True
            break

    checks = {
        "id": isinstance(entry_id, str) and bool(entry_id.strip()),
        "title": isinstance(title, str) and bool(title.strip()),
        "source_url": isinstance(source_url, str) and _is_valid_url(source_url),
        "status": isinstance(status, str) and status in KNOWN_STATUSES,
        "timestamp": timestamp_ok,
    }
    passed = [name for name, ok in checks.items() if ok]
    missing = [name for name, ok in checks.items() if not ok]
    score = FORMAT_ITEM_SCORE * len(passed)
    detail = f"通过 {len(passed)}/5"
    if missing:
        detail += f"，缺: {','.join(missing)}"
    return DimensionScore("格式规范", score, FORMAT_MAX, detail)


def _score_tags(entry: dict[str, Any]) -> DimensionScore:
    """按标签数量、格式与受控词表给标签精度打分。

    Args:
        entry: 知识条目。

    Returns:
        标签精度维度得分（满分 15）。
    """
    tags = entry.get("tags")
    if not isinstance(tags, list) or not tags:
        return DimensionScore("标签精度", 0.0, TAGS_MAX, "缺少标签")

    count = len(tags)
    string_tags = [tag for tag in tags if isinstance(tag, str)]
    all_strings = len(string_tags) == count
    all_kebab = all_strings and all(
        TAG_PATTERN.fullmatch(tag) is not None for tag in string_tags
    )
    unique = len(set(string_tags)) == len(string_tags)

    if not all_kebab:
        count_score = 2.0 if count <= 5 else 0.0
    elif 1 <= count <= 3:
        count_score = 10.0
    elif 4 <= count <= 5:
        count_score = 6.0
    else:
        count_score = 0.0

    vocabulary = _load_tag_vocabulary()
    unknown: list[str] = []
    if vocabulary is not None:
        unknown = sorted(set(string_tags) - vocabulary)

    if all_kebab and unique and not unknown:
        validity = 5.0
    elif all_kebab and unique:
        validity = 3.0
    else:
        validity = 0.0

    score = min(TAGS_MAX, count_score + validity)
    issues: list[str] = []
    if not all_strings:
        issues.append("存在非字符串标签")
    if not all_kebab:
        issues.append("存在非 kebab-case 标签")
    if not unique:
        issues.append("存在重复标签")
    if unknown:
        issues.append(f"未知标签 {unknown}")
    if vocabulary is None:
        issues.append("词表缺失，未做标准标签校验")
    detail = f"{count} 个标签"
    detail += f"；{'；'.join(issues)}" if issues else "；格式与词表均合法"
    return DimensionScore("标签精度", score, TAGS_MAX, detail)


def _score_hollow(entry: dict[str, Any]) -> DimensionScore:
    """检测标题、摘要与正文中的空洞词。

    Args:
        entry: 知识条目。

    Returns:
        空洞词维度得分（满分 15，每个命中词扣 5 分）。
    """
    parts = [entry.get(key) for key in ("title", "summary", "content")]
    text = "\n".join(part for part in parts if isinstance(part, str))
    hits = _hollow_word_hits(text)
    score = max(0.0, HOLLOW_MAX - HOLLOW_DEDUCTION * len(hits))
    detail = "未发现空洞词" if not hits else f"发现 {len(hits)} 个: {'、'.join(hits)}"
    return DimensionScore("空洞词检测", score, HOLLOW_MAX, detail)


def build_report(path: Path, entry: dict[str, Any]) -> QualityReport:
    """计算单个知识条目的质量报告。

    Args:
        path: 文件路径。
        entry: JSON 解析后的知识条目。

    Returns:
        包含五维度得分、总分与等级的 :class:`QualityReport`。
    """
    dimensions = (
        _score_summary(entry),
        _score_depth(entry),
        _score_format(entry),
        _score_tags(entry),
        _score_hollow(entry),
    )
    return QualityReport(path, dimensions)


def _progress_bar(ratio: float, width: int = 20) -> str:
    """生成 ASCII 进度条。

    Args:
        ratio: 完成比例，超出 ``0.0``-``1.0`` 会被截断。
        width: 进度条字符宽度。

    Returns:
        形如 ``[#####-----]`` 的进度条字符串。
    """
    clamped = max(0.0, min(1.0, ratio))
    filled = round(clamped * width)
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _display_report(report: QualityReport) -> None:
    """将一份报告输出到日志。

    Args:
        report: 质量报告。
    """
    logger.info("%s", report.path)
    for item in report.dimensions:
        logger.info(
            "  %-10s %s %5.1f/%-4.0f %s",
            item.name,
            _progress_bar(item.ratio),
            item.score,
            item.max_score,
            item.detail,
        )
    logger.info(
        "  %-10s %s %5.1f/100  等级 %s",
        "总分",
        _progress_bar(report.total / 100.0),
        report.total,
        report.grade,
    )


def _collect_files(arguments: Sequence[str]) -> tuple[list[Path], list[str]]:
    """将命令行参数展开为待评分文件列表。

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
        进程退出码：存在 C 级条目或错误时为 1，否则为 0。
    """
    parser = argparse.ArgumentParser(description="给知识条目做五维度质量评分。")
    parser.add_argument(
        "json_files",
        nargs="+",
        metavar="json_file",
        help="待评分的 JSON 文件，支持通配符（需加引号，如 '*.json'）",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    files, input_errors = _collect_files(args.json_files)
    errors = 0
    reports: list[QualityReport] = []

    for message in input_errors:
        logger.error("错误: %s", message)
        errors += 1

    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.error("错误: %s: 文件读取失败: %s", path, exc)
            errors += 1
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            logger.error(
                "错误: %s: JSON 解析失败: 第 %d 行第 %d 列: %s",
                path,
                exc.lineno,
                exc.colno,
                exc.msg,
            )
            errors += 1
            continue
        if not isinstance(data, dict):
            logger.error("错误: %s: 根节点必须是 JSON 对象", path)
            errors += 1
            continue

        report = build_report(path, data)
        reports.append(report)
        _display_report(report)
        logger.info("")

    if reports:
        grades = Counter(report.grade for report in reports)
        average = sum(report.total for report in reports) / len(reports)
        logger.info(
            "汇总: 文件 %d，A %d，B %d，C %d，平均分 %.1f",
            len(reports),
            grades.get("A", 0),
            grades.get("B", 0),
            grades.get("C", 0),
            average,
        )
    else:
        logger.info("汇总: 没有可评分的文件")

    has_c = any(report.is_c for report in reports)
    return 1 if errors or has_c else 0


if __name__ == "__main__":
    sys.exit(main())
