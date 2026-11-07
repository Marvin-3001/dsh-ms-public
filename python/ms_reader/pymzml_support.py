"""pymzML 的延迟导入与 Reader 打开封装。

插件里只有读取 mzML 的功能需要 pymzML，而「读 ``.d`` 元数据」不需要。
把导入集中在这里，缺库时就能给出一句明确的修复建议，
而不是让无关功能一起报 ImportError。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .errors import MsError
from .formats import read_mzml_head


def import_pymzml() -> Any:
    """导入并返回 pymzml 模块。

    :raises MsError: 当前解释器没有安装 pymzML。
    """

    try:
        import pymzml
    except ModuleNotFoundError as error:
        raise MsError(
            "PYMZML_MISSING",
            "当前 Python 解释器没有安装 pymzML，无法读取 mzML。"
            "请用插件自带的 .venv 解释器运行（见插件 README）。",
        ) from error
    return pymzml


def looks_like_mzml(path: Path) -> tuple[bool, str]:
    """粗略判断文件开头是否像 mzML。

    这一步不是洁癖：实测 ``pymzml.run.Reader`` 会**先打开文件再解析**，
    解析失败时抛出异常并把这个已打开的句柄漏掉；在 Windows 上文件会因此
    一直被锁住（WinError 32），后续删除或重写都会失败。
    所以对不像 mzML 的文件直接在这里挡住，不给它制造泄漏的机会。

    判定本身委托给 :func:`ms_reader.formats.read_mzml_head`——"像不像 mzML"
    在插件里只应有一处实现（原先这里与 ``formats`` 各写了一份标记集）。

    :returns: ``(是否像 mzML, 文件开头片段)``。
    """

    return read_mzml_head(path)


def close_reader(reader: Any) -> None:
    """尽力关闭一个 pymzML Reader 及其底层文件句柄。

    ``Reader.close()`` 在正常路径上够用，但底层 ``FileInterface`` 最好一并
    关闭：Windows 上任何一个没关的句柄都会阻止文件被覆盖或删除。
    """

    if reader is None:
        return
    try:
        reader.close()
    except Exception:  # noqa: BLE001 - 关闭失败不应影响调用结果
        pass
    info = getattr(reader, "info", None)
    file_object = info.get("file_object") if isinstance(info, dict) else None
    closer = getattr(file_object, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001
            pass


def open_reader(
    mzml_path: str | Path, *, skip_chromatogram: bool = True
) -> Any:
    """打开一个 mzML 并返回 pymzML Reader。

    返回的对象支持上下文管理器（``with``）与 ``close()``；
    需要确定性释放句柄时请用 :func:`close_reader`。

    :param mzml_path: mzML 文件路径。
    :param skip_chromatogram: 迭代时是否跳过 ``chromatogram`` 元素。默认 True——谱图索引
        那条路必须跳过，否则色谱对象会混进谱图遍历（它们没有 ``scan_time_in_minutes``，
        会被当成坏谱丢掉）。只有"专门读色谱"的调用才传 False，并且**不要**用它建谱图索引。
    :raises MsError: 文件不存在、不像 mzML，或缺 pymzML。
    """

    path = Path(mzml_path)
    if not path.is_file():
        raise MsError("PATH_NOT_FOUND", f"找不到 mzML 文件：{path}")

    plausible, head = looks_like_mzml(path)
    if not plausible:
        raise MsError(
            "NOT_MZML",
            f"{path} 的开头不像 mzML（读到：{head!r}）。"
            "常见原因是转换没有真正完成、文件被截断，或者它根本不是 mzML。"
            "请重新转换，或确认路径指向的是 mzML 文件。",
        )

    pymzml = import_pymzml()
    try:
        return pymzml.run.Reader(
            str(path), skip_chromatogram=bool(skip_chromatogram)
        )
    except Exception as error:  # noqa: BLE001 - pymzML 的解析异常类型不稳定
        raise MsError(
            "MZML_UNREADABLE",
            f"无法解析 mzML 文件 {path}：{type(error).__name__}: {error}",
        ) from error
