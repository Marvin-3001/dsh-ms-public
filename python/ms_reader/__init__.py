"""mzML 读取与 ``.d`` 转换的纯 Python 核心。

对外只有五件事：

* :func:`ms_reader.d_metadata.read_d_metadata` —— 不转换就读 ``.d`` 元数据。
* :func:`ms_reader.converter.convert_d_to_mzml` —— 调 msconvert 转换并校验。
* :func:`ms_reader.mzml_reader.tic_curve` —— 取 TIC。
* :func:`ms_reader.mzml_reader.spectrum_at` —— 取任意保留时间的质谱。
* :class:`ms_reader.service.MsService` —— 上面几件事的组合，供 bridge 与 CLI 用。

本包不包含同位素识别，也不包含任何绘图。
"""

from __future__ import annotations

from .converter import (
    build_filter_args,
    convert_d_to_mzml,
    count_spectra,
    ensure_mzml,
    find_msconvert,
    mzml_output_path,
)
from .d_metadata import read_d_metadata
from .errors import MsError
from .export import write_rows_csv, write_scans_csv, write_spectrum_csv, write_tic_csv
from .mzml_reader import (
    MzmlCache,
    MzmlHandle,
    merge_spectra,
    nearest_index,
    prepare_spectrum,
    scan_overview,
    spectrum_at,
    spectrum_summary,
    summarize_mzml,
    tic_curve,
    top_peaks,
)
from .paths import derived_dir, resolve_output_dir
from .service import MsService

__all__ = [
    "MsError",
    "MsService",
    "MzmlCache",
    "MzmlHandle",
    "build_filter_args",
    "convert_d_to_mzml",
    "count_spectra",
    "derived_dir",
    "ensure_mzml",
    "find_msconvert",
    "merge_spectra",
    "mzml_output_path",
    "nearest_index",
    "prepare_spectrum",
    "read_d_metadata",
    "resolve_output_dir",
    "scan_overview",
    "spectrum_at",
    "spectrum_summary",
    "summarize_mzml",
    "tic_curve",
    "top_peaks",
    "write_rows_csv",
    "write_scans_csv",
    "write_spectrum_csv",
    "write_tic_csv",
]
