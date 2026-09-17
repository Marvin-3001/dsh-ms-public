"""定位 ProteoWizard 的命令行工具（msconvert / msaccess）。

单独成模块是为了打断循环依赖：``converter`` 需要用 msaccess 作基准，
``msaccess`` 又需要知道 msconvert 在哪，而两者都要用到默认超时。
"工具在哪" 是独立的一件事，放在这里两边都能 import。
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil

from .errors import MsError

# 转换/分析类子进程的默认超时（秒）。
DEFAULT_TIMEOUT_S = 1800.0


def find_msconvert(explicit: str | Path | None = None) -> Path:
    """定位 msconvert 可执行文件。

    查找顺序：显式参数 → ``MSCONVERT_PATH`` 环境变量 → ``PATH`` →
    Windows 上 ProteoWizard 的常见安装位置。

    :param explicit: 调用方直接指定的路径。
    :returns: 可执行文件的绝对路径。
    :raises MsError: 找不到时。
    """

    candidates: list[Path] = []
    # An explicit path or MSCONVERT_PATH is a deliberate choice: if it is wrong we
    # say so instead of quietly converting with some other msconvert.
    strict: list[Path] = []
    if explicit:
        strict.append(Path(explicit))
    from_env = os.environ.get("MSCONVERT_PATH")
    if from_env:
        strict.append(Path(from_env))
    for candidate in strict:
        if not Path(candidate).is_file():
            raise MsError(
                "MSCONVERT_NOT_FOUND",
                f"指定的 msconvert 不存在：{candidate}。",
            )
        return Path(candidate).resolve()

    on_path = shutil.which("msconvert") or shutil.which("msconvert.exe")
    if on_path:
        candidates.append(Path(on_path))

    # ProteoWizard 默认装在用户目录或 Program Files 下，且带版本号后缀。
    search_roots = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Apps",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")),
    ]
    for root in search_roots:
        if not root.is_dir():
            continue
        for pattern in ("ProteoWizard*/msconvert.exe", "ProteoWizard*/msconvert"):
            candidates.extend(sorted(root.glob(pattern)))

    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).resolve()

    raise MsError(
        "MSCONVERT_NOT_FOUND",
        "找不到 msconvert。请安装 ProteoWizard，或把 msconvert 加入 PATH，"
        "或用 MSCONVERT_PATH 环境变量指向它。",
    )


def find_msaccess(explicit: str | Path | None = None) -> Path:
    """定位 msaccess 可执行文件：它总与 msconvert 一起分发。

    :param explicit: 显式给出 msaccess（或 msconvert）的路径。
    :returns: 可执行文件的绝对路径。
    :raises MsError: 找不到时。
    """

    if explicit:
        candidate = Path(explicit)
        if candidate.name.lower().startswith("msaccess"):
            if candidate.is_file():
                return candidate.resolve()
            raise MsError("MSACCESS_NOT_FOUND", f"指定的 msaccess 不存在：{candidate}")
        msconvert = find_msconvert(candidate)
    else:
        msconvert = find_msconvert()

    for name in ("msaccess.exe", "msaccess"):
        sibling = msconvert.parent / name
        if sibling.is_file():
            return sibling.resolve()

    on_path = shutil.which("msaccess") or shutil.which("msaccess.exe")
    if on_path:
        return Path(on_path).resolve()

    raise MsError(
        "MSACCESS_NOT_FOUND",
        f"在 {msconvert.parent} 下找不到 msaccess。它通常与 msconvert 一起分发，"
        "请确认 ProteoWizard 安装完整。",
    )
