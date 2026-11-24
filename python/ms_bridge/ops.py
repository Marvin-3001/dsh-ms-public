"""把 :class:`ms_reader.service.MsService` 暴露成一组命名的操作。

这里只做参数搬运与校验：JS 侧的工具定义负责面向模型的参数校验，
而只有 Python 知道的约束（比如 source_kind 的取值）在这里挡住。
"""

from __future__ import annotations

from typing import Any, Callable

from ms_reader.errors import MsError
from ms_reader.peaks import (
    DEFAULT_MAX_SLICES,
    DEFAULT_OVERVIEW_PPM,
    DEFAULT_TOP_PEAKS,
)
from ms_reader.plotting import DEFAULT_PRESET
from ms_reader.proteowizard import locate_msconvert
from ms_reader.service import (
    DEFAULT_CHROMATOGRAM_LIMIT,
    DEFAULT_CHROMATOGRAM_TOP_N,
    DEFAULT_EIC_TOP_N,
    DEFAULT_METADATA_DEPTH,
    MAX_INLINE_PEAKS,
    MsService,
)

# 常驻 worker 复用同一个服务实例，因而复用 mzML 句柄缓存。
_SERVICE = MsService()


def _require(args: dict[str, Any], key: str, kind: type) -> Any:
    """取出必填参数并检查类型。"""

    if key not in args or args[key] is None:
        raise MsError("MISSING_ARGUMENT", f"缺少必填参数 {key}。")
    value = args[key]
    if not isinstance(value, kind):
        raise MsError(
            "BAD_ARGUMENT_TYPE",
            f"参数 {key} 应为 {kind.__name__}，收到 {type(value).__name__}。",
        )
    return value


def _optional(args: dict[str, Any], key: str, kind: type) -> Any:
    """取出可选参数并检查类型（None 直接放过）。"""

    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, kind):
        raise MsError(
            "BAD_ARGUMENT_TYPE",
            f"参数 {key} 应为 {kind.__name__}，收到 {type(value).__name__}。",
        )
    return value


def _convert_options(args: dict[str, Any]) -> dict[str, Any]:
    """抽出转换相关选项。"""

    return {
        "peak_picking": _optional(args, "peakPicking", str) or "vendor",
        "threshold_mode": _optional(args, "thresholdMode", str),
        "threshold_value": _optional(args, "thresholdValue", (int, float)),
        "threshold_orientation": _optional(args, "thresholdOrientation", str)
        or "most-intense",
        # msconvert 的 int_set。**不在这里填默认值**：None 才能表达"调用方没给"，
        # 而 `build_filter_args` 需要据此判断 peakPicking=none 时该不该拒绝它
        # （那时 msLevel 完全没有作用）。默认的 "1-" 由转换层在开启质心化时解析。
        # 注意它只决定**哪些级数被质心化**，不筛选写出的谱。
        "ms_level": _optional(args, "msLevel", str),
        # 谱表过滤器：**真正丢掉**其它级数的谱（与 ms_level 不是一回事）。
        # 它会让谱数变少，完整性校验据此按级数比对或降级为警告。
        "keep_ms_levels": _optional(args, "keepMsLevels", str),
        # Thermo 的 SIM/SRM 默认只写成色谱；这两个开关让它们变成谱图。
        "sim_as_spectra": bool(args.get("simAsSpectra", False)),
        "srm_as_spectra": bool(args.get("srmAsSpectra", False)),
        "msconvert_path": _optional(args, "msconvertPath", str),
        "timeout_s": float(_optional(args, "timeoutS", (int, float)) or 1800.0),
    }


def _optional_list(args: dict[str, Any], key: str) -> list[float] | None:
    """取出可选的一组数字（例如要标注的保留时间/m/z 列表）。"""

    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(item, (int, float)) and not isinstance(item, bool) for item in value
    ):
        raise MsError(
            "BAD_ARGUMENT_TYPE",
            f"参数 {key} 应为数字数组，收到 {type(value).__name__}。",
        )
    return [float(item) for item in value]


def op_ping(args: dict[str, Any]) -> dict[str, Any]:
    """探活：确认 worker 起得来、pymzML 装得上，并回报 msconvert 是否可定位。

    ``msconvert`` 这一段让 JS 侧在**第一次用到本插件**时就能提醒"本机转不了
    厂商原始数据"，而不必等用户去转换（方案 §6 D2=甲）。它只报事实，不抛错：
    worker 本身在两种情况下都工作正常。
    """

    from ms_reader.pymzml_support import import_pymzml

    pymzml = import_pymzml()
    return {
        "ok": True,
        "pymzmlVersion": str(pymzml.__version__),
        "msconvert": locate_msconvert().facts(),
    }


