"""HumanFlag Agent：审核循环超限时的人工介入终点。

把当前分析与最后反馈写入 ``knowledge/pending_review/``，并标记
``needs_human_review=True``，供外部流程转人工处理。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _search_path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_search_path) not in sys.path:
        sys.path.insert(0, str(_search_path))

from workflows.state import KBState  # noqa: E402

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
_PENDING_DIR = _REPO_ROOT / "knowledge" / "pending_review"


def _write_json(path: Path, data: Any) -> None:
    """原子写入 JSON 文件。

    Args:
        path: 目标路径。
        data: 可 JSON 序列化的对象。

    Raises:
        OSError: 写入或替换失败。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def human_flag_node(state: KBState) -> dict[str, Any]:
    """审核循环超过上限时的兜底：写入待人工复核目录。

    Args:
        state: 当前工作流状态。

    Returns:
        ``{"needs_human_review": True}``。
    """
    analyses = state.get("analyses") or []
    iteration = int(state.get("iteration") or 0)
    feedback = str(state.get("review_feedback") or "")
    logger.warning("[HumanFlag] 达到 %d 次审核仍未通过", iteration)
    logger.warning("[HumanFlag] 最后反馈: %s", feedback[:200])

    now = datetime.now(_TZ)
    filename = f"pending-{now.strftime('%Y-%m-%d-%H%M%S-%f')}.json"
    filepath = _PENDING_DIR / filename
    payload = {
        "timestamp": now.isoformat(timespec="seconds"),
        "iterations_used": iteration,
        "last_feedback": feedback,
        "analyses": analyses,
    }
    try:
        _write_json(filepath, payload)
    except OSError as exc:
        logger.error("[HumanFlag] 写入待复核文件失败：%s", exc)
    else:
        logger.warning("[HumanFlag] 已保存到 %s", filepath)
    return {"needs_human_review": True}


__all__ = ["human_flag_node"]
