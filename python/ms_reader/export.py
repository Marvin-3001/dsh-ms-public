"""把大数组写成 CSV，避免把成千上万个峰塞进模型上下文。

实测：一张数千峰的质谱全量写成 JSON 可达数十 KB，而只回传前 20 个峰不到 400 B。
所以约定是——**完整数据落盘，只把摘要和文件路径回传给模型**。

落盘数值的格式**按列**定，理由见下面三个常量：m/z 是绝对精度量（Da），
强度与 TIC 是跨数量级的量，保留时间有自己的量纲。一个格式串套所有列，
要么在小数位上截断 m/z，要么把强度写成 0。
"""

from __future__ import annotations

import csv
import gzip
import os
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

from .errors import MsError
from .paths import ensure_dir

#: m/z 列：**定点小数**，绝对误差 ≤ 5e-6 Da。
#: 有效数字格式（``%.6g``）在大 m/z 上会截断 —— 实测真实数据最坏相对误差 4.99 ppm。
#: 定点小数的相对误差是 5e-6/mz：m/z 50 处 0.0995 ppm，1000 处 0.005 ppm。
MZ_FORMAT = "%.5f"

#: 强度与 TIC 列：**有效数字**。这两个量跨 6-7 个数量级，定点小数会在
#: ``normalize=True`` 时把非零峰写成 0（实测 ``%.4f`` 把 2.90% 的非零峰写成 0.0000），
#: 那等于宣称此处没有峰，比"精度差一点"严重得多。实测相对误差 < 0.0005 ppm。
INTENSITY_FORMAT = "%.10g"

#: 保留时间列（分钟）：6 位小数 = 60 µs，与 ``scan_overview`` 的 ``round(rt, 6)`` 一致。
#: 不能套用 m/z 的格式：定点位数对应的是 Da，不是分钟。
RETENTION_TIME_FORMAT = "%.6f"


def _resolve_formats(
    header: Sequence[str],
    float_formats: str | Sequence[str | None] | None,
    float_format: str | None,
) -> list[str | None]:
    """把"逐列格式"或"单一格式"归一成与表头等长的列表。

    ``None`` 表示该列不做格式化（整数与字符串本来就直接写出）。
    """

    if float_formats is not None and float_format is not None:
        raise MsError(
            "BAD_FORMAT_SPEC",
            "`float_formats`（逐列）与旧名 `float_format`（单格式）不能同时给出。",
        )
    spec: str | Sequence[str | None] | None = (
        float_formats if float_formats is not None else float_format
    )
    if spec is None:
        spec = INTENSITY_FORMAT
    if isinstance(spec, str):
        return [spec] * len(header)
    resolved = list(spec)
    if len(resolved) != len(header):
        raise MsError(
            "BAD_FORMAT_SPEC",
            f"逐列格式有 {len(resolved)} 项，表头有 {len(header)} 列；两者必须一一对应。",
        )
    for item in resolved:
        if item is not None and not isinstance(item, str):
            raise MsError(
                "BAD_FORMAT_SPEC",
                f"逐列格式只能是格式串或 None，收到 {item!r}。",
            )
    return resolved


def write_rows_csv(
    path: str | Path,
    header: Sequence[str],
    rows: Iterable[Sequence[object]],
    *,
    float_formats: str | Sequence[str | None] | None = None,
    float_format: str | None = None,
) -> str:
    """写一个通用的 CSV，返回其绝对路径。

    :param path: 目标路径（父目录会自动创建）。
    :param header: 表头。
    :param rows: 数据行；每行长度必须与表头一致。
    :param float_formats: 浮点格式化方式，**逐列**（长度必须等于表头列数），
        ``None`` 表示该列不做格式化；也可以直接给一个字符串，套用到所有浮点列。
        缺省用 :data:`INTENSITY_FORMAT`。
    :param float_format: ``float_formats`` 的旧名（单一格式），保留以兼容既有调用。
    :returns: 写出的文件绝对路径。
    :raises MsError: 逐列格式与表头列数不一致、格式不是字符串，或两个格式参数同时给出。
    """

    target = Path(path)
    formats = _resolve_formats(header, float_formats, float_format)
    ensure_dir(target.parent)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            if len(row) != len(formats):
                raise MsError(
                    "BAD_ROW_WIDTH",
                    f"数据行有 {len(row)} 项，表头有 {len(formats)} 列；写出的 CSV 会错位。",
                )
            writer.writerow(
                [
                    formats[index] % value
                    if isinstance(value, float) and formats[index] is not None
                    else value
                    for index, value in enumerate(row)
                ]
            )
    return str(target.resolve())


def write_tic_csv(
    path: str | Path, retention_time: np.ndarray, intensity: np.ndarray
) -> str:
    """写出 TIC 曲线：``retentionTimeMin,intensity``。"""

    return write_rows_csv(
        path,
        ("retentionTimeMin", "intensity"),
        zip(retention_time.tolist(), intensity.tolist()),
        float_formats=(RETENTION_TIME_FORMAT, INTENSITY_FORMAT),
    )