def op_probe(args: dict[str, Any]) -> dict[str, Any]:
    """读元数据（厂商原始数据不需要先转换）。"""

    return _SERVICE.probe(
        _require(args, "source", str),
        output_dir=_optional(args, "outputDir", str),
        deep=bool(args.get("deep", True)),
        metadata_depth=_optional(args, "metadataDepth", str)
        or DEFAULT_METADATA_DEPTH,
        levels=bool(args.get("levels", False)),
        redact_paths=bool(args.get("redactPaths", True)),
        msconvert_path=_optional(args, "msconvertPath", str),
        timeout_s=_optional(args, "timeoutS", (int, float)),
    )


def op_convert(args: dict[str, Any]) -> dict[str, Any]:
    """厂商原始数据转 mzML。"""

    return _SERVICE.convert(
        _require(args, "source", str),
        output_dir=_optional(args, "outputDir", str),
        overwrite=bool(args.get("overwrite", False)),
        **_convert_options(args),
    )


def op_tic(args: dict[str, Any]) -> dict[str, Any]:
    """提取 TIC。"""

    return _SERVICE.tic(
        _require(args, "source", str),
        output_dir=_optional(args, "outputDir", str),
        source_kind=_optional(args, "sourceKind", str) or "chromatogram",
        mz_min=_optional(args, "mzMin", (int, float)),
        mz_max=_optional(args, "mzMax", (int, float)),
        compare=bool(args.get("compare", True)),
        write_csv=bool(args.get("writeCsv", True)),
        top_n=int(_optional(args, "topN", int) or 10),
        **_convert_options(args),
    )


def op_chromatogram(args: dict[str, Any]) -> dict[str, Any]:
    """列出 mzML 的色谱图，或取其中一条的曲线。

    MRM/SRM、SIM 的 transition 存在 ``chromatogramList`` 里，不在谱图里——所以这个
    操作也能用在"0 张谱"的文件上（那份文件是**完整**的，只是没有谱）。
    """

    return _SERVICE.chromatograms(
        _require(args, "source", str),
        output_dir=_optional(args, "outputDir", str),
        mode=_optional(args, "action", str) or "list",
        chromatogram_id=_optional(args, "chromatogramId", str),
        chromatogram_index=_optional(args, "chromatogramIndex", int),
        limit=int(_optional(args, "limit", int) or DEFAULT_CHROMATOGRAM_LIMIT),
        top_n=int(_optional(args, "topN", int) or DEFAULT_CHROMATOGRAM_TOP_N),
        write_csv=bool(args.get("writeCsv", True)),
        **_convert_options(args),
    )


def op_spectrum(args: dict[str, Any]) -> dict[str, Any]:
    """读取指定保留时间的质谱。"""

    return _SERVICE.spectrum(
        _require(args, "source", str),
        retention_time=float(_require(args, "retentionTimeMin", (int, float))),
        output_dir=_optional(args, "outputDir", str),
        mode=_optional(args, "scanMode", str) or "nearest",
        window_min=float(_optional(args, "windowMin", (int, float)) or 0.05),
        merge=_optional(args, "merge", str) or "sum",
        merge_tolerance=float(_optional(args, "mergeTolerance", (int, float)) or 0.01),
        mz_min=_optional(args, "mzMin", (int, float)),
        mz_max=_optional(args, "mzMax", (int, float)),
        min_intensity=_optional(args, "minIntensity", (int, float)),
        normalize=bool(args.get("normalize", False)),
        top_n=int(_optional(args, "topN", int) or 20),
        write_csv=bool(args.get("writeCsv", True)),
        max_inline_peaks=int(_optional(args, "maxInlinePeaks", int) or MAX_INLINE_PEAKS),
        read_ms_level=_optional(args, "readMsLevel", int),
        **_convert_options(args),
    )


def op_scans(args: dict[str, Any]) -> dict[str, Any]:
    """枚举每个保留时间点。"""

    return _SERVICE.scans(
        _require(args, "source", str),
        output_dir=_optional(args, "outputDir", str),
        stride=int(_optional(args, "stride", int) or 1),
        mz_min=_optional(args, "mzMin", (int, float)),
        mz_max=_optional(args, "mzMax", (int, float)),
        write_csv=bool(args.get("writeCsv", True)),
        max_records_inline=int(_optional(args, "maxRecordsInline", int) or 200),
        **_convert_options(args),
    )


def op_eic(args: dict[str, Any]) -> dict[str, Any]:
    """提取一个离子的 EIC。"""

    return _SERVICE.eic(
        _require(args, "source", str),
        mz=float(_require(args, "mz", (int, float))),
        output_dir=_optional(args, "outputDir", str),
        ppm=_optional(args, "ppm", (int, float)),
        tol_da=_optional(args, "tolDa", (int, float)),
        label=_optional(args, "label", str),
        scan_ms_level=_optional(args, "readMsLevel", int),
        combine=_optional(args, "combine", str) or "sum",
        rt_min=_optional(args, "rtMin", (int, float)),
        rt_max=_optional(args, "rtMax", (int, float)),
        stride=int(_optional(args, "stride", int) or 1),
        top_n=int(_optional(args, "topN", int) or DEFAULT_EIC_TOP_N),
        write_csv=bool(args.get("writeCsv", True)),
        **_convert_options(args),
    )


