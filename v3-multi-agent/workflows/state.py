"""LangGraph 工作流的共享状态定义。

遵循「报告式通信」原则：状态只承载各节点交换的结构化摘要（报告），
而不是完整的原始 API 响应或整篇正文，避免状态膨胀与无关信息污染。
"""

from __future__ import annotations

from typing import Any, TypedDict

MAX_REVIEW_ITERATIONS = 3
"""审核循环上限；``iteration`` 达到该值时应强制结束，防止无限重试。"""


class KBState(TypedDict):
    """知识库流水线在 LangGraph 各节点间共享的状态。

    所有字段均为结构化摘要而非原始数据：节点只读取自己需要的摘要字段，
    并回写精简后的结果，使状态始终可读、可序列化、可断点续跑。
    """

    # Planner 输出的策略摘要：形如
    # {"per_source_limit": 10, "relevance_threshold": 0.5,
    #  "max_iterations": 2, "rationale": "..."}，供各节点读取。
    plan: dict[str, Any]

    # 采集到的原始数据摘要：每个元素形如
    # {"source": "github_trending" | "hacker_news", "source_item_id": "123",
    #  "title": "...", "source_url": "https://...", "score": 42}，
    # 仅保留定位与筛选所需的关键字段，不含完整 API 响应。
    sources: list[dict[str, Any]]

    # LLM 分析后的结构化结果摘要：每个元素形如
    # {"id": "gh-123", "summary": "...", "tags": [...], "quality_score": 8}，
    # 只保留结论性字段，正文按需落盘而不驻留状态。
    analyses: list[dict[str, Any]]

    # 格式化、去重后的知识条目摘要：每个元素符合 article 契约的核心字段，
    # 形如 {"id": "gh-123", "title": "...", "summary": "...", "tags": [...],
    #  "status": "analyzed"}，作为审核与分发的最小输入。
    articles: list[dict[str, Any]]

    # 审核反馈意见：面向下一轮改进的中文要点文本；无反馈时为空字符串。
    review_feedback: str

    # 审核是否通过：True 表示质量达标可进入分发，False 表示需返工或终止。
    review_passed: bool

    # 当前审核循环次数：从 0 开始计数，达到 MAX_REVIEW_ITERATIONS（3）时强制结束。
    iteration: int

    # 是否需要人工复核：审核循环超过上限时置 True，由外部流程转人工处理。
    needs_human_review: bool

    # Token 用量追踪摘要：形如
    # {"calls": 3, "prompt_tokens": 1200, "completion_tokens": 800,
    #  "total_tokens": 2000}，由 accumulate_usage 逐次累加。
    cost_tracker: dict[str, Any]
