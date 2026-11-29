"""兼容入口：安全模块实现已迁移到仓库根目录 ``tests/security.py``。

保留本文件以便 ``python v3-multi-agent/tests/security.py`` 继续运行。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.security import *  # noqa: E402, F403
from tests.security import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
