"""组装知识库 LangGraph 工作流。

线性流程：``collect`` → ``analyze`` → ``organize`` → ``review``。
``review`` 之后按 ``review_passed`` 分支：通过则 ``save`` 并结束，
未通过则回到 ``organize``，携带 ``review_feedback`` 定向修正。
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from langgraph.graph import END, StateGraph  # noqa: E402
from langgraph.graph.state import CompiledStateGraph  # noqa: E402

from workflows.nodes import (  # noqa: E402
    analyze_node,
    collect_node,
    organize_node,
    review_node,
    save_node,
)
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_SAVE = "save"
_ORGANIZE = "organize"


def _route_after_review(state: KBState) -> str:
    """根据审核结果选择下一节点。

    Args:
        state: 当前工作流状态。

    Returns:
        通过时返回 ``"save"``，否则返回 ``"organize"``。
    """
    return _SAVE if state.get("review_passed") else _ORGANIZE


def build_graph() -> CompiledStateGraph:
    """构建并编译知识库工作流。

    Returns:
        可直接 ``invoke`` / ``stream`` 的编译后状态图。
    """
    graph = StateGraph(KBState)
    graph.add_node("collect", collect_node)
    graph.add_node("analyze", analyze_node)
    graph.add_node("organize", organize_node)
    graph.add_node("review", review_node)
    graph.add_node("save", save_node)

    graph.set_entry_point("collect")
    graph.add_edge("collect", "analyze")
    graph.add_edge("analyze", "organize")
    graph.add_edge("organize", "review")
    graph.add_conditional_edges(
        "review",
        _route_after_review,
        {_SAVE: _SAVE, _ORGANIZE: _ORGANIZE},
    )
    graph.add_edge("save", END)
    return graph.compile()


def _count(value: Any) -> int:
    """统计列表类字段长度。

    Args:
        value: 任意值。

    Returns:
        列表或元组长度，其它类型返回 ``0``。
    """
    return len(value) if isinstance(value, (list, tuple)) else 0


def _total_tokens(update: Mapping[str, Any]) -> int:
    """读取本次更新中的累计 Token 数。

    Args:
        update: 节点返回的部分状态。

    Returns:
        总 Token 数；缺失时返回 ``0``。
    """
    tracker = update.get("cost_tracker")
    if not isinstance(tracker, Mapping):
        return 0
    try:
        return int(tracker.get("total_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _summarize_update(node: str, update: Any) -> str:
    """提炼单个节点更新的关键输出，避免打印整篇正文。

    Args:
        node: 节点名称。
        update: 节点返回的部分状态。

    Returns:
        供日志展示的一行摘要。
    """
    if not isinstance(update, Mapping):
        return repr(update)
    if node == "collect":
        return f"sources={_count(update.get('sources'))}"
    if node == "analyze":
        return (
            f"analyses={_count(update.get('analyses'))} "
            f"total_tokens={_total_tokens(update)}"
        )
    if node == "organize":
        return f"articles={_count(update.get('articles'))}"
    if node == "review":
        feedback = str(update.get("review_feedback") or "")
        if len(feedback) > 60:
            feedback = f"{feedback[:60]}…"
        return (
            f"passed={bool(update.get('review_passed'))} "
            f"iteration={update.get('iteration')} "
            f"feedback={feedback!r}"
        )
    if node == "save":
        articles = update.get("articles") or []
        ids = [
            str(article.get("id"))
            for article in articles
            if isinstance(article, Mapping)
        ][:5]
        return f"saved={_count(articles)} ids={ids}"
    return f"keys={sorted(update)}"


def _initial_state() -> KBState:
    """构造工作流的空初始状态。

    Returns:
        七个字段齐全的初始状态。
    """
    return {
        "sources": [],
        "analyses": [],
        "articles": [],
        "review_feedback": "",
        "review_passed": False,
        "iteration": 0,
        "cost_tracker": {},
    }


def main() -> int:
    """流式执行工作流并记录每个节点的关键输出。

    Returns:
        进程退出码：0 成功，1 失败。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )
    try:
        app = build_graph()
        for event in app.stream(_initial_state(), stream_mode="updates"):
            if not isinstance(event, Mapping):
                continue
            for node, update in event.items():
                logger.info("[Graph] %s：%s", node, _summarize_update(node, update))
    except Exception:
        logger.exception("[Graph] 工作流执行失败")
        return 1
    logger.info("[Graph] 工作流执行完成")
    return 0


__all__ = ["build_graph"]


if __name__ == "__main__":
    raise SystemExit(main())
