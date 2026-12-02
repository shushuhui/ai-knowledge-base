"""采集器 spam 拦截：识别刷榜 / 引流垃圾条目。

针对已观测到的三波刷榜形态（2026-12-02 治理记录）：

1. 灰产关键词：coregold-usdt-vcc、虚拟卡、博彩、加密推广、
   free-llm-router 式链接农场；
2. 软件下载 SEO：真实软件名 + ``Download Free`` / ``Windows x64`` /
   ``Portable`` 关键词堆砌；
3. 标题词频堆砌：同一词（≥4 字符）在标题出现 ≥3 次。

只看标题 / 摘要 / 链接，**不做作者名启发式**——HN 用户名形如
letters+digits 是正常用户名（2026-12-02 误伤教训）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping

#: 灰产 / 加密推广关键词（标题、摘要、链接任一处命中即拦）。
_GRAY_KEYWORD_RE = re.compile(
    r"coregold|usdt|\bvcc\b|虚拟卡|payment readiness|casino|博彩|代充"
    r"|free.?llm.?router|llm.?router.?free"
    r"|crypto accumulation|accumulation scanner|加密货币|免费 api",
    re.IGNORECASE,
)

#: 软件下载 SEO 堆砌（仅标题）。
_DOWNLOAD_SEO_RE = re.compile(
    r"download free|windows x64|portable setup|pro portable|reset[- ]x64",
    re.IGNORECASE,
)

#: 灰产工具定位词（仅标题）。
_GRAY_TOOL_RE = re.compile(
    r"uncensored|unfiltered|无过滤|会话轮换|session rotation",
    re.IGNORECASE,
)

#: 标题内可计数的词（≥4 字符，大小写不敏感）。
_TITLE_WORD_RE = re.compile(r"[a-z0-9]{4,}")

#: 判定标题词频堆砌的阈值。
_REPEAT_THRESHOLD = 3


def detect_spam(article: Mapping[str, object]) -> str | None:
    """判定条目是否为刷榜 / 引流 spam。

    Args:
        article: 待判定的知识条目，读取 ``title`` / ``summary`` /
            ``source_url`` 三个字段。

    Returns:
        命中时返回 ``spam: ...`` 形式的理由字符串；正常条目返回 ``None``。
    """
    title = str(article.get("title") or "")
    summary = str(article.get("summary") or "")
    source_url = str(article.get("source_url") or "")

    hit = _GRAY_KEYWORD_RE.search(f"{title} {summary} {source_url}")
    if hit:
        return f"spam: 灰产/推广关键词（{hit.group(0)}）"
    hit = _DOWNLOAD_SEO_RE.search(title)
    if hit:
        return f"spam: 软件下载 SEO 堆砌（{hit.group(0)}）"
    hit = _GRAY_TOOL_RE.search(title)
    if hit:
        return f"spam: 灰产工具引流（{hit.group(0)}）"
    stuffed = _repeated_title_word(title)
    if stuffed:
        return f"spam: 标题词频堆砌（{stuffed}×≥{_REPEAT_THRESHOLD}）"
    return None


def _repeated_title_word(title: str) -> str | None:
    """找出标题中重复堆砌的词。

    Args:
        title: 文章标题。

    Returns:
        重复次数达阈值的词；无堆砌返回 ``None``。
    """
    counts: dict[str, int] = {}
    for word in _TITLE_WORD_RE.findall(title.lower()):
        counts[word] = counts.get(word, 0) + 1
    for word, count in counts.items():
        if count >= _REPEAT_THRESHOLD:
            return word
    return None