def write_chromatogram_catalog_csv(
    path: str | Path, entries: Sequence[dict[str, object]]
) -> str:
    """写出色谱目录：一条色谱一行，列序固定。

    列是"谁 + 哪条 transition + 什么量"三段：``id``/``type`` 说明这是什么通道；
    ``q1``/``q3``/``collisionEnergy`` 是 MRM/SRM 的三元组（非 MRM 色谱全为空单元格——
    空表示"文件没记这个信息"，**不是** 0）；``intensityUnit`` 说明这条曲线的强度是什么
    物理量（MS 色谱是 detector counts，泵压是 pascal，不能跨色谱相加）。

    ``id`` 里可能带逗号（实测本机 SRM 色谱的 id 形如 ``SRM SIC 87,46``），
    所以必须走 :mod:`csv` 写，不能手工拼字符串。
    """

    header = (
        "index",
        "id",
        "type",
        "typeAccession",
        "intensityUnit",
        "q1",
        "q3",
        "collisionEnergy",
        "polarity",
        "points",
        "rtStartMin",
        "rtEndMin",
        "apexRetentionTimeMin",
        "apexIntensity",
    )
    rows = [
        (
            entry.get("index"),
            entry.get("id"),
            entry.get("type"),
            entry.get("typeAccession"),
            entry.get("intensityUnit"),
            entry.get("q1"),
            entry.get("q3"),
            entry.get("collisionEnergy"),
            entry.get("polarity"),
            entry.get("points"),
            entry.get("rtStartMin"),
            entry.get("rtEndMin"),
            entry.get("apexRetentionTimeMin"),
            entry.get("apexIntensity"),
        )
        for entry in entries
    ]
    return write_rows_csv(
        path,
        header,
        rows,
        # 逐列对齐表头：index / id / type / points / polarity 不是浮点列。
        float_formats=(
            None,
            None,
            None,
            None,
            None,
            MZ_FORMAT,
            MZ_FORMAT,
            INTENSITY_FORMAT,
            None,
            None,
            RETENTION_TIME_FORMAT,
            RETENTION_TIME_FORMAT,
            RETENTION_TIME_FORMAT,
            INTENSITY_FORMAT,
        ),
    )


def write_eic_csv(path: str | Path, rows: Iterable[Sequence[object]]) -> str:
    """写出一条 EIC：固定 9 列，列序固定。

    前五列（``label`` / ``mzCenter`` / ``msLevel`` / ``windowLow`` / ``windowHigh``）在同一条曲线里
    是**常量**，保留它们是为了"拿一个 CSV 就能读懂"它对应哪个离子、哪个窗口、哪一级——代价是文件
    变大，这是刻意的取舍（产物要能被脚本与人都直接读懂）。

    ``windowPeakCount`` 与 ``scanPeakCount`` 是**两个不同的零**：
    ``scanPeakCount == 0`` 表示这张谱没有任何数据点（未测）；
    ``windowPeakCount == 0`` 且 ``scanPeakCount > 0`` 表示测了、但窗口内没有峰。
    """

    header = (
        "label",
        "mzCenter",
        "msLevel",
        "windowLow",
        "windowHigh",
        "retentionTimeMin",
        "intensity",
        "windowPeakCount",
        "scanPeakCount",
    )
    return write_rows_csv(
        path,
        header,
        rows,
        # 逐列对齐表头：label / msLevel / 两个计数列不是浮点列。
        float_formats=(
            None,
            MZ_FORMAT,
            None,
            MZ_FORMAT,
            MZ_FORMAT,
            RETENTION_TIME_FORMAT,
            INTENSITY_FORMAT,
            None,
            None,
        ),
    )


def write_spectrum_csv(
    path: str | Path, mz: np.ndarray, intensity: np.ndarray
) -> str:
    """写出一张质谱：``mz,intensity``。

    m/z 用定点小数、强度用有效数字 —— 见 :data:`MZ_FORMAT` 与 :data:`INTENSITY_FORMAT`。
    """

    return write_rows_csv(
        path,
        ("mz", "intensity"),
        zip(mz.tolist(), intensity.tolist()),
        float_formats=(MZ_FORMAT, INTENSITY_FORMAT),
    )


def _scan_window_text(window: object) -> str | None:
    """把 ``{"lowerLimit": …, "upperLimit": …}`` 压成一个单元格文本。

    CSV 的一个单元格放不下一对数值，而拆成两列会改变列数契约。
    这里写成 ``lower-upper``，缺一端就只写另一端；**没有窗口时返回 None**（空单元格）。
    """

    if not isinstance(window, dict):
        return None
    low = window.get("lowerLimit")
    high = window.get("upperLimit")
    if low is None and high is None:
        return None
    return f"{'' if low is None else format(float(low), '.6g')}-{'' if high is None else format(float(high), '.6g')}"


