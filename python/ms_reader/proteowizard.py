"""定位 ProteoWizard 的命令行工具（msconvert / msaccess）。

单独成模块是为了打断循环依赖：``converter`` 需要用 msaccess 作基准，
``msaccess`` 又需要知道 msconvert 在哪，而两者都要用到默认超时。
"工具在哪" 是独立的一件事，放在这里两边都能 import。

查找与"为什么没找到"分开：:func:`locate_msconvert` 只回答事实（查了哪里、
哪一项命中、来源是什么），不抛异常；:func:`find_msconvert` 把它转成
"要么给出路径、要么抛错"。这样工具层可以在**不报错**的场景下（例如探针）
照样说清环境状态。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
import shutil

from .errors import MsError

# 转换/分析类子进程的默认超时（秒）。
DEFAULT_TIMEOUT_S = 1800.0

#: 安装目录候选根：显示名 → 环境变量名 → 相对该根的子路径
#: （ProteoWizard 默认装在 ``%LOCALAPPDATA%\\Apps`` 下）。
_INSTALL_ROOTS = (
    ("%LOCALAPPDATA%", "LOCALAPPDATA", "Apps"),
    ("%ProgramFiles%", "ProgramFiles", ""),
    ("%ProgramFiles(x86)%", "ProgramFiles(x86)", ""),
)

#: 安装目录里 msconvert 的相对位置（Windows 带 .exe，其它平台不带）。
_INSTALL_PATTERNS = ("ProteoWizard*/msconvert.exe", "ProteoWizard*/msconvert")

STATUS_FOUND = "found"
STATUS_FOUND_IN_INSTALL_DIR = "found_in_install_dir"
STATUS_INSTALL_DIR_WITHOUT_EXE = "install_dir_without_exe"
STATUS_NOT_FOUND = "not_found"
STATUS_EXPLICIT_MISSING = "explicit_missing"

#: 这两个状态表示"能拿到一个可执行的 msconvert"。
_AVAILABLE = frozenset({STATUS_FOUND, STATUS_FOUND_IN_INSTALL_DIR})


@dataclass(frozen=True)
class MSConvertLocation:
    """一次查找的完整结果：结论、来源、以及查过哪里。

    :param status: 五种结论之一（见模块级 ``STATUS_*``）。
    :param path: 命中的可执行文件；未命中为 None。
    :param source: ``explicit`` / ``env`` / ``path`` / ``install-dir``；未命中为 None。
    :param version: 从安装目录名推断的版本；推不出为 None。
    :param searched: 逐项记录"查了哪、中没中"，供诊断文案与调用方读取。
    :param install_dirs: 发现的 ProteoWizard 目录（可能存在但缺 exe）。
    :param attempted: 严格来源（显式参数 / 环境变量）给出的那个路径。
    """

    status: str
    path: Path | None
    source: str | None
    version: str | None
    searched: tuple[dict[str, object], ...] = ()
    install_dirs: tuple[Path, ...] = ()
    attempted: Path | None = None

    @property
    def available(self) -> bool:
        """是否找到了一个可执行的 msconvert。"""

        return self.status in _AVAILABLE

    @property
    def on_path(self) -> bool:
        """命中的是 PATH 上的那一份（而不是安装目录里的）。"""

        return self.source == "path"

    def facts(self) -> dict[str, object]:
        """给工具层与启动日志用的最小事实集（不含 ``searched``）。"""

        return {
            "available": self.available,
            "status": self.status,
            "source": self.source,
            "onPath": self.on_path,
            "version": self.version,
        }


def _version_of(path: Path) -> str | None:
    """从安装目录名推断 ProteoWizard 版本。

    ``msconvert`` 没有 ``--version``（实测 ``unrecognised option``），帮助正文里
    也不带版本号，所以只认目录名 ``ProteoWizard <version> ...``；推不出就返回
    None，绝不猜。
    """

    match = re.search(r"ProteoWizard[ _]([0-9][^\s\\/]*)", str(path))
    return match.group(1) if match else None


def _glob(root: Path, pattern: str) -> list[Path]:
    """列目录；不可读时当作没有，不让查找本身抛异常。"""

    try:
        return sorted(root.glob(pattern))
    except OSError:
        return []


def _install_root_entries():
    """逐个产出 ``(显示名, 根目录)``，只含设了环境变量的根。"""

    for label, env_name, sub in _INSTALL_ROOTS:
        raw = os.environ.get(env_name)
        if not raw:
            continue
        root = Path(raw)
        yield label, (root / sub if sub else root)


def locate_msconvert(explicit: str | Path | None = None) -> MSConvertLocation:
    """查找 msconvert，并把"查过哪里"一并返回；**不抛异常**。

    顺序与严格性沿用既有语义：

    1. 显式给出的路径（工具参数 / 插件配置）；
    2. 环境变量 ``MSCONVERT_PATH``；
    3. ``PATH``；
    4. Windows 上的标准安装目录（``%LOCALAPPDATA%\\Apps``、``Program Files``、
       ``Program Files (x86)``）。

    1、2 是**声明**：给出却不存在时直接判 ``explicit_missing``，不回退到 3、4
    （方案文档 D4=甲）。否则一条错配置会被另一份 msconvert 静默顶替，
    版本 pin 也随之失效。
    """

    searched: list[dict[str, object]] = []
    strict: list[tuple[str, str]] = []
    if explicit is not None and str(explicit).strip() != "":
        strict.append(("explicit", str(explicit)))
    from_env = os.environ.get("MSCONVERT_PATH")
    searched.append({"kind": "env", "name": "MSCONVERT_PATH", "set": bool(from_env)})
    if from_env:
        strict.append(("env", from_env))

    for source, raw in strict:
        candidate = Path(raw).expanduser()
        exists = candidate.is_file()
        searched.append({"kind": source, "value": raw, "found": exists})
        if exists:
            resolved = candidate.resolve()
            return MSConvertLocation(
                STATUS_FOUND, resolved, source, _version_of(resolved), tuple(searched)
            )
        return MSConvertLocation(
            STATUS_EXPLICIT_MISSING, None, source, None, tuple(searched), attempted=candidate
        )

    on_path = shutil.which("msconvert") or shutil.which("msconvert.exe")
    searched.append({"kind": "path", "found": bool(on_path)})
    if on_path:
        resolved = Path(on_path).resolve()
        return MSConvertLocation(
            STATUS_FOUND, resolved, "path", _version_of(resolved), tuple(searched)
        )

    install_dirs: list[Path] = []
    for label, root in _install_root_entries():
        exists = root.is_dir()
        matches: list[Path] = []
        if exists:
            for pattern in _INSTALL_PATTERNS:
                matches.extend(_glob(root, pattern))
        searched.append(
            {"kind": "install-root", "root": label, "exists": exists, "found": bool(matches)}
        )
        if matches:
            chosen = matches[0].resolve()
            return MSConvertLocation(
                STATUS_FOUND_IN_INSTALL_DIR,
                chosen,
                "install-dir",
                _version_of(chosen),
                tuple(searched),
                install_dirs=tuple(sorted({match.parent.resolve() for match in matches})),
            )
        if exists:
            install_dirs.extend(path for path in _glob(root, "ProteoWizard*") if path.is_dir())

    if install_dirs:
        return MSConvertLocation(
            STATUS_INSTALL_DIR_WITHOUT_EXE,
            None,
            None,
            None,
            tuple(searched),
            install_dirs=tuple(install_dirs),
        )
    return MSConvertLocation(STATUS_NOT_FOUND, None, None, None, tuple(searched))


def _searched_summary(location: MSConvertLocation) -> str:
    """把 ``searched`` 压成一句"已查：…"。"""

    parts: list[str] = []
    for item in location.searched:
        kind = item.get("kind")
        if kind == "env":
            parts.append(
                "环境变量 MSCONVERT_PATH（未设置）"
                if not item.get("set")
                else "环境变量 MSCONVERT_PATH"
            )
        elif kind == "path":
            parts.append("PATH")
        elif kind == "install-root":
            parts.append(f"{item.get('root')} 下的 ProteoWizard*/msconvert.exe")
    return "、".join(parts)


def describe_missing(location: MSConvertLocation) -> str:
    """找不到时对人说的话：说清是哪种情况、查过哪里、下一步做什么。"""

    if location.status == STATUS_EXPLICIT_MISSING:
        return (
            f"指定的 msconvert 不存在：{location.attempted}。"
            "不会回退到自动搜索（那会让“这台机器其实没配好”被静默掩盖）。"
            "请改 msconvertPath，或清空它改用自动搜索。"
        )
    if location.status == STATUS_INSTALL_DIR_WITHOUT_EXE:
        directories = "、".join(str(path) for path in location.install_dirs)
        return (
            f"发现 ProteoWizard 目录 {directories}，但里面没有 msconvert.exe："
            "可能安装未完成、被杀软隔离，或只是旧版残留。"
        )
    return (
        f"本机没找到 msconvert。已查：{_searched_summary(location)}。"
        "影响：厂商原始数据的峰读不了 —— ms_convert、ms_spectrum、ms_tic、ms_eic、ms_scans；"
        "Agilent .d 的 ms_probe 仍可用，Thermo .raw 的 ms_probe 还需要 msaccess。"
        "若你确实装过：把 msconvertPath 指向 msconvert.exe（工具参数、插件配置或 "
        "MSCONVERT_PATH 均可）。"
    )


def describe_conversion(location: MSConvertLocation) -> str:
    """给探针 ``conversion.detail`` 用的一句话（不展开 searched）。"""

    return {
        STATUS_FOUND: "msconvert 在 PATH 上",
        STATUS_FOUND_IN_INSTALL_DIR: "msconvert 不在 PATH 上，用的是安装目录里的副本",
        STATUS_INSTALL_DIR_WITHOUT_EXE: "找到 ProteoWizard 目录，但里面没有 msconvert.exe",
        STATUS_EXPLICIT_MISSING: f"指定的 msconvert 不存在：{location.attempted}",
        STATUS_NOT_FOUND: "本机没找到 msconvert",
    }[location.status]


def conversion_warning(location: MSConvertLocation) -> str:
    """探针在"转换不可用"时追加的警告：说清元数据不受影响、峰数据不可用。"""

    if location.status == STATUS_EXPLICIT_MISSING:
        return (
            f"指定的 msconvert 不存在：{location.attempted}：转换不可用，"
            "峰数据（ms_spectrum/ms_tic/ms_eic/ms_scans/ms_convert）都读不了。"
        )
    if location.status == STATUS_INSTALL_DIR_WITHOUT_EXE:
        return (
            "找到 ProteoWizard 目录，但里面没有 msconvert.exe：转换不可用，"
            "峰数据（ms_spectrum/ms_tic/ms_eic/ms_scans/ms_convert）都读不了。"
        )
    return (
        "本机没找到 msconvert：这份 .d 的元数据可以读，但峰数据"
        "（ms_spectrum/ms_tic/ms_eic/ms_scans/ms_convert）都不可用。"
        "错误信息里会列出查过的位置与指路方式。"
    )


def find_msconvert(explicit: str | Path | None = None) -> Path:
    """定位 msconvert 可执行文件。

    查找顺序：显式参数 → ``MSCONVERT_PATH`` 环境变量 → ``PATH`` →
    Windows 上 ProteoWizard 的常见安装位置。

    :param explicit: 调用方直接指定的路径。
    :returns: 可执行文件的绝对路径。
    :raises MsError: 找不到时；消息按"为什么没找到"分四种情况。
    """

    location = locate_msconvert(explicit)
    if location.available and location.path is not None:
        return location.path
    raise MsError("MSCONVERT_NOT_FOUND", describe_missing(location))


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
