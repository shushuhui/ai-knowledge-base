"""Organizer 节点：过滤阈值由 ``state["plan"]["relevance_threshold"]`` 控制。

策略缺省值与读取逻辑在 :func:`workflows.nodes.organize_node` 中实现，
默认 0.5；本模块提供稳定的整理节点入口。
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from workflows.nodes import organize_node  # noqa: E402

__all__ = ["organize_node"]
