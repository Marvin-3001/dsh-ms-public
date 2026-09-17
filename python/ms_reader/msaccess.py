"""用 ProteoWizard 的 ``msaccess`` 取厂商侧的谱图基准。

为什么需要它：转换完整性的判据必须来自**厂商自己**，而不是我们转出来的 mzML。
安捷伦有 ``MSTS.xml`` 可以直接读，但其他厂商没有等价物。``msaccess`` 是
ProteoWizard 自带的另一个工具，能直接读厂商原始数据并输出谱图清单，
因此它是**厂商无关**的基准来源。

实测（本机，Thermo Test Orbitrap 的一份 12.5 MB ``.raw``，42 张 MS1 谱）：

* ``run_summary`` 给出文件级信息：厂商、型号、序列号、采集时间戳、MS1 数、
  MS1 点数的均值/分位、RT 范围。约 5.6 s。
* ``spectrum_table`` 逐谱给出 index、nativeID、msLevel、RT、基峰、TIC。
  用它统计谱图数**按 ms level 完整**——这点很重要：``run_summary`` 只报 MS1 数，
  对含 MS2 的 DDA 数据会低估总谱数。约 5.7 s。
* 两者的 RT 都是**秒**。交叉验证：安捷伦那份 87 谱数据 MinRT=3/MaxRT=89 秒，
  换算成分钟正是 0.046–1.489，与 mzML 一致；Thermo 那份 MaxRT=90 秒 = 1.5 分钟，
  同样与 mzML 的 1.5 分钟吻合。

解析与执行是分开的：:func:`parse_run_summary` 与 :func:`parse_spectrum_table`
是纯函数，可以直接用真实输出文本做测试，不必每次都起子进程。
"""

from __future__ import annotations

import csv
import io
import subprocess
import tempfile
from pathlib import Path
import time

from .errors import MsError
from .proteowizard import DEFAULT_TIMEOUT_S, find_msaccess

# 同一份源数据在 worker 生命周期内只查一次：spectrum_table 在大文件上要数秒。
_CACHE: dict[tuple[str, float], dict[str, object]] = {}


def _run_msaccess(
    source: Path,
    expression: str,
    *,
    output_dir: Path | None,
    msaccess_path: str | Path | None,
    timeout_s: float,
) -> subprocess.CompletedProcess[str]:
    """执行一条 msaccess 分析命令。"""

    executable = find_msaccess(msaccess_path)
    command = [str(executable), str(source)]
    if output_dir is not None:
        command.extend(["-o", str(output_dir)])
    command.extend(["-x", expression])

    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise MsError(
            "MSACCESS_TIMEOUT",
            f"msaccess 执行 '{expression}' 超过 {timeout_s:g} 秒未结束。",
        ) from error
    except OSError as error:
        raise MsError("MSACCESS_FAILED", f"无法启动 msaccess：{error}") from error


def _log_tail(completed: subprocess.CompletedProcess[str], lines: int = 10) -> str:
    """取 msaccess 输出的尾部若干行。"""

    merged = "\n".join(
        part for part in (completed.stdout, completed.stderr) if part
    )
    stripped = [line for line in merged.splitlines() if line.strip()]
    return "\n".join(stripped[-lines:])


def _fingerprint(path: Path) -> tuple[str, float]:
    """缓存键：路径 + 修改时间。"""

    return (str(path.resolve()), path.stat().st_mtime)


def _rows(text: str, delimiter: str) -> list[list[str]]:
    """把一段分隔文本切成行；跳过空行、注释行与表头。"""

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return [
        row
        for row in reader
        if row and any(cell.strip() for cell in row) and not row[0].lstrip().startswith("#")
    ]


def _number(value: str | None) -> float | None:
    """把单元格转成 float；空或非数值返回 None。"""

    if value is None or value.strip() == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def parse_run_summary(text: str) -> dict[str, object]:
    """解析 ``msaccess -x "run_summary delimiter=tab"`` 的输出。

    :param text: 命令的标准输出。
    :returns: 含厂商、型号、序列号、采集时间、MS1 数、RT（秒与分钟）的字典。
    :raises MsError: 输出里没有可用的表头与数据行。
    """

    rows = _rows(text, "\t")
    if len(rows) < 2:
        raise MsError(
            "MSACCESS_BAD_OUTPUT",
            f"msaccess run_summary 的输出无法解析：{text[:200]!r}",
        )

    header = [cell.strip() for cell in rows[0]]
    record = dict(zip(header, [cell.strip() for cell in rows[1]]))
    min_rt_s = _number(record.get("MinRT"))
    max_rt_s = _number(record.get("MaxRT"))
    ms1 = _number(record.get("MS1s"))

    return {
        "vendor": record.get("Vendor") or None,
        "model": record.get("Model") or None,
        "serialNumber": record.get("Serial#") or None,
        "acquiredTime": record.get("Timestamp") or None,
        "filename": record.get("Filename") or None,
        "ms1Count": int(ms1) if ms1 is not None else None,
        "zoomCount": int(_number(record.get("Zooms")) or 0),
        "ms1PointsMean": _number(record.get("MS1 PtsMean")),
        "ms1PointsMax": _number(record.get("MS1 PtsMax")),
        # msaccess 的 RT 单位是秒；同时给出分钟，避免调用方自己换算。
        "rtStartS": min_rt_s,
        "rtEndS": max_rt_s,
        "rtStartMin": None if min_rt_s is None else min_rt_s / 60.0,
        "rtEndMin": None if max_rt_s is None else max_rt_s / 60.0,
    }


