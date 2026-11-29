"""Collector 节点：采集数量由 ``state["plan"]["per_source_limit"]`` 控制。

策略缺省值与读取逻辑在 :func:`workflows.nodes.collect_node` 中实现，
默认每源 10 条；本模块提供稳定的采集节点入口。
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from workflows.nodes import collect_node  # noqa: E402

__all__ = ["collect_node"]
