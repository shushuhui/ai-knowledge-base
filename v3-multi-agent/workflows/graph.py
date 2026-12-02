"""LangGraph 工作流图 — 第 11 节完整 7 节点版。

    plan → collect → analyze → review ─[pass]→ organize → END
                                      │
                                      ├─[fail & iteration < max]→ revise → review
                                      └─[iteration >= max]→ human_flag → END

``max`` 来自 ``state["plan"]["max_iterations"]``，由 Planner 决定。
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

from workflows.analyzer import analyze_node  # noqa: E402
from workflows.collector import collect_node  # noqa: E402
from workflows.human_flag import human_flag_node  # noqa: E402
from workflows.model_client import get_cost_guard  # noqa: E402
from workflows.organizer import organize_node  # noqa: E402
from workflows.planner import planner_node  # noqa: E402
from workflows.reviewer import review_node  # noqa: E402
from workflows.reviser import revise_node  # noqa: E402
from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_ORGANIZE = "organize"
_REVISE = "revise"
_HUMAN_FLAG = "human_flag"
_RECURSION_LIMIT = 15
_COST_REPORT_PATH = _REPO_ROOT / "knowledge" / "cost-report.json"


def route_after_review(state: KBState) -> str:
    """根据审核结果与 Planner 设定的上限选择下一节点。

    Args:
        state: 当前工作流状态。

    Returns:
        通过时返回 ``"organize"``；未通过且 ``iteration`` 小于
        ``plan.max_iterations`` 时返回 ``"revise"``；否则返回
        ``"human_flag"``。
    """
    if state.get("review_passed"):
        return _ORGANIZE
    plan = state.get("plan") or {}
    try:
        max_iterations = int(plan.get("max_iterations", 3))
    except (AttributeError, TypeError, ValueError):
        max_iterations = 3
    iteration = int(state.get("iteration") or 0)
    if iteration < max_iterations:
        return _REVISE
    return _HUMAN_FLAG


def build_graph() -> CompiledStateGraph:
    """构建并编译知识库工作流。

    Returns:
        可直接 ``invoke`` / ``stream`` 的编译后状态图。
    """
    graph = StateGraph(KBState)
    graph.add_node("plan", planner_node)
    graph.add_node("collect", collect_node)
    graph.add_node("analyze", analyze_node)
    graph.add_node("review", review_node)
    graph.add_node("revise", revise_node)
    graph.add_node("organize", organize_node)
    graph.add_node("human_flag", human_flag_node)

    graph.set_entry_point("plan")
    graph.add_edge("plan", "collect")
    graph.add_edge("collect", "analyze")
    graph.add_edge("analyze", "review")
    graph.add_edge("revise", "review")
    graph.add_edge(_ORGANIZE, END)
    graph.add_conditional_edges(
        "review",
        route_after_review,
        {
            _ORGANIZE: _ORGANIZE,
            _REVISE: _REVISE,
            _HUMAN_FLAG: _HUMAN_FLAG,
        },
    )
    graph.add_edge("human_flag", END)
    return graph.compile()


app = build_graph()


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
    if node == "plan":
        plan = update.get("plan")
        if not isinstance(plan, Mapping):
            return "plan=<invalid>"
        return (
            f"per_source_limit={plan.get('per_source_limit')} "
            f"max_iterations={plan.get('max_iterations')}"
        )
    if node == "collect":
        return f"sources={_count(update.get('sources'))}"
    if node == "analyze":
        return (
            f"analyses={_count(update.get('analyses'))} "
            f"total_tokens={_total_tokens(update)}"
        )
    if node == "organize":
        return f"articles={_count(update.get('articles'))}"
    if node == "revise":
        return (
            f"analyses={_count(update.get('analyses'))} "
            f"total_tokens={_total_tokens(update)}"
        )
    if node == "human_flag":
        return f"needs_human_review={bool(update.get('needs_human_review'))}"
    if node == "review":
        feedback = str(update.get("review_feedback") or "")
        if len(feedback) > 60:
            feedback = f"{feedback[:60]}…"
        return (
            f"passed={bool(update.get('review_passed'))} "
            f"iteration={update.get('iteration')} "
            f"feedback={feedback!r}"
        )
    return f"keys={sorted(update)}"


def _initial_state() -> KBState:
    """构造工作流的空初始状态。

    Returns:
        所有字段齐全的初始状态。
    """
    return {
        "plan": {},
        "sources": [],
        "analyses": [],
        "articles": [],
        "review_feedback": "",
        "review_passed": False,
        "needs_human_review": False,
        "iteration": 0,
        "cost_tracker": {},
    }


def _report_cost() -> None:
    """打印按节点分组的成本报告并写入 ``knowledge/cost-report.json``。

    无论流水线成功或熔断都应在 ``finally`` 中调用，便于事后核对花费。
    """
    guard = get_cost_guard()
    report = guard.get_report()
    logger.info(
        "[Cost] 总成本 %.4f / %.2f 元（%.1f%%，%d 次调用）",
        report["total_cost_yuan"],
        report["budget_yuan"],
        report["usage_ratio"] * 100,
        report["total_calls"],
    )
    logger.info(
        "[Cost] 今日 %.4f 元 / %d 次调用（日预算 %s 元，max_calls %s）",
        report.get("daily_cost_yuan", 0.0),
        report.get("daily_calls", 0),
        report.get("daily_budget_yuan"),
        report.get("max_calls"),
    )
    for node_name, stats in sorted((report.get("nodes") or {}).items()):
        logger.info(
            "[Cost] node=%s calls=%d tokens=%d cost=%.4f 元",
            node_name,
            stats["calls"],
            stats["total_tokens"],
            stats["cost_yuan"],
        )
    target = guard.save_report(_COST_REPORT_PATH)
    logger.info("[Cost] 成本报告已写入 %s", target)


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
    exit_code = 0
    try:
        app = build_graph()
        for event in app.stream(
            _initial_state(),
            stream_mode="updates",
            config={"recursion_limit": _RECURSION_LIMIT},
        ):
            if not isinstance(event, Mapping):
                continue
            for node, update in event.items():
                logger.info("[Graph] %s：%s", node, _summarize_update(node, update))
    except Exception:
        logger.exception("[Graph] 工作流执行失败")
        exit_code = 1
    finally:
        try:
            _report_cost()
        except Exception:
            logger.exception("[Cost] 成本报告生成失败")
    logger.info("[Graph] 工作流执行完成")
    return exit_code


__all__ = ["build_graph"]


if __name__ == "__main__":
    raise SystemExit(main())