def op_peaks(args: dict[str, Any]) -> dict[str, Any]:
    """全部扫描 × 全部峰的概览，或按选区导出 5 列长表。"""

    top_peaks = _optional(args, "topPeaks", int)
    max_slices = _optional(args, "maxSlices", int)
    return _SERVICE.peaks(
        _require(args, "source", str),
        mode=_optional(args, "action", str) or "overview",
        output_dir=_optional(args, "outputDir", str),
        scan_ms_level=_optional(args, "readMsLevel", int),
        rt_min=_optional(args, "rtMin", (int, float)),
        rt_max=_optional(args, "rtMax", (int, float)),
        mz_min=_optional(args, "mzMin", (int, float)),
        mz_max=_optional(args, "mzMax", (int, float)),
        min_intensity=_optional(args, "minIntensity", (int, float)),
        min_relative_percent=_optional(args, "minRelativePercent", (int, float)),
        slice_min=_optional(args, "sliceMin", (int, float)),
        max_slices=DEFAULT_MAX_SLICES if max_slices is None else int(max_slices),
        top_peaks=DEFAULT_TOP_PEAKS if top_peaks is None else int(top_peaks),
        overview_ppm=float(
            _optional(args, "overviewPpm", (int, float)) or DEFAULT_OVERVIEW_PPM
        ),
        targets_mz=_optional_list(args, "targetsMz"),
        targets_ppm=_optional(args, "targetsPpm", (int, float)),
        targets_tol_da=_optional(args, "targetsTolDa", (int, float)),
        compress=bool(args.get("compress", False)),
        max_rows_per_file=int(_optional(args, "maxRowsPerFile", int) or 0),
        write_csv=bool(args.get("writeCsv", True)),
        allow_profile=bool(args.get("allowProfile", False)),
        **_convert_options(args),
    )


def op_plot(args: dict[str, Any]) -> dict[str, Any]:
    """把已算好的 TIC / 谱图画成图片（PNG/SVG/PDF）+ sidecar。"""

    style = args.get("style")
    if style is not None and not isinstance(style, dict):
        raise MsError(
            "BAD_ARGUMENT_TYPE",
            f"参数 style 应为对象（键值对），收到 {type(style).__name__}。",
        )
    return _SERVICE.plot(
        _require(args, "source", str),
        kind=_require(args, "kind", str),
        output_dir=_optional(args, "outputDir", str),
        fmt=_optional(args, "format", str) or "png",
        dpi=_optional(args, "dpi", int),
        preset=_optional(args, "preset", str) or DEFAULT_PRESET,
        style=style,
        grid=_optional(args, "grid", bool),
        title=_optional(args, "title", str),
        x_label=_optional(args, "xLabel", str),
        y_label=_optional(args, "yLabel", str),
        source_kind=_optional(args, "sourceKind", str) or "chromatogram",
        mz_min=_optional(args, "mzMin", (int, float)),
        mz_max=_optional(args, "mzMax", (int, float)),
        log_y=bool(args.get("logY", False)),
        marks=_optional_list(args, "markRetentionTimeMin"),
        retention_time=_optional(args, "retentionTimeMin", (int, float)),
        mode=_optional(args, "scanMode", str) or "nearest",
        window_min=float(_optional(args, "windowMin", (int, float)) or 0.05),
        merge=_optional(args, "merge", str) or "sum",
        merge_tolerance=float(
            _optional(args, "mergeTolerance", (int, float)) or 0.01
        ),
        min_intensity=_optional(args, "minIntensity", (int, float)),
        normalize=bool(args.get("normalize", False)),
        label_peaks=_optional_list(args, "labelPeaks"),
        write_csv=bool(args.get("writeCsv", True)),
        read_ms_level=_optional(args, "readMsLevel", int),
        **_convert_options(args),
    )


def op_close(args: dict[str, Any]) -> dict[str, Any]:
    """释放缓存的文件句柄。"""

    _SERVICE.close()
    return {"ok": True}


OPERATIONS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "ping": op_ping,
    "probe": op_probe,
    "convert": op_convert,
    "tic": op_tic,
    "chromatogram": op_chromatogram,
    "spectrum": op_spectrum,
    "scans": op_scans,
    "eic": op_eic,
    "peaks": op_peaks,
    "plot": op_plot,
    "close": op_close,
}
