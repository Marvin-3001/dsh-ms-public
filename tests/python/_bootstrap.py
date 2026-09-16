"""让测试在未安装包的情况下也能 import ms_reader。

``python/`` 目录不是 site-packages 的一部分，测试通过这里把它加到 sys.path。
"""

from __future__ import annotations

from pathlib import Path
import sys

_PYTHON_DIR = Path(__file__).resolve().parents[2] / "python"
if str(_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(_PYTHON_DIR))
