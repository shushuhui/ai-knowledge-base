"""``pipeline.spam_filter`` 单元测试。

锁定采集器 spam 拦截规则：命中真实刷榜波次的标题模板，同时放过
正常项目与新闻（防误伤是硬要求）。运行::

    python -m pytest tests/test_spam_filter.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (_REPO_ROOT, _REPO_ROOT / "pipeline"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from spam_filter import detect_spam  # noqa: E402


def _article(title: str, **overrides: object) -> dict:
    """构造最小文章字典。

    Args:
        title: 文章标题。
        overrides: 覆盖默认字段。

    Returns:
        文章字典。
    """
    article: dict = {
        "id": "gh-1",
        "title": title,
        "summary": "",
        "source_url": "https://github.com/example/repo",
    }
    article.update(overrides)
    return article


class TestDetectSpam:
    """spam 判定规则测试。"""

    def test_wave_download_seo_titles(self) -> None:
        """第三波「软件名 + Download Free/Windows/Portable」堆砌模板。"""
        titles = [
            "ganderwalnut81/aider-ai-coding-pro-reset-x64 — Aider AI Coding, "
            "Aider AI Coding Pro Reset X64, Aider AI Coding Download Free",
            "kiln-port/gpt4all-portable — Gpt4All, Gpt4All Windows, Gpt4All, "
            "GPT4All Portable x64",
            "vistagrove86/cherry-studio-llm-local-ai — Cherry LLM, "
            "Cherry LLM Download Free Windows x64, Cherry LLM Pro Portable",
            "lintel195/flux-local-ai — Flux, Flux Download Free Windows x64, "
            "Flux Pro Portable Setup",
        ]
        for title in titles:
            reason = detect_spam(_article(title))
            assert reason and reason.startswith("spam"), title

    def test_wave_gray_tools(self) -> None:
        """「uncensored / 无过滤 / 会话轮换」灰产工具引流。"""
        for title in (
            "reeves403/uncensored-fp8 — Local Studio Uncensored Fp8, "
            "Uncensored Fp8, Local Studio Uncensored",
            "unfiltered-ai-chat — Local, private, unfiltered AI chat",
            "ai-session-suite — Session rotation suite for ALL AI services",
        ):
            reason = detect_spam(_article(title))
            assert reason and reason.startswith("spam"), title

    def test_wave_one_keywords(self) -> None:
        """第一波 coregold-usdt-vcc / 加密推广关键词。"""
        for title in (
            "coregold-usdt-vcc-november-terms-churn",
            "free-llm-router — One API key, 15+ free providers",
            "llm-router-free — One API key, 15+ free providers",
        ):
            reason = detect_spam(_article(title))
            assert reason and reason.startswith("spam"), title

    def test_crypto_spam_by_summary(self) -> None:
        """加密推广靠摘要关键词定性（真实样本 gh-1473659034）。"""
        article = _article(
            "khalilur14103026/crypto-accumulation-scanner — Community-Driven "
            "Crypto Accumulation Scanner with Telegram Alerts and Rich Features",
            summary="该项目是一个社区驱动的加密货币积累扫描器，提供Telegram告警。",
        )
        reason = detect_spam(article)
        assert reason and reason.startswith("spam")

    def test_legit_titles_pass(self) -> None:
        """正常项目/新闻标题不许误伤。"""
        titles = [
            "obra/superpowers — 面向编码 Agent 的技能框架与开发方法论，"
            "覆盖从头脑风暴到收尾的完整流程",
            "Hanare – AI memory with no LLM on the server (90.8% on LoCoMo)",
            "ModelOS: A bare-metal GPU OS for LLM inference and training",
            "Show HN: Sully – An assembly line for your code, one agent per ticket",
            "TauricResearch/TradingAgents — 多智能体金融研究框架，"
            "由多个 LLM Agent 分工完成投研分析",
        ]
        for title in titles:
            assert detect_spam(_article(title)) is None, title

    def test_legit_fp8_cuda_title_pass(self) -> None:
        """正经量化/CUDA 技术标题不因 fp8、cuda 字样误伤。"""
        title = "vLLM FP8 CUDA 推理优化实践：量化显存与吞吐取舍"
        assert detect_spam(_article(title)) is None

    def test_repetition_ignores_case(self) -> None:
        """短语重复判定大小写不敏感。"""
        title = "Widget, WIDGET, widget, Widget Pro"
        reason = detect_spam(_article(title))
        assert reason and reason.startswith("spam")

    def test_summary_keywords_catch_spam(self) -> None:
        """摘要中的灰产关键词同样拦截。"""
        article = _article("A Tool", summary="支持 USDT 与虚拟卡支付的工具箱")
        reason = detect_spam(article)
        assert reason and reason.startswith("spam")

    def test_empty_article_pass(self) -> None:
        """空字典不崩、不误报。"""
        assert detect_spam({}) is None