def write_scans_csv(path: str | Path, records: Sequence[dict[str, object]]) -> str:
    """写出逐扫描点概览。

    列**恒定为这 16 列**（不做"纯 MS1 数据就用 5 列"的自适应——一个工具两种表头会让
    消费者无法只写一个解析器）。母离子那 5 列来自 ``record["precursor"]``：

    * 该键不存在（MS1 / EI 没有母离子，或文件没记录）→ 写**空单元格**。
      空表示"没有这项信息"，**不是 0**。
    * ``collisionEnergy`` 用有效数字格式：它没有固定小数位约定（0 / 2 / 27.5 / 35 都有），
      而 m/z 的定点格式是为"绝对精度"设计的，套在能量上只会多出无意义的尾零。

    最后两列是单点 MS2 的 transition 身份：

    * ``basePeakMz``——该记录**所选峰集**里最强峰的 m/z（与同行的 peakCount / tic 同一视图）；
      空谱留空，**不是 0**。
    * ``transitionId``——``136>94@12`` 形式的**标签**，只在"未过滤峰数 = 1、该峰通过过滤、
      MS2、且 Q1 与碰撞能量都记录在文件里"时才有；其余留空。它是从峰表推出的**形状**，
      不是方法表里的 transition，且只有 6 位有效数字——去重/连接请用
      ``(precursorMz, basePeakMz, collisionEnergy)`` 三列数值。

    末尾 4 列是**扫描条件**（来自 ``record["scan"]``），同样缺项写空单元格：
    ``filterString``（Thermo 的仪器过滤串）、``ionInjectionTime``（毫秒）、
    ``resolvingPower``、``scanWindow``（``lower-upper``，缺一端就只写一端）。
    """

    header = (
        "scanIndex",
        "retentionTimeMin",
        "msLevel",
        "peakCount",
        "tic",
        "precursorMz",
        "precursorCharge",
        "precursorIntensity",
        "collisionEnergy",
        "polarity",
        "basePeakMz",
        "transitionId",
        "filterString",
        "ionInjectionTime",
        "resolvingPower",
        "scanWindow",
    )
    rows = []
    for record in records:
        precursor = record.get("precursor") or {}
        if not isinstance(precursor, dict):
            precursor = {}
        scan = record.get("scan") or {}
        if not isinstance(scan, dict):
            scan = {}
        rows.append(
            (
                record["scanIndex"],
                record["retentionTimeMin"],
                record["msLevel"],
                record["peakCount"],
                record["tic"],
                precursor.get("mz"),
                precursor.get("charge"),
                precursor.get("intensity"),
                precursor.get("collisionEnergy"),
                precursor.get("polarity"),
                record.get("basePeakMz"),
                record.get("transitionId"),
                scan.get("filterString"),
                scan.get("ionInjectionTime"),
                scan.get("resolvingPower"),
                _scan_window_text(scan.get("scanWindow")),
            )
        )
    return write_rows_csv(
        path,
        header,
        rows,
        # 逐列对齐表头：scanIndex / msLevel / peakCount / charge / polarity / transitionId /
        # filterString / scanWindow 不是浮点列。
        float_formats=(
            None,
            RETENTION_TIME_FORMAT,
            None,
            None,
            INTENSITY_FORMAT,
            MZ_FORMAT,
            None,
            INTENSITY_FORMAT,
            INTENSITY_FORMAT,
            None,
            MZ_FORMAT,
            None,
            None,
            INTENSITY_FORMAT,
            INTENSITY_FORMAT,
            None,
        ),
    )


#: 全峰长表的固定列。列序与格式是契约：下游脚本只写一个解析器。
PEAKS_HEADER = ("scanIndex", "retentionTimeMin", "msLevel", "mz", "intensity")


class PeaksCsvWriter:
    """流式写全峰长表：一行一行写，从不把整表留在内存里。

    写 ``<目标>.partial``，**全部成功关闭后**才 :func:`os.replace` 到最终名；
    中途异常时删掉临时文件。这样「最终名存在」等价于「这是一张完整的表」。
    """

    def __init__(self, path: str | Path, *, compress: bool = False) -> None:
        self.path = Path(path)
        self.compress = bool(compress)
        self.partial = self.path.with_name(self.path.name + ".partial")
        self.rows = 0
        self._stream: object | None = None
        self._writer: Any = None

    def __enter__(self) -> "PeaksCsvWriter":
        ensure_dir(self.path.parent)
        if self.compress:
            self._stream = gzip.open(
                self.partial, "wt", encoding="utf-8", newline=""
            )
        else:
            self._stream = self.partial.open("w", encoding="utf-8", newline="")
        self._writer = csv.writer(self._stream)
        self._writer.writerow(PEAKS_HEADER)
        return self

    def write(
        self,
        scan_index: int,
        retention_time: float,
        ms_level: int,
        mz: float,
        intensity: float,
    ) -> None:
        assert self._writer is not None
        self._writer.writerow(
            (
                int(scan_index),
                RETENTION_TIME_FORMAT % float(retention_time),
                int(ms_level),
                MZ_FORMAT % float(mz),
                INTENSITY_FORMAT % float(intensity),
            )
        )
        self.rows += 1

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        if self._stream is not None:
            self._stream.close()  # type: ignore[attr-defined]
        if exc_type is not None:
            self._discard()
            return False
        os.replace(self.partial, self.path)
        return False

    def _discard(self) -> None:
        try:
            self.partial.unlink()
        except FileNotFoundError:
            pass