def parse_spectrum_table(text: str) -> dict[str, object]:
    """解析 ``msaccess -x "spectrum_table delimiter=tab"`` 的输出。

    :param text: 表格文件的内容（首行通常是 ``# <文件名>`` 注释）。
    :returns: ``{spectrumCount, byMsLevel, analyzers, rtStartS, rtEndS, ...}``。
    :raises MsError: 输出里没有可用的表头与数据行。
    """

    rows = _rows(text, "\t")
    if len(rows) < 2:
        raise MsError(
            "MSACCESS_BAD_OUTPUT",
            "msaccess spectrum_table 没有产出可解析的数据行。",
        )

    header = [cell.strip() for cell in rows[0]]
    level_column = header.index("msLevel") if "msLevel" in header else None
    rt_column = header.index("rt") if "rt" in header else None
    analyzer_column = header.index("analyzer") if "analyzer" in header else None

    by_ms_level: dict[str, int] = {}
    analyzers: set[str] = set()
    retentions: list[float] = []

    for row in rows[1:]:
        if level_column is not None and level_column < len(row):
            # 单元格形如 "ms1"；去掉前缀只留数字，便于分组。
            level = row[level_column].strip().lower().removeprefix("ms") or "?"
            by_ms_level[level] = by_ms_level.get(level, 0) + 1
        if analyzer_column is not None and analyzer_column < len(row):
            analyzer = row[analyzer_column].strip()
            if analyzer:
                analyzers.add(analyzer)
        if rt_column is not None and rt_column < len(row):
            retention = _number(row[rt_column])
            if retention is not None:
                retentions.append(retention)

    return {
        "spectrumCount": len(rows) - 1,
        "byMsLevel": dict(sorted(by_ms_level.items())),
        "analyzers": sorted(analyzers),
        "rtStartS": min(retentions) if retentions else None,
        "rtEndS": max(retentions) if retentions else None,
        "rtStartMin": min(retentions) / 60.0 if retentions else None,
        "rtEndMin": max(retentions) / 60.0 if retentions else None,
    }


def read_run_summary(
    source: str | Path,
    *,
    msaccess_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, object]:
    """读厂商侧的文件级摘要。

    :param source: 厂商原始数据（目录或文件）。
    :param msaccess_path: 显式指定 msaccess。
    :param timeout_s: 超时（秒）。
    :returns: :func:`parse_run_summary` 的结果。
    :raises MsError: msaccess 缺失、执行失败或输出无法解析。
    """

    path = Path(source).expanduser()
    completed = _run_msaccess(
        path,
        "run_summary delimiter=tab",
        output_dir=None,
        msaccess_path=msaccess_path,
        timeout_s=timeout_s,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        raise MsError(
            "MSACCESS_FAILED",
            f"msaccess run_summary 读取 {path.name} 失败"
            f"（退出码 {completed.returncode}）：{_log_tail(completed)}",
        )
    return parse_run_summary(completed.stdout)


def read_spectrum_table(
    source: str | Path,
    *,
    msaccess_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    use_cache: bool = True,
) -> dict[str, object]:
    """读厂商侧的逐谱清单，并汇总出可作基准的谱图数。

    用 ``spectrum_table`` 而不是 ``run_summary``，是因为前者逐谱带 ``msLevel``，
    对含 MS2 的数据也能给出**总**谱数；后者只报 MS1 数。

    :param source: 厂商原始数据（目录或文件）。
    :param msaccess_path: 显式指定 msaccess。
    :param timeout_s: 超时（秒）。
    :param use_cache: 同一文件在 worker 内是否复用上次结果。
    :returns: :func:`parse_spectrum_table` 的结果，外加 ``elapsedS`` 与 ``source``。
    :raises MsError: msaccess 缺失、执行失败或没有产出表格。
    """

    path = Path(source).expanduser()
    key = _fingerprint(path)
    if use_cache and key in _CACHE:
        return _CACHE[key]

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="dsh-ms-msaccess-") as tmp:
        output_dir = Path(tmp)
        completed = _run_msaccess(
            path,
            "spectrum_table delimiter=tab",
            output_dir=output_dir,
            msaccess_path=msaccess_path,
            timeout_s=timeout_s,
        )
        # 产物扩展名随命令而变（spectrum_table 实测是 .tsv），而这是我们自己
        # 刚建的临时目录，所以直接取它写出的任何文件。
        produced = sorted(item for item in output_dir.iterdir() if item.is_file())
        if completed.returncode != 0 or not produced:
            raise MsError(
                "MSACCESS_FAILED",
                f"msaccess spectrum_table 读取 {path.name} 失败"
                f"（退出码 {completed.returncode}）：{_log_tail(completed)}",
            )
        raw_text = produced[0].read_text(encoding="utf-8", errors="replace")

    result = parse_spectrum_table(raw_text)
    result["elapsedS"] = round(time.perf_counter() - started, 2)
    result["source"] = "msaccess spectrum_table"

    if use_cache:
        _CACHE[key] = result
    return result


def clear_cache() -> None:
    """清空进程内缓存（测试用）。"""

    _CACHE.clear()
