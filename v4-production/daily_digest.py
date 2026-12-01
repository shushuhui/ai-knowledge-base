"""每日推送入口脚本：加载当日文章 → 质量过滤 → 并发推送全渠道。

用法::

    python daily_digest.py                   # 推送今天
    python daily_digest.py --date 2026-11-26 # 推送指定日期

``main()`` 启动时自动 ``load_dotenv()`` 加载 ``.env``（渠道凭据与代理）。

流程：
1. ``formatter.load_articles()`` 加载当日文章。
2. 过滤 ``relevance_score`` 低于阈值的低质量条目（需求“< 60 分”按
   0-1 分制取 0.6，即 🟟 分界线；兼容 0-100 分制，大于 1 自动折算）。
3. 无高质量文章：记录警告并跳过推送。
4. 否则 ``publisher.publish_daily_digest()`` 并发推送全渠道，只推
   过滤后的文章集。
5. 输出各渠道成功/失败汇总。

输出一律走 ``logging``（AGENTS.md 红线：禁止裸 ``print()``），
``main()`` 配置控制台 handler，效果等同命令行打印。
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from distribution.formatter import load_articles
from distribution.publisher import PublishResult, publish_daily_digest

logger = logging.getLogger(__name__)

KNOWLEDGE_DIR = "knowledge/articles"
# 需求“过滤 relevance_score < 60”按 0-1 分制取 0.6（🟟 分界线）。
# 分数兼容两种分制：大于 1 视为 0-100 百分制并折算。
MIN_SCORE = 0.6
TOP_N = 5


def normalize_score(value: Any) -> float:
    """把 ``relevance_score`` 归一到 0-1 分制。

    缺失或不可解析按 ``0.0`` 处理；大于 1 的数值视为 0-100 百分制折算。

    Args:
        value: 原始 ``relevance_score`` 字段。

    Returns:
        0-1 分制的浮点评分。
    """
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return score / 100.0 if score > 1.0 else score


def filter_high_quality(
    articles: Sequence[dict[str, Any]],
    min_score: float = MIN_SCORE,
) -> list[dict[str, Any]]:
    """过滤低质量文章，保留 ``relevance_score >= min_score`` 的条目。

    Args:
        articles: 候选文章列表。
        min_score: 0-1 分制的最低分阈值，默认 ``MIN_SCORE``。

    Returns:
        高质量文章列表（保持输入顺序）；无分数的条目视为 0 分被过滤。
    """
    return [
        article
        for article in articles
        if normalize_score(article.get("relevance_score")) >= min_score
    ]


def summarize(results: Sequence[PublishResult]) -> tuple[int, int]:
    """统计发布结果中的成功/失败渠道数。

    Args:
        results: 发布结果列表。

    Returns:
        ``(成功数, 失败数)`` 二元组。
    """
    succeeded = sum(1 for item in results if item.success)
    return succeeded, len(results) - succeeded


def run(
    date: str | datetime.date | None = None,
    knowledge_dir: str | Path = KNOWLEDGE_DIR,
    top_n: int = TOP_N,
    channels: Sequence[str] | None = None,
) -> list[PublishResult]:
    """执行一次每日推送：加载 → 质量过滤 → 并发推送 → 汇总。

    Args:
        date: 统计日期；``None`` 表示今天，也接受 ``"YYYY-MM-DD"``
            字符串或 ``datetime.date`` 对象。
        knowledge_dir: 文章目录，默认 ``knowledge/articles``。
        top_n: 每个 category 收录的最大条数，默认 5。
        channels: 目标渠道名列表（``telegram`` / ``feishu`` / ``file``）；
            ``None`` 表示按环境变量构建默认渠道。

    Returns:
        发布结果列表；无高质量文章跳过推送时为空列表。

    Raises:
        PublisherConfigError: 渠道配置缺失（透传自 publisher）。
        ValueError: ``publishers`` 与 ``channels`` 同时传入（透传）。
    """
    day = str(date or datetime.date.today().isoformat())
    articles = load_articles(knowledge_dir=knowledge_dir, date=date)
    high_quality = filter_high_quality(articles)
    logger.info(
        "[DailyDigest] %s 加载 %d 篇，高质量 %d 篇（阈值 %.2f）",
        day,
        len(articles),
        len(high_quality),
        MIN_SCORE,
    )
    if not high_quality:
        logger.warning("[DailyDigest] ⚠️ %s 无高质量文章，跳过推送", day)
        return []
    results = asyncio.run(
        publish_daily_digest(
            knowledge_dir=knowledge_dir,
            date=date,
            top_n=top_n,
            channels=channels,
            articles=high_quality,
        )
    )
    for item in results:
        status = "✅" if item.success else "❌"
        logger.info(
            "[DailyDigest] %s %s: %s",
            status,
            item.channel,
            item.message_id or item.error,
        )
    succeeded, failed = summarize(results)
    logger.info(
        "[DailyDigest] 推送完成：成功 %d / 失败 %d（共 %d 渠道）",
        succeeded,
        failed,
        len(results),
    )
    return results


def main() -> None:
    """命令行入口：加载 ``.env``、解析 ``--date`` 并执行一次每日推送。"""
    load_dotenv()  # 读 .env（TELEGRAM_* / FEISHU_* / HTTPS_PROXY 等）
    parser = argparse.ArgumentParser(description="每日知识日报推送入口")
    parser.add_argument(
        "--date",
        default=None,
        help="统计日期 YYYY-MM-DD，缺省为今天",
    )
    args = parser.parse_args()
    # Windows 控制台默认 GBK，中文日志会乱码，强制 UTF-8 输出
    # （logging 默认写 stderr，两个流都要处理）。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    run(date=args.date)


if __name__ == "__main__":
    main()
