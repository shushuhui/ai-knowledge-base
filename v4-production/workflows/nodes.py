"""LangGraph 工作流的节点向后兼容入口。

实现已按职责拆分到各 agent 模块：

- :mod:`workflows.collector` → ``collect_node``
- :mod:`workflows.analyzer` → ``analyze_node``
- :mod:`workflows.organizer` → ``organize_node``
- :mod:`workflows.reviewer` → ``review_node``
- :mod:`workflows.save` → ``save_node``

本模块仅做 re-export，保留旧的导入路径 ``workflows.nodes``。
"""

from __future__ import annotations

from workflows.analyzer import analyze_node
from workflows.collector import collect_node
from workflows.organizer import organize_node
from workflows.reviewer import review_node
from workflows.save import save_node

__all__ = [
    "analyze_node",
    "collect_node",
    "organize_node",
    "review_node",
    "save_node",
]
