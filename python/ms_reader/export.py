"""把大数组写成 CSV，避免把成千上万个峰塞进模型上下文。

实测：一张 6000 峰的质谱全量写成 JSON 约 62 KB，而只回传前 20 个峰不到 400 B。
所以约定是——**完整数据落盘，只把摘要和文件路径回传给模型**。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np

from .paths import ensure_dir


def write_rows_csv(
    path: str | Path,
    header: Sequence[str],
    rows: Iterable[Sequence[object]],
    *,
    float_format: str = "%.6g",
) -> str:
    """写一个通用的 CSV，返回其绝对路径。

    :param path: 目标路径（父目录会自动创建）。
    :param header: 表头。
    :param rows: 数据行。
    :param float_format: 浮点数格式；整数与字符串原样写出。
    :returns: 写出的文件绝对路径。
    """

    target = Path(path)
    ensure_dir(target.parent)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            writer.writerow(
                [
                    float_format % value if isinstance(value, float) else value
                    for value in row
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
    )


def write_spectrum_csv(
    path: str | Path, mz: np.ndarray, intensity: np.ndarray
) -> str:
    """写出一张质谱：``mz,intensity``。"""

    return write_rows_csv(
        path,
        ("mz", "intensity"),
        zip(mz.tolist(), intensity.tolist()),
    )


def write_scans_csv(path: str | Path, records: Sequence[dict[str, object]]) -> str:
    """写出逐扫描点概览。"""

    header = ("scanIndex", "retentionTimeMin", "msLevel", "peakCount", "tic")
    rows = [
        (
            record["scanIndex"],
            record["retentionTimeMin"],
            record["msLevel"],
            record["peakCount"],
            record["tic"],
        )
        for record in records
    ]
    return write_rows_csv(path, header, rows)
