"""厂商原始数据转换与 mzML 读取的纯 Python 核心。

当前支持的输入：**安捷伦 ``.d`` 目录**、**Thermo ``.raw`` 文件**、mzML 文件
（格式按内容识别，见 :mod:`ms_reader.formats`）。

对外主要是这几件事：

* :func:`ms_reader.formats.detect_source_format` —— 认出这是什么格式。
* :func:`ms_reader.d_metadata.read_d_metadata` —— 不转换就读安捷伦 ``.d`` 元数据。
* :func:`ms_reader.msaccess.read_run_summary` —— 读 Thermo 等厂商的文件级摘要。
* :func:`ms_reader.converter.convert_to_mzml` —— 调 msconvert 转换并校验。
* :func:`ms_reader.mzml_reader.tic_curve` —— 取 TIC。
* :func:`ms_reader.mzml_reader.spectrum_at` —— 取任意保留时间的质谱。
* :func:`ms_reader.chromatogram.catalog` —— 列出 ``chromatogramList``（MRM/SIM 的
  transition 就在这里，不在谱图里）。
* :class:`ms_reader.service.MsService` —— 上面几件事的组合，供 bridge 与 CLI 用。

本包不包含同位素识别，也不包含任何绘图。
"""

from __future__ import annotations

from .chromatogram import (
    ChromatogramEntry,
    catalog,
    curve,
    find,
    inline_entries,
)
from .converter import (
    build_filter_args,
    convert_d_to_mzml,
    convert_to_mzml,
    count_spectra,
    ensure_mzml,
    expected_spectra,
    find_msconvert,
    mzml_output_path,
)
from .d_metadata import read_d_metadata
from .errors import MsError
from .export import (
    PEAKS_HEADER,
    PeaksCsvWriter,
    write_chromatogram_catalog_csv,
    write_rows_csv,
    write_scans_csv,
    write_spectrum_csv,
    write_tic_csv,
)
from .formats import (
    SourceFormat,
    detect_source_format,
    is_mzml_input,
    looks_like_thermo_raw,
)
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
from .msaccess import clear_cache as clear_msaccess_cache
from .msaccess import read_run_summary, read_spectrum_table
from .paths import default_output_dir, derived_dir, resolve_output_dir
from .peaks import (
    centroid_inventory,
    centroid_state,
    overview,
    prepare_export,
)
from .proteowizard import find_msaccess
from .service import MsService

__all__ = [
    "ChromatogramEntry",
    "MsError",
    "MsService",
    "MzmlCache",
    "MzmlHandle",
    "PEAKS_HEADER",
    "PeaksCsvWriter",
    "SourceFormat",
    "build_filter_args",
    "catalog",
    "centroid_inventory",
    "centroid_state",
    "clear_msaccess_cache",
    "convert_d_to_mzml",
    "convert_to_mzml",
    "count_spectra",
    "curve",
    "default_output_dir",
    "derived_dir",
    "detect_source_format",
    "ensure_mzml",
    "expected_spectra",
    "find",
    "find_msaccess",
    "find_msconvert",
    "inline_entries",
    "is_mzml_input",
    "looks_like_thermo_raw",
    "merge_spectra",
    "mzml_output_path",
    "nearest_index",
    "overview",
    "prepare_export",
    "prepare_spectrum",
    "read_d_metadata",
    "read_run_summary",
    "read_spectrum_table",
    "resolve_output_dir",
    "scan_overview",
    "spectrum_at",
    "spectrum_summary",
    "summarize_mzml",
    "tic_curve",
    "top_peaks",
    "write_chromatogram_catalog_csv",
    "write_rows_csv",
    "write_scans_csv",
    "write_spectrum_csv",
    "write_tic_csv",
]
