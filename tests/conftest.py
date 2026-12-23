"""pytest 全局配置：把仓库根目录加入 sys.path。

直接执行 ``pytest tests/``（console script）时 cwd 不会自动进入 sys.path，
tests/ 下又没有 __init__.py，导致 ``import app`` 失败；这里统一补上仓库根目录，
让测试既支持 ``pytest tests/``，也支持 ``python -m pytest tests/``。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
