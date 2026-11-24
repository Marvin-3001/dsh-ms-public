"""插件的高层能力：probe / convert / tic / spectrum / scans。

这一层把「转换 + 读取 + 落盘 + 摘要」串起来，向上给 bridge（供 DSH 工具调用）
和 CLI 共用。所有方法的返回值都是可直接 JSON 序列化的字典，
**大数组一律落盘，只回传摘要与文件路径**。
"""

from __future__ import annotations

import hashlib
import json
import math
import platform
import time
from datetime import datetime
from pathlib import Path

import numpy as np

from .converter import (
    convert_to_mzml,
    ensure_mzml,
    expected_spectra,
    mzml_output_path,
)
from .chromatogram import catalog, curve, find, inline_entries
from .d_metadata import read_d_metadata
from .method_metadata import read_method
from .redaction import redact_metadata, redact_path
from .eic import extract_eic
from .errors import MsError
from .export import (
    PEAKS_HEADER,
    PeaksCsvWriter,
    write_chromatogram_catalog_csv,
    write_eic_csv,
    write_scans_csv,
    write_spectrum_csv,
    write_tic_csv,
)
from .formats import detect_source_format, is_mzml_input, unsupported_message
from .mzml_metadata import read_mzml_metadata
from .mzml_reader import (
    MzmlCache,
    compare_tic_sources,
    scan_overview,
    spectrum_at,
    spectrum_summary,
    summarize_mzml,
    tic_curve,
)
from .peaks import (
    DEFAULT_MAX_SLICES,
    DEFAULT_OVERVIEW_PPM,
    DEFAULT_TOP_PEAKS,
    overview as peaks_overview,
    prepare_export,
)
from .msaccess import read_metadata as read_msaccess_metadata
from .msaccess import read_run_summary, read_spectrum_table
from .paths import derived_dir, ensure_dir, resolve_output_dir, safe_name
from .plotting import (
    DEFAULT_PRESET,
    OUTPUT_FORMATS,
    RENDERER_VERSION,
    config_dir_for,
    render_spectrum,
    render_tic,
    resolve_preset,
    validate_style,
)
from .proteowizard import conversion_warning, describe_conversion, locate_msconvert

# 一次性内联回传的峰数上限：超过这个数量必须落盘，避免撑爆上下文。
# 这个值与工具 schema 里 `maxInlinePeaks` 声明的默认值必须一致，否则模型看到的
# 是"声称 200、实际按别的数走"的错位。
DEFAULT_TOP_N = 20
MAX_INLINE_PEAKS = 200

#: EIC 回传里内联的最强点数上限。与工具 schema 里 `topN` 声明的默认值必须一致（同一个理由）。
DEFAULT_EIC_TOP_N = 5

#: `ms_chromatogram` 的 `list` 内联条数默认值。工具返回值有 7000 字符的渲染上限，
#: 一条目录项的 JSON（`JSON.stringify(…, null, 2)`，带缩进）约 250 字符，扣掉外壳与
#: warnings 之后 20 条是安全的上限；完整表总是落 CSV。
#: 与工具 schema 里 `limit` 声明的默认值必须一致（同一个理由）。
DEFAULT_CHROMATOGRAM_LIMIT = 20

#: `ms_chromatogram` 的 `get` 内联点数默认值。与工具 schema 里 `topN` 的默认值一致。
DEFAULT_CHROMATOGRAM_TOP_N = 5

#: 厂商摘要里"没有 MS1 谱、时间轴也是 0–0"时给出的采集模式标注。
#: 措辞里带 ``(no MS1 recorded)``：这是一条**推断**，不是厂商字段，不能读成"这就是 MRM"。
MRM_ACQUISITION_MODE = "SRM/MRM (no MS1 recorded)"

#: ``ms_probe`` 的元数据深度。``summary`` 是默认：只给常用字段与计数；
#: ``full`` 才展开设备清单与全部样品字段（两者都仍然有上限）。
METADATA_DEPTHS = ("summary", "full")
DEFAULT_METADATA_DEPTH = "summary"

#: 一次内联回传的元数据条目上限。工具返回值有 7000 字符的渲染上限，
#: 而设备/源文件/样品字段在真实数据上可以分别到 3/8/30 条。
MAX_DEVICES = 8
MAX_SOURCE_FILES = 8
MAX_SAMPLE_FIELDS = 20
MAX_SOFTWARE = 6
MAX_PROCESSING = 6


def _bounded(items: list[object], limit: int) -> tuple[list[object], int]:
    """截断到 ``limit`` 条，并返回被省略的条数（0 表示没有省略）。"""

    if len(items) <= limit:
        return list(items), 0
    return list(items[:limit]), len(items) - limit


def _collapse_locations(
    source_files: list[object], acquisition: dict[str, object]
) -> list[object]:
    """把"每条 sourceFile 都重复同一个 location"提成一条 ``sourceFilesLocation``。

    真实 ``.d`` 的 8 条 sourceFile 全指向同一个 ``AcqData/``：逐条抄一遍既占回传预算，
    又把本机绝对路径重复八次。位置**不一致时不合并**——那说明它们真的在不同目录，
    合并会丢掉"哪个文件在哪"这条信息。
    """

    locations = {
        item["location"]
        for item in source_files
        if isinstance(item, dict)
        and isinstance(item.get("location"), str)
        and item["location"]
    }
    if len(locations) != 1:
        return source_files
    acquisition["sourceFilesLocation"] = locations.pop()
    return [
        {key: value for key, value in item.items() if key != "location"}
        if isinstance(item, dict)
        else item
        for item in source_files
    ]


def _merge_fields(base: dict[str, object], extra: dict[str, object]) -> dict[str, object]:
    """把 ``extra`` 的字段并进 ``base``；**``base`` 已有的键不覆盖**。

    多源命中时先到先得，并把每个字段的来源写进 ``provenance``——这样报告里
    "这个机型是 Devices.xml 写的还是 msaccess 给的"永远答得出来。
    """

    provenance = dict(base.get("provenance") or {})
    extra_provenance = dict(extra.get("provenance") or {})
    for key, value in extra.items():
        if key in ("provenance", "elapsedS") or value in (None, "", [], {}):
            continue
        if key not in base or base[key] in (None, "", [], {}):
            base[key] = value
            if key in extra_provenance:
                provenance[key] = extra_provenance[key]
        elif isinstance(base[key], dict) and isinstance(value, dict):
            merged = dict(base[key])
            for sub, sub_value in value.items():
                if sub not in merged:
                    merged[sub] = sub_value
                    if key in extra_provenance:
                        provenance[key] = extra_provenance[key]
            base[key] = merged
    if provenance:
        base["provenance"] = provenance
    return base


def _msaccess_fragment(parsed: dict[str, object]) -> dict[str, object]:
    """把 :func:`ms_reader.msaccess.parse_metadata` 的结果转成 ``acquisition`` 字段。"""

    fragment = {
        key: value
        for key, value in parsed.items()
        if key not in ("provenance", "elapsedS", "sampleName")
    }
    provenance = dict(parsed.get("provenance") or {})
    provenance.pop("sampleName", None)
    name = parsed.get("sampleName")
    if name:
        fragment["sample"] = {"name": name}
        provenance["sample"] = "msaccess:metadata"
    fragment["provenance"] = provenance
    return fragment


def _write_method_snapshot(source_path: Path, mzml_path: object) -> str:
    """把方法块落成与 mzML 同名的 ``<stem>.method.json``。

    mzML 的文件头**不携带 LC 方法**（梯度、柱温、进样参数只在 ``.d`` 里），所以只归档
    mzML 会把方法丢掉。快照的内容就是 ``ms_probe`` 的 ``method`` 块（含方法文件哈希），
    与 mzML 放在同一目录，Data Availability 里写"mzML + method.json"即可。
    """

    method, _ = read_method(source_path / "AcqData")
    target = Path(str(mzml_path)).with_suffix(".method.json")
    target.write_text(
        json.dumps(
            # 快照会被归档/引用：`source` 只留文件名占位，不写本机目录。
            {"source": redact_path(str(source_path.resolve())), "method": method},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return str(target)


def _append_method_files(
    source_files: list[object], method: object
) -> list[object]:
    """把方法文件补进 ``sourceFiles``，并标出来自方法目录。

    方法文件不在 mzML / ``msaccess`` 声明的源文件里——审计要能回答"方法 XML 在不在
    这份数据的源文件账上"。它们单独追加、**不占**厂商列表的 8 条上限；同名条目
    （``AcqMethod.xml`` 常被 ``msaccess`` 列过）不重复。
    """

    if not isinstance(method, dict):
        return source_files
    provenance = method.get("provenance")
    if not isinstance(provenance, dict):
        return source_files
    known = {
        item.get("name") for item in source_files if isinstance(item, dict)
    }
    extra = [
        {"name": name, "source": "method-dir"}
        for name in provenance
        if name not in known
    ]
    return list(source_files) + extra


def _declared_scan(experiment: dict[str, object]) -> dict[str, object]:
    """一个实验段声明的 MS1 扫描范围与扫描速率（缺的键不出现）。"""

    scan = experiment.get("scan")
    if not isinstance(scan, dict):
        scan = {}
    declared: dict[str, object] = {}
    range_mz = scan.get("rangeMz")
    if isinstance(range_mz, list) and len(range_mz) == 2:
        declared["rangeMz"] = [float(range_mz[0]), float(range_mz[1])]
    rate = scan.get("scanRateHz")
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        declared["scanRateHz"] = float(rate)
    return declared


def _scan_summary(experiments: list[object]) -> dict[str, object]:
    """扫描范围与扫描速率进摘要：多段一致才给单值，不一致给逐段清单。

    扫描范围决定"这份数据能看见什么"——同一个方法名下 20–150 与 50–1000 是两批完全
    不同的数据，而它此前只在 ``full`` 里能看到。取单值的规则与极性/碰撞能相同：摘要只能
    给一个值，而"取第一个"会在多段方法上说出一个不成立的结论；不一致时改给逐段清单。
    """

    per_segment = [
        {"timeSegment": item.get("timeSegment"), **_declared_scan(item)}
        for item in experiments
        if isinstance(item, dict)
    ]
    range_values: list[tuple[float, float]] = []
    rate_values: list[float] = []
    for item in per_segment:
        pair = item.get("rangeMz")
        if isinstance(pair, list) and (pair[0], pair[1]) not in range_values:
            range_values.append((pair[0], pair[1]))
        rate = item.get("scanRateHz")
        if isinstance(rate, float) and rate not in rate_values:
            rate_values.append(rate)

    summary: dict[str, object] = {}
    if len(range_values) == 1:
        summary["scanRangeMz"] = list(range_values[0])
    if len(rate_values) == 1:
        summary["scanRateHz"] = rate_values[0]
    if len(range_values) > 1:
        # 摘要给一个不成立的单值比不给更糟：把每一段自己说的原样列出来。
        summary["scanRangeMzBySegment"] = per_segment
    return summary


def _method_view(method: dict[str, object], depth: str) -> dict[str, object]:
    """``summary`` 只留"能回答方法问题"的几项，``full`` 给完整方法块。

    完整方法块里有整张梯度表（最多 100 条）与每个方法文件的哈希，放进默认摘要会把
    `ms_probe` 的返回推到渲染上限；摘要因此只留：流速、梯度状态与首末、柱温、
    进样体积、极性、碰撞能、MS1 扫描范围与扫描速率，外加文件数与状态。
    """

    if depth == "full":
        return method

    def _dict(value: object) -> dict[str, object]:
        return value if isinstance(value, dict) else {}

    lc = _dict(method.get("lc"))
    pump = _dict(lc.get("pump"))
    column = _dict(lc.get("column"))
    sampler = _dict(lc.get("autosampler"))
    gradient = _dict(pump.get("gradient"))

    summary: dict[str, object] = {}
    for key in ("flowMlPerMin", "gradientStatus"):
        if key in pump:
            summary[key] = pump[key]
    if gradient.get("initial"):
        summary["gradientInitial"] = gradient["initial"]
    timetable = gradient.get("timetable")
    if isinstance(timetable, list) and timetable:
        summary["gradientLast"] = timetable[-1]
    for key in ("leftTempC", "rightTempC"):
        if key in column:
            summary[key] = column[key]
    if "injectionVolumeUl" in sampler:
        summary["injectionVolumeUl"] = sampler["injectionVolumeUl"]

    # MS 那半：极性与碰撞能。多个实验段说法**一致时**才写进摘要——摘要只能给一个值，
    # 而"取第一个"会在多段方法上说出一个不成立的结论；不一致时到 `full` 里看分段。
    experiments = _dict(method.get("ms")).get("experiments")
    if isinstance(experiments, list):
        polarities = {
            item["polarity"]
            for item in experiments
            if isinstance(item, dict) and item.get("polarity")
        }
        if len(polarities) == 1:
            summary["polarity"] = polarities.pop()
        collisions = {
            item["collisionEnergyV"]
            for item in experiments
            if isinstance(item, dict) and "collisionEnergyV" in item
        }
        if len(collisions) == 1:
            summary["collisionEnergyV"] = collisions.pop()
        msms_collisions = {
            value
            for item in experiments
            if isinstance(item, dict)
            for value in [_dict(_dict(item.get("msms")).get("collisionEnergy")).get("eV")]
            if value is not None
        }
        if len(msms_collisions) == 1:
            summary["msmsCollisionEnergyV"] = msms_collisions.pop()
        # 扫描范围/速率：同一个方法名下 20–150 与 50–1000 是两批完全不同的数据，
        # 而它此前只有 `full` 里才有——摘要看不到就得靠读完分段才敢下判断。
        summary.update(_scan_summary(experiments))

    # GC 数据没有 LC 那块，摘要用离子源回答"这是什么离子化"。
    gc = _dict(method.get("gc"))
    if gc.get("ionSource"):
        summary["ionSource"] = gc["ionSource"]

    view: dict[str, object] = {"status": method.get("status")}
    if method.get("msStatus"):
        view["msStatus"] = method["msStatus"]
    if method.get("gcStatus"):
        view["gcStatus"] = method["gcStatus"]
    if method.get("directory"):
        view["directory"] = method["directory"]
    if summary:
        view["summary"] = summary
    provenance = method.get("provenance")
    if isinstance(provenance, dict) and provenance:
        view["files"] = len(provenance)
    return view


def _finish_acquisition(
    result: dict[str, object], depth: str
) -> dict[str, object]:
    """按深度裁剪元数据，保证回传有界；被省略的条目要**报出数量**。"""

    method = result.get("method")
    if isinstance(method, dict) and method:
        result["method"] = _method_view(method, depth)

    acquisition = result.get("acquisition")
    if not isinstance(acquisition, dict) or not acquisition:
        return result

    if depth == "full":
        devices = acquisition.get("devices")
        if isinstance(devices, list):
            kept, omitted = _bounded(devices, MAX_DEVICES)
            acquisition["devices"] = kept
            if omitted:
                acquisition["devicesOmitted"] = omitted
        source_files = acquisition.get("sourceFiles")
        if isinstance(source_files, list):
            kept, omitted = _bounded(source_files, MAX_SOURCE_FILES)
            kept = _collapse_locations(kept, acquisition)
            acquisition["sourceFiles"] = _append_method_files(kept, result.get("method"))
            if omitted:
                acquisition["sourceFilesOmitted"] = omitted
        software = acquisition.get("software")
        if isinstance(software, list):
            kept, omitted = _bounded(software, MAX_SOFTWARE)
            acquisition["software"] = kept
            if omitted:
                acquisition["softwareOmitted"] = omitted
        processing = acquisition.get("dataProcessing")
        if isinstance(processing, list):
            kept, omitted = _bounded(processing, MAX_PROCESSING)
            acquisition["dataProcessing"] = kept
            if omitted:
                acquisition["dataProcessingOmitted"] = omitted
        fields = result.get("sampleFields")
        if isinstance(fields, dict):
            kept, omitted = _bounded(list(fields.items()), MAX_SAMPLE_FIELDS)
            result["sampleFields"] = dict(kept)
            if omitted:
                result["sampleFieldsOmitted"] = omitted
        return result

    for key in ("devices", "sourceFiles"):
        values = acquisition.pop(key, None)
        if isinstance(values, list):
            acquisition[f"{key}Count"] = len(values)
            provenance = acquisition.get("provenance")
            if isinstance(provenance, dict) and key in provenance:
                provenance[f"{key}Count"] = provenance.pop(key)
    software = acquisition.get("software")
    if isinstance(software, list):
        acquisition["software"] = software[:3]
    processing = acquisition.get("dataProcessing")
    if isinstance(processing, list):
        processing = processing[:MAX_PROCESSING]
        acquisition["dataProcessing"] = processing
    fields = result.pop("sampleFields", None)
    if isinstance(fields, dict):
        result["sampleFieldCount"] = len(fields)
    # 摘要里 ``sourceFiles`` 只剩厂商侧计数；方法文件单独报一个数——
    # 两类文件的来源不同（厂商声明 vs 插件从方法目录读到的），不能混成一个。
    method_view = result.get("method")
    if isinstance(method_view, dict) and isinstance(method_view.get("files"), int):
        acquisition["methodFileCount"] = method_view["files"]
    return result


def _level_counts(levels: list[int]) -> dict[str, int]:
    """把逐谱 ms level 列表汇总成 ``{"ms1": n, "ms2": m, "total": t}``。"""

    counts: dict[str, int] = {}
    for level in levels:
        key = f"ms{int(level)}"
        counts[key] = counts.get(key, 0) + 1
    counts["total"] = len(levels)
    return counts


def _canonical(value: object) -> object:
    """把查询参数规范成可稳定比较的形式。

    ``mz_min=100`` 与 ``mz_min=100.0``（JSON 数字解析成 int 还是 float）必须得到
    同一个签名，否则"同一个查询"会因为调用方写整数还是小数而落到两个文件。
    """

    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        if math.isnan(number):
            return "nan"
        if math.isinf(number):
            return "inf" if number > 0 else "-inf"
        return int(number) if number.is_integer() else number
    return value


def _query_digest(payload: dict[str, object]) -> str:
    """查询签名的短摘要：内容不同的查询必然得到不同的文件名。

    只覆盖**决定 CSV 内容**的参数。``top_n`` / ``max_inline_peaks`` / ``write_csv``
    只影响回传给模型的那份摘要，不进签名。
    """

    canonical = {key: _canonical(value) for key, value in payload.items()}
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:8]


def _short_stem(path: Path, limit: int = 24) -> str:
    """给标题用的短文件名：太长就截断。

    `publication` 预设只有 3.5 in 宽，一整条长标题会**被裁掉**（实测：文件名加计数
    就超过图宽）。标题只用来认数据，认得出即可，完整路径在 sidecar 里。
    """

    stem = path.stem or path.name
    return stem if len(stem) <= limit else stem[: limit - 1] + "…"


def _tic_signature(source_kind: str, mz_min: float | None, mz_max: float | None) -> str:
    """TIC 的**数据**签名：只覆盖决定曲线内容的参数。

    ``ms_tic`` 与 ``ms_plot`` 必须用同一个签名——否则同一份查询会得到两个 CSV，
    而它们的内容完全相同。
    """

    return _query_digest({"sourceKind": source_kind, "mzMin": mz_min, "mzMax": mz_max})


def _spectrum_signature(
    retention_time: float,
    mode: str,
    window_min: float,
    merge: str,
    merge_tolerance: float,
    mz_min: float | None,
    mz_max: float | None,
    min_intensity: float | None,
    normalize: bool,
    read_ms_level: int | None = None,
) -> str:
    """质谱的**数据**签名（与 :func:`_tic_signature` 同一理由）。

    ``readMsLevel`` **只在显式给出时**参与签名：同一 RT 上的 MS1 与 MS2 会选中不同扫描，
    不分开会互相覆盖同一个 CSV；而省略级别时必须保持原签名逐字节不变，否则既有调用的
    文件名会全部改名（上一次参数改名就撞过这一点）。
    """

    body: dict[str, object] = {
        "retentionTimeMin": float(retention_time),
        "scanMode": mode,
        "windowMin": window_min,
        "merge": merge,
        "mergeTolerance": merge_tolerance,
        "mzMin": mz_min,
        "mzMax": mz_max,
        "minIntensity": min_intensity,
        "normalize": normalize,
    }
    if read_ms_level is not None:
        body["readMsLevel"] = int(read_ms_level)
    return _query_digest(body)


def _write_query_sidecar(csv_path: Path, payload: dict[str, object]) -> str:
    """把查询快照写到 CSV 旁边（``<csv>.query.json``），返回它的绝对路径。

    没有它，一份 ``eic_mz100.05_1a2b3c4d.csv`` 就**无法自证**它对应哪个 m/z 窗口、哪一级数、
    什么容差——文件名里的签名是哈希，读不出内容。既有工具曾有同样的缺口（结果里没有窗口），
    本工具不重复它。
    """

    target = csv_path.with_suffix(".query.json")
    ensure_dir(target.parent)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return str(target.resolve())


def _is_mzml(path: Path) -> bool:
    """判断输入是不是 mzML。

    委托给 :func:`ms_reader.formats.is_mzml_input`（**扩展名或内容**任一成立）。
    这里曾经是纯扩展名判断，于是"内容是 mzML 但名字不是"的输入会被
    formats 按内容认出来、又被这里判成不支持，最后报出一句
    "被识别为「mzML」，当前不支持读取"。
    """

    return is_mzml_input(path)


def acquisition_mode(
    *,
    ms1_count: int | None,
    rt_start_s: float | None,
    rt_end_s: float | None,
) -> str | None:
    """从 Thermo 厂商摘要推断采集模式；三条事实不齐就不下判断。

    判据要求**同时**成立：

    * ``ms1_count`` 是 ``None`` 或 0——厂商摘要没有给出任何 MS1 谱；
    * 保留时间范围的两端都是 0 或 ``None``——时间轴是空的。

    单独看任何一条都会误判：``ms1_count=None`` 也可能只是这一版 ``msaccess`` 没填
    这个字段（见 README 的"`null` 是字段为空，不是 0"），而 RT 0–0 对一份极短的
    采集也可能成立。所以这里给的是**推断**，返回值里带 ``(no MS1 recorded)``。

    真实的 MRM/SRM 采集在 ``spectrum_table`` 里没有可解析的数据行，``run_summary``
    的 MS1 数与 RT 就长这个样子；反过来，正常的全扫描不会被这条判据命中。
    """

    if ms1_count not in (None, 0):
        return None
    if rt_start_s not in (None, 0) or rt_end_s not in (None, 0):
        return None
    return MRM_ACQUISITION_MODE


class MsService:
    """把转换、读取与落盘串起来的有状态服务。

    实例持有 mzML 句柄缓存，适合常驻 worker 复用。
    """

    def __init__(self, cache: MzmlCache | None = None) -> None:
        self.cache = cache if cache is not None else MzmlCache()

    # -- 内部工具 ---------------------------------------------------------

    def _resolve_mzml(
        self,
        source: str | Path,
        output_dir: str | Path | None,
        convert_options: dict[str, object],
    ) -> tuple[Path, dict[str, object]]:
        """把输入统一成 mzML 路径，必要时先转换。"""

        source_path = Path(source).expanduser()
        if _is_mzml(source_path):
            if not source_path.is_file():
                raise MsError("PATH_NOT_FOUND", f"找不到 mzML 文件：{source_path}")
            return source_path.resolve(), {
                "status": "input-is-mzml",
                "mzmlPath": str(source_path.resolve()),
                "warnings": [],
            }

        outcome = ensure_mzml(source_path, output_dir, **convert_options)
        return Path(str(outcome["mzmlPath"])), outcome

    def _handle(self, source: str | Path, output_dir: str | Path | None, **options: object):
        """解析输入并取出（带索引的）文件句柄。"""

        mzml_path, conversion = self._resolve_mzml(source, output_dir, options)
        return self.cache.get(mzml_path), conversion

    # -- 能力 -------------------------------------------------------------

    def probe(
        self,
        source: str | Path,
        *,
        output_dir: str | Path | None = None,
        deep: bool = True,
        metadata_depth: str = DEFAULT_METADATA_DEPTH,
        levels: bool = False,
        redact_paths: bool = True,
        msconvert_path: str | Path | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, object]:
        """不转换就回答「这个文件里有什么」。

        安捷伦 ``.d`` 走文件自带 XML（瞬时、零依赖），再加一次
        ``msaccess metadata``（msaccess 在时）补电离/分析器；
        Thermo ``.raw`` 走 ``msaccess run_summary`` + ``msaccess metadata``；
        mzML 读文件头（机型/序列号/电离/分析器/软件/样品/时间戳）+ 谱图概况。

        厂商原始数据的结果里还有 ``conversion``：这份数据要拿到"峰"必须转换，
        而这里直接说明此刻能不能转、用哪一份 msconvert（拿不到时不报错，只在
        ``warnings`` 里说一声）。

        :param metadata_depth: ``summary``（默认，常用字段 + 计数）或 ``full``
            （展开设备清单与全部样品字段，仍有上限）。
        :param levels: 为真时额外给出 ``spectrumCounts``。Thermo 走一次
            ``spectrum_table``（实测 5.46 s），所以**默认关闭**。
        :param redact_paths: 为真（默认）时把**数据描述**里的本机路径换成本文件名占位
            （``sample`` / ``sampleFields`` / ``sourceFilesLocation``）；工作流路径
            （``path`` / ``outputDir`` / ``cachedMzml.path``）不动，否则下一步没得接。
        """

        if metadata_depth not in METADATA_DEPTHS:
            raise MsError(
                "BAD_METADATA_DEPTH",
                f"metadataDepth 只能是 {METADATA_DEPTHS} 之一，收到 {metadata_depth!r}。",
            )

        source_path = Path(source).expanduser()
        if not source_path.exists():
            raise MsError("PATH_NOT_FOUND", f"找不到输入路径：{source_path}")

        if _is_mzml(source_path):
            if not source_path.is_file():
                raise MsError("NOT_A_FILE", f"{source_path} 不是文件。")
            result = self._probe_mzml(
                source_path, deep=deep, levels=levels, depth=metadata_depth
            )
            return redact_metadata(result) if redact_paths else result

        source_format = detect_source_format(source_path)
        if source_format.vendor == "agilent":
            metadata = read_d_metadata(source_path)
            self._enrich_agilent(source_path, metadata, msconvert_path, timeout_s)
            if levels:
                # 旁挂 XML 只有总扫描数：**不假装**有逐级计数。
                if metadata.get("scans") is not None:
                    metadata["spectrumCounts"] = {"total": metadata.get("scans")}
        elif source_format.vendor == "thermo":
            metadata = self._thermo_metadata(
                source_path, msconvert_path=msconvert_path, timeout_s=timeout_s
            )
            if levels:
                self._add_thermo_levels(
                    source_path, metadata, msconvert_path, timeout_s
                )
        elif source_format.vendor == "mzml":
            # 兜底：万一上面的 _is_mzml 与这里的内容判定漂移，也按 mzML 读。
            # 绝不产出"被识别为 mzML，当前不支持读取"这种自相矛盾的话。
            return self._probe_mzml(source_path, deep=deep, levels=levels, depth=metadata_depth)
        else:
            raise MsError(
                "UNSUPPORTED_INPUT",
                unsupported_message(source_path, source_format, action="读取"),
            )

        # 这份数据要拿到"峰"就必须先转换：把"转换此刻可不可用"直接放进探针结果，
        # 而不是等用户调 ms_spectrum 才报错（方案 §4.2 B2）。
        # 可用时不追加 warning——每台能用的机器都喊一句会变成噪音；
        # 但来源与是否在 PATH 上仍然写进 conversion 块，避免"静默用了某一份"。
        location = locate_msconvert(msconvert_path)
        metadata["conversion"] = {
            "available": location.available,
            "status": location.status,
            "source": location.source,
            "onPath": location.on_path,
            "detail": describe_conversion(location),
        }
        if not location.available:
            metadata.setdefault("warnings", []).append(conversion_warning(location))

        cached_mzml = mzml_output_path(source_path, output_dir)
        metadata["cachedMzml"] = {
            "path": str(cached_mzml),
            "exists": cached_mzml.exists(),
            "sizeMb": (
                round(cached_mzml.stat().st_size / (1024 * 1024), 2)
                if cached_mzml.exists()
                else None
            ),
        }
        metadata["outputDir"] = str(resolve_output_dir(output_dir))
        result = _finish_acquisition(metadata, metadata_depth)
        return redact_metadata(result) if redact_paths else result

    def _probe_mzml(
        self, source_path: Path, *, deep: bool, levels: bool, depth: str
    ) -> dict[str, object]:
        """mzML 探针：谱图概况 + 文件头元数据。"""

        handle = self.cache.get(source_path)
        summary = summarize_mzml(handle, deep=deep)
        header = read_mzml_metadata(source_path)
        acquisition = header.get("acquisition")
        if isinstance(acquisition, dict) and acquisition:
            summary["acquisition"] = acquisition
        header_warnings = list(header.get("warnings") or [])
        if header_warnings:
            summary["warnings"] = list(
                dict.fromkeys(list(summary.get("warnings") or []) + header_warnings)
            )
        if levels:
            summary["spectrumCounts"] = _level_counts(
                [int(level) for level in handle.ms_levels.tolist()]
            )
        return _finish_acquisition(summary, depth)

    def _msaccess_metadata(
        self,
        source_path: Path,
        msconvert_path: str | Path | None,
        timeout_s: float | None,
        warnings: list[object],
    ) -> dict[str, object] | None:
        """尽力读一次 ``msaccess metadata``；**工具不在时不算失败**。

        msaccess 与 msconvert 同一个安装包：没有它时电离/分析器对 ``.d`` 就是
        读不到（旁挂 XML 里没有）——这条已经由 ``conversion`` 块与
        ``analyzerHint`` 说清了，不再额外喊一句。
        """

        options: dict[str, object] = {"msaccess_path": msconvert_path}
        if timeout_s is not None:
            options["timeout_s"] = timeout_s
        try:
            return read_msaccess_metadata(source_path, **options)  # type: ignore[arg-type]
        except MsError as error:
            if error.code in ("MSACCESS_NOT_FOUND", "MSCONVERT_NOT_FOUND"):
                return None
            warnings.append(
                f"msaccess metadata 读取失败，采集元数据可能不完整：{error.message}"
            )
            return None

    def _enrich_agilent(
        self,
        source_path: Path,
        metadata: dict[str, object],
        msconvert_path: str | Path | None,
        timeout_s: float | None,
    ) -> None:
        """给 Agilent 的 ``acquisition`` 补上 msaccess 才有的电离/分析器。"""

        acquisition = metadata.get("acquisition")
        if not isinstance(acquisition, dict):
            return
        parsed = self._msaccess_metadata(
            source_path,
            msconvert_path,
            timeout_s,
            metadata.setdefault("warnings", []),  # type: ignore[arg-type]
        )
        if parsed:
            _merge_fields(acquisition, _msaccess_fragment(parsed))
        if "analyzers" in acquisition:
            return
        # 没有 msaccess 时才用设备名给一个**标注为推断**的提示：Devices.xml 的
        # Name（SingleQuadrupole / TandemQuadrupole / QTOF）说的是仪器类别，
        # 不等于"分析器"这个字段，所以不写进 analyzers。
        devices = acquisition.get("devices")
        if not isinstance(devices, list):
            return
        for device in devices:
            if isinstance(device, dict) and device.get("role") == "ms" and device.get("name"):
                acquisition["analyzerHint"] = device["name"]
                acquisition.setdefault("provenance", {})[
                    "analyzerHint"
                ] = "devices.xml:name (inferred)"
                return

    def _add_thermo_levels(
        self,
        source_path: Path,
        metadata: dict[str, object],
        msconvert_path: str | Path | None,
        timeout_s: float | None,
    ) -> None:
        """用 ``spectrum_table`` 给出 Thermo 的逐级谱数（要 5 s 量级，按需才做）。"""

        options: dict[str, object] = {"msaccess_path": msconvert_path}
        if timeout_s is not None:
            options["timeout_s"] = timeout_s
        try:
            table = read_spectrum_table(source_path, **options)  # type: ignore[arg-type]
        except MsError as error:
            metadata.setdefault("warnings", []).append(
                f"读逐级谱数失败（{error.code}）：{error.message}"
            )
            return
        counts: dict[str, int] = {}
        for level, count in (table.get("byMsLevel") or {}).items():
            counts[f"ms{level}"] = int(count)
        counts["total"] = int(table.get("spectrumCount") or 0)
        metadata["spectrumCounts"] = counts
        analyzers = table.get("analyzers")
        acquisition = metadata.get("acquisition")
        if isinstance(analyzers, list) and analyzers and isinstance(acquisition, dict):
            acquisition.setdefault("analyzers", analyzers)
            acquisition.setdefault("provenance", {})[
                "analyzers"
            ] = "msaccess:spectrum_table"

    def _thermo_metadata(
        self,
        source_path: Path,
        *,
        msconvert_path: str | Path | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, object]:
        """Thermo ``.raw`` 的文件级元数据（来自 msaccess run_summary）。

        注意 ``ms1Count`` 是 **MS1 谱数**：``run_summary`` 不报 MS2，
        所以对 DDA 数据它不等于总谱数。总谱数由转换时的校验步骤
        （``spectrum_table``）负责，这里不混为一谈。
        """

        options: dict[str, object] = {"msaccess_path": msconvert_path}
        if timeout_s is not None:
            options["timeout_s"] = timeout_s
        summary = read_run_summary(source_path, **options)  # type: ignore[arg-type]

        stat = source_path.stat()
        warnings: list[str] = []
        if summary.get("acquiredTime") is None:
            warnings.append("厂商摘要里没有采集时间。")

        # 一个 null 的 MS1 数加一个 0–0 的时间范围，在任何正常全扫描数据上都不会同时出现。
        # 工具拿到了这两个事实就必须把它们翻译出来：否则用户看到机型与序列号，就已经放心了
        # （实测踩点：MRM/SRM 的 .raw 上原样返回 null / 0..0，warnings=[]）。
        mode = acquisition_mode(
            ms1_count=summary.get("ms1Count"),
            rt_start_s=summary.get("rtStartS"),
            rt_end_s=summary.get("rtEndS"),
        )
        if mode is not None:
            ms1 = summary.get("ms1Count")
            # 0 与 null 分开写：前者是"有字段而且是 0"，后者是"字段为空"，两种含义不同。
            stated = "为空（null）" if ms1 is None else "是 0"
            warnings.append(
                f"厂商摘要里的 MS1 数{stated}，保留时间范围是 0–0：这通常是 SRM/MRM（或 SIM）"
                "采集——每条 transition 写在 chromatogramList 里，谱图只剩一个点。优先走色谱图"
                "路线（ms_chromatogram 取曲线、ms_tic 取 TIC）；确实要谱图请显式传 "
                "srmAsSpectra=true，那会把产物放大一个数量级以上。也可能只是这份数据没有记录 "
                "MS1：如果它本该是全扫描，请核对采集方法。"
            )

        metadata: dict[str, object] = {
            "kind": "thermo-raw",
            "path": str(source_path.resolve()),
            "name": source_path.name,
            "vendor": summary.get("vendor"),
            "model": summary.get("model"),
            "serialNumber": summary.get("serialNumber"),
            "acquiredTime": summary.get("acquiredTime"),
            "filename": summary.get("filename"),
            "ms1Count": summary.get("ms1Count"),
            "ms1PointsMean": summary.get("ms1PointsMean"),
            "ms1PointsMin": summary.get("ms1PointsMin"),
            "ms1PointsQ1": summary.get("ms1PointsQ1"),
            "ms1PointsQ2": summary.get("ms1PointsQ2"),
            "ms1PointsQ3": summary.get("ms1PointsQ3"),
            "ms1PointsMax": summary.get("ms1PointsMax"),
            "chargeCount": summary.get("chargeCount"),
            # msaccess 的 RT 是秒；两个单位都给出，避免调用方猜。
            "rtStartS": summary.get("rtStartS"),
            "rtEndS": summary.get("rtEndS"),
            "rtStartMin": summary.get("rtStartMin"),
            "rtEndMin": summary.get("rtEndMin"),
            "rtAt25PercentBpiS": summary.get("rtAt25PercentBpiS"),
            "rtAt50PercentBpiS": summary.get("rtAt50PercentBpiS"),
            "rtAt75PercentBpiS": summary.get("rtAt75PercentBpiS"),
            "sizeMb": round(stat.st_size / (1024 * 1024), 2),
            "warnings": warnings,
        }
        # 缺的键不出现：推不出采集模式时**不写** `acquisitionMode: null`，
        # 否则"没判断"会看起来像"判断过、结论是没有"。
        if mode is not None:
            metadata["acquisitionMode"] = mode

        # ``acquisition`` 是统一块：run_summary 给机型/序列号/时间戳，
        # ``msaccess metadata``（0.46 s）补电离/分析器/样品/软件/文件内容。
        acquisition: dict[str, object] = {
            "source": "thermo-raw",
            "vendor": summary.get("vendor") or "Thermo Fisher Scientific",
        }
        provenance: dict[str, str] = {}
        for key, value in (
            ("instrumentModel", summary.get("model")),
            ("instrumentSerial", summary.get("serialNumber")),
            ("acquiredAt", summary.get("acquiredTime")),
        ):
            if value:
                acquisition[key] = value
                provenance[key] = "msaccess:run_summary"
        if provenance:
            acquisition["provenance"] = provenance
        parsed = self._msaccess_metadata(
            source_path, msconvert_path, timeout_s, warnings
        )
        if parsed:
            _merge_fields(acquisition, _msaccess_fragment(parsed))
        metadata["acquisition"] = acquisition
        return metadata

    def convert(
        self,
        source: str | Path,
        *,
        output_dir: str | Path | None = None,
        overwrite: bool = False,
        **options: object,
    ) -> dict[str, object]:
        """把厂商原始数据转换成 mzML（输入已是 mzML 时直接回报）。"""

        source_path = Path(source).expanduser()
        if _is_mzml(source_path):
            return {
                "status": "input-is-mzml",
                "mzmlPath": str(source_path.resolve()),
                "message": "输入已经是 mzML，无需转换。",
            }

        outcome = convert_to_mzml(
            source_path, output_dir, overwrite=overwrite, **options  # type: ignore[arg-type]
        )
        outcome["outputDir"] = str(resolve_output_dir(output_dir))
        if detect_source_format(source_path).vendor == "agilent" and outcome.get("mzmlPath"):
            # 转换成功不等于方法被归档：mzML 不带方法，方法只在 .d 里。
            try:
                outcome["methodJsonPath"] = _write_method_snapshot(
                    source_path, outcome["mzmlPath"]
                )
            except OSError as error:
                warnings = list(outcome.get("warnings") or [])  # type: ignore[arg-type]
                warnings.append(
                    f"方法快照没有写成（{error.strerror or error}）："
                    "梯度/柱温只留在原始 .d 里。"
                )
                outcome["warnings"] = warnings
        return outcome

    def tic(
        self,
        source: str | Path,
        *,
        output_dir: str | Path | None = None,
        source_kind: str = "chromatogram",
        mz_min: float | None = None,
        mz_max: float | None = None,
        compare: bool = True,
        write_csv: bool = True,
        top_n: int = 10,
        **options: object,
    ) -> dict[str, object]:
        """提取 TIC，并落盘完整曲线。"""

        if source_kind not in ("chromatogram", "spectra"):
            raise MsError(
                "BAD_TIC_SOURCE",
                f"source_kind 只能是 'chromatogram' 或 'spectra'，收到 {source_kind!r}。",
            )
        handle, conversion = self._handle(source, output_dir, **options)
        try:
            retention_time, intensity, warnings = tic_curve(
                handle, source=source_kind, mz_min=mz_min, mz_max=mz_max
            )
        except MsError as error:
            if source_kind == "spectra" and error.code == "NO_SPECTRA":
                # 调用方已经在 ms_tic 里了，再让它"用 ms_tic 取 TIC"没有意义：
                # 说清是**这次请求的来源**选错，而不是这份文件没东西可读。
                raise MsError(
                    "NO_SPECTRA",
                    f"{error.message}"
                    "（本次请求的 sourceKind='spectra'；这份文件没有谱可求和，"
                    "改用 sourceKind='chromatogram' 就能取到它自带的 TIC。）",
                ) from error
            raise

        apex_index = int(np.argmax(intensity))
        result: dict[str, object] = {
            "source": source_kind,
            "mzmlPath": str(handle.path),
            "pointCount": int(retention_time.size),
            "rtStartMin": float(retention_time.min()),
            "rtEndMin": float(retention_time.max()),
            "maxIntensity": float(intensity.max()),
            "apexRetentionTimeMin": float(retention_time[apex_index]),
            "totalIntensity": float(intensity.sum()),
            "warnings": list(dict.fromkeys(warnings + list(handle.warnings))),
        }

        # 取强度最高的若干个点，给模型一个能直接看的形状。
        count = min(max(1, top_n), retention_time.size)
        order = np.argsort(intensity)[::-1][:count]
        result["topPoints"] = [
            [round(float(retention_time[i]), 6), round(float(intensity[i]), 6)]
            for i in sorted(order.tolist(), key=lambda i: float(retention_time[i]))
        ]

        if compare:
            result["ticComparison"] = compare_tic_sources(handle)

        if conversion.get("warnings"):
            existing = result.get("warnings")
            assert isinstance(existing, list)
            result["warnings"] = existing + [
                str(item) for item in conversion["warnings"]  # type: ignore[index]
            ]

        if write_csv:
            target = (
                derived_dir(output_dir, handle.path)
                / f"tic_{source_kind}_{_tic_signature(source_kind, mz_min, mz_max)}.csv"
            )
            result["csvPath"] = write_tic_csv(target, retention_time, intensity)

        if conversion.get("status") not in (None, "input-is-mzml"):
            result["conversion"] = {
                key: conversion.get(key)
                for key in ("status", "mzmlPath", "elapsedS", "verification")
            }
        return result

    def chromatograms(
        self,
        source: str | Path,
        *,
        output_dir: str | Path | None = None,
        mode: str = "list",
        chromatogram_id: str | None = None,
        chromatogram_index: int | None = None,
        limit: int = DEFAULT_CHROMATOGRAM_LIMIT,
        top_n: int = DEFAULT_CHROMATOGRAM_TOP_N,
        write_csv: bool = True,
        **options: object,
    ) -> dict[str, object]:
        """列出 ``chromatogramList``，或取其中一条的完整曲线。

        MRM/SRM、SIM 这类采集把每条 transition 写成一条色谱：Q1/Q3/CE 挂在色谱上，
        谱图里只剩一个点。所以``list`` 回的目录是"有哪些 transition"，``get`` 回的是
        其中一条的曲线（落 CSV）。

        :param mode: ``list``（默认）或 ``get``。
        :param chromatogram_id: ``get`` 用，比如 ``"SRM SIC 87,46"``。
        :param chromatogram_index: ``get`` 用，0 基；与 id 二选一。
        :param limit: ``list`` 内联条数上限；完整目录总是落 CSV。
        :param top_n: ``get`` 内联的最强点数；完整曲线落 CSV。
        :raises MsError: ``BAD_CHROMATOGRAM_MODE`` / ``CHROMATOGRAM_NOT_FOUND`` /
            ``BAD_CHROMATOGRAM_SELECTOR``。
        """

        if mode not in ("list", "get"):
            raise MsError(
                "BAD_CHROMATOGRAM_MODE",
                f"mode 只能是 'list' 或 'get'，收到 {mode!r}。",
            )

        handle, conversion = self._handle(source, output_dir, **options)
        entries = catalog(handle)

        warnings: list[str] = list(handle.warnings)
        if not entries:
            warnings.append("这份 mzML 里没有色谱图：chromatogramList 不存在或为空。")

        if mode == "list":
            shown = inline_entries(entries, limit)
            result: dict[str, object] = {
                "action": "list",
                "mzmlPath": str(handle.path),
                "spectrumCount": handle.scan_count,
                "chromatogramCount": len(entries),
                "entries": shown,
                "entriesOmitted": max(0, len(entries) - len(shown)),
            }
            if write_csv and entries:
                # 目录内容只取决于文件本身，所以文件名不带参数签名——同一份数据永远是同一个名字。
                target = derived_dir(output_dir, handle.path) / "chromatograms_catalog.csv"
                result["catalogCsvPath"] = write_chromatogram_catalog_csv(
                    target, [entry.to_dict() for entry in entries]
                )
        else:
            entry = find(
                handle, chromatogram_id=chromatogram_id, index=chromatogram_index
            )
            time_axis, intensity = curve(handle, entry)
            result = {
                "action": "get",
                "mzmlPath": str(handle.path),
                **entry.to_dict(),
            }
            count = min(max(1, top_n), int(time_axis.size))
            order = np.argsort(intensity)[::-1][:count]
            result["topPoints"] = [
                [round(float(time_axis[i]), 6), round(float(intensity[i]), 6)]
                for i in sorted(order.tolist(), key=lambda i: float(time_axis[i]))
            ]
            if write_csv:
                signature = _query_digest({"chromatogramId": entry.id})
                target = (
                    derived_dir(output_dir, handle.path)
                    / f"chromatogram_{safe_name(entry.id)}_{signature}.csv"
                )
                # 曲线就是时间×强度两列，和 TIC 同一个形状，直接复用同一个写出函数。
                result["csvPath"] = write_tic_csv(target, time_axis, intensity)
                sidecar: dict[str, object] = {
                    "tool": "ms_chromatogram",
                    "csvPath": str(target.resolve()),
                    "mzml": {
                        "path": str(handle.path),
                        "mtime": handle.source_mtime,
                        "sizeBytes": handle.source_size,
                    },
                    "chromatogram": entry.to_dict(),
                    "columns": ["retentionTimeMin", "intensity"],
                }
                if conversion.get("status") not in (None, "input-is-mzml"):
                    sidecar["conversion"] = {
                        key: conversion.get(key)
                        for key in ("status", "mzmlPath", "elapsedS", "verification")
                    }
                result["csvQueryPath"] = _write_query_sidecar(
                    Path(str(result["csvPath"])), sidecar
                )

        if conversion.get("warnings"):
            warnings.extend(str(item) for item in conversion["warnings"])  # type: ignore[index]
        result["warnings"] = list(dict.fromkeys(warnings))

        if conversion.get("status") not in (None, "input-is-mzml"):
            result["conversion"] = {
                key: conversion.get(key)
                for key in ("status", "mzmlPath", "elapsedS", "verification")
            }
        return result

    def spectrum(
        self,
        source: str | Path,
        *,
        retention_time: float,
        output_dir: str | Path | None = None,
        mode: str = "nearest",
        window_min: float = 0.05,
        merge: str = "sum",
        merge_tolerance: float = 0.01,
        mz_min: float | None = None,
        mz_max: float | None = None,
        min_intensity: float | None = None,
        normalize: bool = False,
        top_n: int = DEFAULT_TOP_N,
        write_csv: bool = True,
        max_inline_peaks: int = MAX_INLINE_PEAKS,
        read_ms_level: int | None = None,
        **options: object,
    ) -> dict[str, object]:
        """读取指定保留时间的质谱图。"""

        handle, conversion = self._handle(source, output_dir, **options)
        raw = spectrum_at(
            handle,
            retention_time,
            mode=mode,
            window_min=window_min,
            merge=merge,
            merge_tolerance=merge_tolerance,
            mz_min=mz_min,
            mz_max=mz_max,
            min_intensity=min_intensity,
            normalize=normalize,
            top_n=top_n,
            level=read_ms_level,
        )
        summary = spectrum_summary(raw, top_n=top_n)
        summary["mzmlPath"] = str(handle.path)
        summary["filters"] = {
            "mzMin": mz_min,
            "mzMax": mz_max,
            "minIntensity": min_intensity,
            "normalize": normalize,
        }
        summary["merge"] = {"method": merge, "toleranceDa": merge_tolerance}

        warnings = list(summary.get("warnings") or [])
        warnings.extend(handle.warnings)
        if conversion.get("warnings"):
            warnings.extend(str(item) for item in conversion["warnings"])  # type: ignore[index]
        summary["warnings"] = list(dict.fromkeys(warnings))

        mz_values = raw["mz"]
        intensity_values = raw["intensity"]
        assert isinstance(mz_values, np.ndarray)
        assert isinstance(intensity_values, np.ndarray)

        if write_csv:
            # 用**原始请求的 RT** 而不是下面那个 4 位小数的标签：rt=1.25001 与
            # 1.25002 的标签相同，但选到的扫描可能不同，签名必须区分它们。
            signature = _spectrum_signature(
                retention_time,
                mode,
                window_min,
                merge,
                merge_tolerance,
                mz_min,
                mz_max,
                min_intensity,
                normalize,
                read_ms_level,
            )
            label = safe_name(f"rt{float(retention_time):.4f}min_{mode}")
            target = (
                derived_dir(output_dir, handle.path) / f"spectrum_{label}_{signature}.csv"
            )
            summary["csvPath"] = write_spectrum_csv(target, mz_values, intensity_values)

        # 峰数不多时允许全量内联；否则只回传 top-N，并说明被省略了多少。
        if mz_values.size and mz_values.size <= max(0, max_inline_peaks):
            summary["allPeaks"] = [
                [round(float(a), 6), round(float(b), 6)]
                for a, b in zip(mz_values.tolist(), intensity_values.tolist())
            ]
        elif mz_values.size:
            summary["omittedPeaks"] = int(mz_values.size - len(summary["topPeaks"]))  # type: ignore[arg-type]

        if conversion.get("status") not in (None, "input-is-mzml"):
            summary["conversion"] = {
                key: conversion.get(key)
                for key in ("status", "mzmlPath", "elapsedS", "verification")
            }
        return summary

    def plot(
        self,
        source: str | Path,
        *,
        kind: str,
        output_dir: str | Path | None = None,
        fmt: str = "png",
        dpi: int | None = None,
        preset: str = DEFAULT_PRESET,
        style: dict[str, object] | None = None,
        grid: bool | None = None,
        title: str | None = None,
        x_label: str | None = None,
        y_label: str | None = None,
        source_kind: str = "chromatogram",
        mz_min: float | None = None,
        mz_max: float | None = None,
        log_y: bool = False,
        marks: list[float] | None = None,
        retention_time: float | None = None,
        mode: str = "nearest",
        window_min: float = 0.05,
        merge: str = "sum",
        merge_tolerance: float = 0.01,
        min_intensity: float | None = None,
        normalize: bool = False,
        label_peaks: list[float] | None = None,
        write_csv: bool = True,
        read_ms_level: int | None = None,
        **options: object,
    ) -> dict[str, object]:
        """把**已经算好的**曲线/峰表画成图，并把"这张图依据什么"落成 sidecar。

        三条不变式：

        * 画什么由 ``kind`` 决定，**取数沿用** :meth:`tic` / :meth:`spectrum` 调的那两个
          函数（``tic_curve`` / ``spectrum_at``），所以图与 CSV 永远是同一批数；
        * 呈现由 ``preset`` + 白名单 ``style`` 决定，**数值一个都不重算**；
        * 每张图必配 ``<图>.plot.json``：PNG 的字节跨 matplotlib 版本/字体不稳定，
          "同一份数据重跑得到同一张图"只能由这份快照兑现。
        """

        # 参数校验全部放在取数之前：为一次错参数去转换一个 1.2 GB 的 .d 不值当。
        if kind not in ("tic", "spectrum"):
            raise MsError(
                "PLOT_BAD_KIND", f"kind 目前只支持 'tic' / 'spectrum'，收到 {kind!r}。"
            )
        if fmt not in OUTPUT_FORMATS:
            raise MsError(
                "PLOT_BAD_FORMAT",
                f"format 只能是 {OUTPUT_FORMATS} 之一，收到 {fmt!r}。",
            )
        preset_values = resolve_preset(preset)
        cleaned_style = validate_style(style)
        effective_dpi = int(preset_values["dpi"]) if dpi is None else int(dpi)
        if not 50 <= effective_dpi <= 600:
            raise MsError(
                "PLOT_BAD_DPI",
                f"dpi 应在 50–600 之间（像素数与文件体积随之平方增长），收到 {effective_dpi}。",
            )
        if kind == "tic" and source_kind not in ("chromatogram", "spectra"):
            raise MsError(
                "BAD_TIC_SOURCE",
                f"sourceKind 只能是 'chromatogram' 或 'spectra'，收到 {source_kind!r}。",
            )
        if kind == "spectrum" and retention_time is None:
            raise MsError(
                "PLOT_MISSING_RETENTION_TIME",
                "kind='spectrum' 时必须给 retentionTimeMin（画哪一张谱由它决定）。",
            )
        # 读级只对谱图有意义；对 TIC 静默忽略会让调用方以为它生效了。
        if kind != "spectrum" and read_ms_level is not None:
            raise MsError(
                "PLOT_LEVEL_NEEDS_SPECTRUM",
                f"readMsLevel 只对 kind='spectrum' 有意义，收到 kind={kind!r}。",
            )

        handle, conversion = self._handle(source, output_dir, **options)
        directory = derived_dir(output_dir, handle.path)
        config_dir = config_dir_for(resolve_output_dir(output_dir))

        if kind == "tic":
            retention_axis, intensity, curve_warnings = tic_curve(
                handle, source=source_kind, mz_min=mz_min, mz_max=mz_max
            )
            if retention_axis.size == 0:
                raise MsError(
                    "PLOT_NOTHING_TO_DRAW",
                    "TIC 取到 0 个点，无法成图；先用 ms_tic 确认这份数据有 TIC。",
                )
            data: dict[str, object] = {
                "source": source_kind,
                "pointCount": int(retention_axis.size),
                "rtStartMin": float(retention_axis.min()),
                "rtEndMin": float(retention_axis.max()),
                "maxIntensity": float(intensity.max()),
                "apexRetentionTimeMin": float(retention_axis[int(np.argmax(intensity))]),
                "totalIntensity": float(intensity.sum()),
            }
            query: dict[str, object] = {
                "kind": "tic",
                "sourceKind": source_kind,
                "mzMin": mz_min,
                "mzMax": mz_max,
            }
            presentation: dict[str, object] = {
                "renderer": RENDERER_VERSION,
                "preset": preset,
                "dpi": effective_dpi,
                "format": fmt,
                "style": cleaned_style,
                "grid": grid,
                "logY": log_y,
                "marks": [float(mark) for mark in marks or []],
                "title": title,
                "xLabel": x_label,
                "yLabel": y_label,
            }
            label = safe_name(f"tic_{source_kind}")
            target = directory / f"{label}_{_query_digest({**query, **presentation})}.{fmt}"
            facts = render_tic(
                retention_axis,
                intensity,
                path=target,
                fmt=fmt,
                dpi=effective_dpi,
                preset_name=preset,
                style=cleaned_style,
                log_y=log_y,
                grid=grid,
                title=title
                or (
                    f"TIC {_short_stem(handle.path)} · {source_kind} · "
                    f"{retention_axis.size} pts"
                ),
                x_label=x_label or "retention time (min)",
                y_label=y_label or "TIC (counts)",
                marks=marks,
                config_dir=config_dir,
            )
            csv_path = (
                write_tic_csv(
                    directory / f"tic_{source_kind}_{_tic_signature(source_kind, mz_min, mz_max)}.csv",
                    retention_axis,
                    intensity,
                )
                if write_csv
                else None
            )
            merged = [
                *curve_warnings,
                *handle.warnings,
                *[str(item) for item in conversion.get("warnings") or []],
            ]
        else:
            raw = spectrum_at(
                handle,
                float(retention_time),  # type: ignore[arg-type]
                mode=mode,
                window_min=window_min,
                merge=merge,
                merge_tolerance=merge_tolerance,
                mz_min=mz_min,
                mz_max=mz_max,
                min_intensity=min_intensity,
                normalize=normalize,
                top_n=DEFAULT_TOP_N,
                level=read_ms_level,
            )
            mz_values = raw["mz"]
            intensities = raw["intensity"]
            assert isinstance(mz_values, np.ndarray)
            assert isinstance(intensities, np.ndarray)
            used_rt = float(raw["usedRetentionTimeMin"])  # type: ignore[arg-type]
            data = {
                "source": "spectrum",
                "retentionTimeMin": used_rt,
                "requestedRetentionTimeMin": float(retention_time),  # type: ignore[arg-type]
                "scanMode": mode,
                "peakCount": int(mz_values.size),
                # 与 ms_spectrum 的摘要**同精度**（它把这些值 round 到 6 位）：
                # 两个工具报同一个查询时，不该一个说 338.3438064564031、另一个说 338.343806。
                "mzMin": round(float(mz_values.min()), 6) if mz_values.size else None,
                "mzMax": round(float(mz_values.max()), 6) if mz_values.size else None,
                "maxIntensity": float(intensities.max()) if intensities.size else 0.0,
                "basePeakMz": (
                    round(float(mz_values[int(np.argmax(intensities))]), 6)
                    if intensities.size
                    else None
                ),
                "totalIntensity": float(intensities.sum()) if intensities.size else 0.0,
                "normalized": bool(raw["normalized"]),
                # sidecar 要能自证"这张图读的是哪一级"；省略级别时不写，保持旧快照形状。
                **({"readMsLevel": read_ms_level} if read_ms_level is not None else {}),
            }
            query = {
                "kind": "spectrum",
                "retentionTimeMin": float(retention_time),  # type: ignore[arg-type]
                "scanMode": mode,
                "windowMin": window_min,
                "merge": merge,
                "mergeTolerance": merge_tolerance,
                "mzMin": mz_min,
                "mzMax": mz_max,
                "minIntensity": min_intensity,
                "normalize": normalize,
                # 产物名由这份 query 的摘要决定：同 RT 的 MS1 与 MS2 若都不带级别就会
                # 互相覆盖（图与 CSV 都会）。只在显式给级别时参与，省略时保持旧名字。
                **({"readMsLevel": read_ms_level} if read_ms_level is not None else {}),
            }
            presentation = {
                "renderer": RENDERER_VERSION,
                "preset": preset,
                "dpi": effective_dpi,
                "format": fmt,
                "style": cleaned_style,
                "grid": grid,
                "normalize": normalize,
                "labelPeaks": [float(value) for value in label_peaks or []],
                "title": title,
                "xLabel": x_label,
                "yLabel": y_label,
            }
            label = safe_name(f"spectrum_rt{float(retention_time):.4f}min_{mode}")
            # CSV 的名字要**与 ms_spectrum 逐字一致**（那里 label 不带 "spectrum_" 前缀），
            # 否则同一个查询会得到两份内容相同、名字不同的表。
            csv_label = safe_name(f"rt{float(retention_time):.4f}min_{mode}")
            target = directory / f"{label}_{_query_digest({**query, **presentation})}.{fmt}"
            facts = render_spectrum(
                mz_values,
                intensities,
                path=target,
                fmt=fmt,
                dpi=effective_dpi,
                preset_name=preset,
                style=cleaned_style,
                grid=grid,
                normalize=normalize,
                title=title
                or (
                    f"Spectrum {used_rt:.2f} min · {_short_stem(handle.path)} · "
                    f"{mz_values.size} peaks"
                ),
                x_label=x_label or "m/z",
                y_label=y_label
                or (
                    "relative intensity (% of base peak)"
                    if normalize
                    else "intensity (counts)"
                ),
                label_peaks=label_peaks,
                config_dir=config_dir,
            )
            csv_path = (
                write_spectrum_csv(
                    directory
                    / (
                        f"spectrum_{csv_label}_"
                        f"{_spectrum_signature(float(retention_time), mode, window_min, merge, merge_tolerance, mz_min, mz_max, min_intensity, normalize, read_ms_level)}"
                        ".csv"
                    ),
                    mz_values,
                    intensities,
                )
                if write_csv
                else None
            )
            merged = [
                *[str(item) for item in raw.get("warnings") or []],
                *handle.warnings,
                *[str(item) for item in conversion.get("warnings") or []],
            ]

        figure = {
            "preset": preset,
            "dpi": effective_dpi,
            "figsizeIn": facts.get("figsizeIn"),
            "widthPx": facts.get("widthPx"),
            "heightPx": facts.get("heightPx"),
            "xLimits": facts.get("xLimits"),
            "yLimits": facts.get("yLimits"),
            "clipped": facts.get("clipped"),
            "fontFile": facts.get("fontFile"),
            "appliedStyle": cleaned_style,
        }
        backend = {
            **{str(key): value for key, value in (facts.get("backend") or {}).items()},  # type: ignore[union-attr]
            "python": platform.python_version(),
        }
        warnings = list(dict.fromkeys(merged))
        result: dict[str, object] = {
            "kind": kind,
            "format": fmt,
            "path": str(target.resolve()),
            "sizeBytes": int(target.stat().st_size),
            "widthPx": facts.get("widthPx"),
            "heightPx": facts.get("heightPx"),
            "dpi": effective_dpi,
            "preset": preset,
            "figure": figure,
            "data": data,
            "mzmlPath": str(handle.path),
            "backend": backend,
            "warnings": warnings,
        }
        if csv_path is not None:
            result["csvPath"] = csv_path

        sidecar = target.parent / f"{target.name}.plot.json"
        sidecar.write_text(
            json.dumps(
                {
                    "tool": "ms_plot",
                    "kind": kind,
                    "format": fmt,
                    "source": {
                        "mzmlPath": str(handle.path),
                        "sizeMb": round(handle.source_size / (1024 * 1024), 2),
                    },
                    "query": query,
                    "presentation": presentation,
                    "data": data,
                    "figure": figure,
                    "backend": backend,
                    "output": {"image": str(target.resolve()), "csv": csv_path},
                    "warnings": warnings,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        result["sidecarPath"] = str(sidecar.resolve())
        return result

    def scans(
        self,
        source: str | Path,
        *,
        output_dir: str | Path | None = None,
        stride: int = 1,
        mz_min: float | None = None,
        mz_max: float | None = None,
        write_csv: bool = True,
        max_records_inline: int = 200,
        **options: object,
    ) -> dict[str, object]:
        """枚举每个保留时间点的质谱概况（峰数、逐谱 TIC）。"""

        handle, conversion = self._handle(source, output_dir, **options)
        overview = scan_overview(
            handle, mz_min=mz_min, mz_max=mz_max, stride=stride
        )
        records = overview.pop("records")
        assert isinstance(records, list)

        result: dict[str, object] = {
            "mzmlPath": str(handle.path),
            **overview,
        }
        if len(records) <= max(0, max_records_inline):
            result["records"] = records
        else:
            # 只内联等间隔抽样的若干条，完整的在 CSV 里。
            # 步长必须向上取整：60 条记录配 50 条上限时，floor 会得到步长 1，
            # 结果一条都没被裁掉。
            cap = max(1, max_records_inline)
            step = max(1, -(-len(records) // cap))
            result["records"] = records[::step]
            result["recordsOmitted"] = len(records) - len(result["records"])

        # 转换的警告与 `ms_tic` / `ms_spectrum` / `ms_eic` 同口径：并进顶层 `warnings`
        # （去重保序）。同一个转换结果换个工具读，不该少几条警告。
        if conversion.get("warnings"):
            existing = result.get("warnings")
            assert isinstance(existing, list)
            merged = [*existing, *(str(item) for item in conversion["warnings"])]
            result["warnings"] = list(dict.fromkeys(merged))

        if write_csv:
            signature = _query_digest(
                {"stride": stride, "mzMin": mz_min, "mzMax": mz_max}
            )
            target = derived_dir(output_dir, handle.path) / f"scans_{signature}.csv"
            result["csvPath"] = write_scans_csv(target, records)

        if conversion.get("status") not in (None, "input-is-mzml"):
            result["conversion"] = {
                key: conversion.get(key)
                for key in ("status", "mzmlPath", "elapsedS", "verification")
            }
        return result

    def peaks(
        self,
        source: str | Path,
        *,
        mode: str = "overview",
        output_dir: str | Path | None = None,
        scan_ms_level: int | None = None,
        rt_min: float | None = None,
        rt_max: float | None = None,
        mz_min: float | None = None,
        mz_max: float | None = None,
        min_intensity: float | None = None,
        min_relative_percent: float | None = None,
        slice_min: float | None = None,
        max_slices: int = DEFAULT_MAX_SLICES,
        top_peaks: int = DEFAULT_TOP_PEAKS,
        overview_ppm: float = DEFAULT_OVERVIEW_PPM,
        targets_mz: list[float] | None = None,
        targets_ppm: float | None = None,
        targets_tol_da: float | None = None,
        compress: bool = False,
        max_rows_per_file: int = 0,
        write_csv: bool = True,
        allow_profile: bool = False,
        **options: object,
    ) -> dict[str, object]:
        """全部扫描 × 全部峰的「概览」与「选区导出」。

        ``mode="overview"``（默认）只读：一遍流式遍历后回一屏切片摘要，
        并落一个约 10 KB 的 ``peaks_overview_*.json`` 快照；不写大文件。
        ``mode="export"`` 把选中的峰流式写成 5 列 CSV（可选 gzip / 分卷）。

        两者都遵守：不扣背景、逐谱判定 centroid/profile、多级不猜。
        """

        if mode not in ("overview", "export"):
            raise MsError(
                "BAD_ARGUMENT",
                f"mode 只能是 'overview' 或 'export'，收到 {mode!r}。",
            )
        if isinstance(scan_ms_level, bool):
            raise MsError("BAD_MS_LEVEL", "readMsLevel 必须是整数（1 = MS1，2 = MS2）。")
        if scan_ms_level is not None:
            scan_ms_level = int(scan_ms_level)
        if rt_min is not None and rt_max is not None and float(rt_min) > float(rt_max):
            raise MsError(
                "BAD_ARGUMENT",
                f"rtMin（{rt_min}）不能大于 rtMax（{rt_max}）。",
            )
        if mz_min is not None and mz_max is not None and float(mz_min) > float(mz_max):
            raise MsError(
                "BAD_ARGUMENT",
                f"mzMin（{mz_min}）不能大于 mzMax（{mz_max}）。",
            )
        if min_intensity is not None and float(min_intensity) < 0:
            raise MsError("BAD_ARGUMENT", "minIntensity 不能是负数。")
        if min_relative_percent is not None and not (
            0.0 <= float(min_relative_percent) <= 100.0
        ):
            raise MsError("BAD_ARGUMENT", "minRelativePercent 必须在 0–100 之间。")
        if int(max_slices) < 1:
            raise MsError("BAD_ARGUMENT", "maxSlices 至少为 1。")
        if int(top_peaks) < 0:
            raise MsError("BAD_ARGUMENT", "topPeaks 不能是负数。")
        if float(overview_ppm) <= 0:
            raise MsError("BAD_ARGUMENT", "overviewPpm 必须是正数。")
        if int(max_rows_per_file) < 0:
            raise MsError("BAD_ARGUMENT", "maxRowsPerFile 不能是负数。")
        if targets_ppm is not None and float(targets_ppm) <= 0:
            raise MsError("BAD_ARGUMENT", "targetsPpm 必须是正数。")
        if targets_tol_da is not None and float(targets_tol_da) <= 0:
            raise MsError("BAD_ARGUMENT", "targetsTolDa 必须是正数。")

        handle, conversion = self._handle(source, output_dir, **options)
        if mode == "overview":
            if targets_mz or compress or int(max_rows_per_file):
                raise MsError(
                    "BAD_ARGUMENT",
                    "targetsMz / compress / maxRowsPerFile 只用于 mode='export'；"
                    "概览不落大文件。",
                )
            result = peaks_overview(
                handle,
                scan_ms_level=scan_ms_level,
                rt_min=rt_min,
                rt_max=rt_max,
                mz_min=mz_min,
                mz_max=mz_max,
                min_intensity=min_intensity,
                min_relative_percent=min_relative_percent,
                slice_min=slice_min,
                max_slices=int(max_slices),
                top_peaks=int(top_peaks),
                overview_ppm=float(overview_ppm),
                allow_profile=bool(allow_profile),
            )
            self._attach_file_content(result, handle)
            warnings = list(result.get("warnings") or [])
            warnings.extend(handle.warnings)
            warnings.extend(str(item) for item in conversion.get("warnings") or [])
            result["warnings"] = list(dict.fromkeys(warnings))
            result["mode"] = "overview"
            result["query"] = {
                "action": "overview",
                "readMsLevel": scan_ms_level,
                "rtMin": rt_min,
                "rtMax": rt_max,
                "mzMin": mz_min,
                "mzMax": mz_max,
                "minIntensity": min_intensity,
                "minRelativePercent": min_relative_percent,
                "sliceMin": slice_min,
                "maxSlices": int(max_slices),
                "topPeaks": int(top_peaks),
                "overviewPpm": float(overview_ppm),
                "allowProfile": bool(allow_profile),
            }
            signature = _query_digest(result["query"])  # type: ignore[arg-type]
            target = (
                derived_dir(output_dir, handle.path)
                / f"peaks_overview_{signature}.json"
            )
            ensure_dir(target.parent)
            payload = {
                "query": result["query"],
                "source": {
                    "path": str(handle.path),
                    "mtime": handle.source_mtime,
                    "size": handle.source_size,
                    "scans": handle.scan_count,
                },
                "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
                "conversion": self._conversion_block(conversion),
                "result": result,
            }
            target.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            result["overviewPath"] = str(target.resolve())
            self._attach_conversion(result, conversion)
            return result

        plan, batches = prepare_export(
            handle,
            scan_ms_level=scan_ms_level,
            rt_min=rt_min,
            rt_max=rt_max,
            mz_min=mz_min,
            mz_max=mz_max,
            min_intensity=min_intensity,
            min_relative_percent=min_relative_percent,
            targets=targets_mz,
            targets_ppm=targets_ppm,
            targets_tol_da=targets_tol_da,
            allow_profile=bool(allow_profile),
        )
        plan_result: dict[str, object] = {"centroid": plan.centroid}
        self._attach_file_content(plan_result, handle)

        query = {
            "action": "export",
            "readMsLevel": plan.scan_ms_level,
            "rtMin": rt_min,
            "rtMax": rt_max,
            "mzMin": mz_min,
            "mzMax": mz_max,
            "minIntensity": min_intensity,
            "minRelativePercent": min_relative_percent,
            "targetsMz": list(targets_mz or []),
            "targetsPpm": targets_ppm,
            "targetsTolDa": targets_tol_da,
            "compress": bool(compress),
            "maxRowsPerFile": int(max_rows_per_file),
            "writeCsv": bool(write_csv),
            "allowProfile": bool(allow_profile),
        }
        signature = _query_digest(query)
        suffix = ".csv.gz" if compress else ".csv"
        base = f"peaks_{signature}"
        max_rows = int(max_rows_per_file)
        parts: list[dict[str, object]] = []
        writer: PeaksCsvWriter | None = None
        part_rows = 0
        rows = 0
        peaks_read = 0
        peaks_above = 0
        scans_decoded = 0
        scans_with_rows = 0
        rt_written: list[float] | None = None
        top_rows: list[tuple[float, float, float]] = []
        started = time.perf_counter()

        def open_part() -> None:
            nonlocal writer, part_rows
            index = len(parts) + 1
            label = f"_p{index:03d}" if max_rows > 0 else ""
            target = (
                derived_dir(output_dir, handle.path) / f"{base}{label}{suffix}"
            )
            writer = PeaksCsvWriter(target, compress=bool(compress))
            writer.__enter__()
            part_rows = 0
            parts.append(
                {
                    "part": index,
                    "csvPath": str(target.resolve()),
                    "rows": 0,
                }
            )

        def close_part(error: BaseException | None = None) -> None:
            nonlocal writer
            if writer is None:
                return
            if error is None:
                writer.__exit__(None, None, None)
            else:
                writer.__exit__(type(error), error, error.__traceback__)
            parts[-1]["rows"] = writer.rows
            writer = None

        try:
            for batch in batches:
                scans_decoded += 1
                peaks_read += batch.decoded_peaks
                peaks_above += batch.peaks_above_1pct
                if batch.mz.size:
                    scans_with_rows += 1
                    if rt_written is None:
                        rt_written = [
                            float(batch.retention_time),
                            float(batch.retention_time),
                        ]
                    else:
                        rt_written[0] = min(rt_written[0], float(batch.retention_time))
                        rt_written[1] = max(rt_written[1], float(batch.retention_time))
                for mz_value, intensity_value in zip(
                    batch.mz.tolist(), batch.intensity.tolist()
                ):
                    if write_csv:
                        if writer is None:
                            open_part()
                        elif max_rows > 0 and part_rows >= max_rows:
                            close_part()
                            open_part()
                        assert writer is not None
                        writer.write(
                            batch.scan_index,
                            batch.retention_time,
                            batch.ms_level,
                            mz_value,
                            intensity_value,
                        )
                        part_rows += 1
                    rows += 1
                    if len(top_rows) < 5 or intensity_value > top_rows[-1][0]:
                        top_rows.append(
                            (
                                float(intensity_value),
                                float(mz_value),
                                float(batch.retention_time),
                            )
                        )
                        top_rows.sort(key=lambda item: item[0], reverse=True)
                        del top_rows[5:]
        except BaseException as error:  # noqa: BLE001 - 交给上层，但要先删 .partial
            close_part(error)
            raise
        else:
            if write_csv and writer is None and not parts:
                # 空结果也要有一张只有表头的表：这样「查过、确实没有」可复核。
                open_part()
            close_part()

        elapsed = time.perf_counter() - started
        coverage: dict[str, object] = {
            "subset": plan.subset,
            "scansTotal": plan.scans_total,
            "scansInWindow": plan.scans_in_window,
            "scansDecoded": scans_decoded,
            "scansWithRows": scans_with_rows,
            "rtRangeRequested": [rt_min, rt_max],
            "rtRangeWritten": rt_written,
            "mzRanges": (
                [[mz_min, mz_max]] if (mz_min is not None or mz_max is not None) else None
            ),
            "targets": list(targets_mz or []),
            "peaksRead": peaks_read,
            # 跳过扫描时 `peaksTotal` 必须是 null：窗外没解码，"总峰数"不存在。
            "peaksTotal": None if plan.rt_filtered else peaks_read,
            "peaksWritten": rows if write_csv else 0,
        }
        for part in parts:
            csv_path = Path(str(part["csvPath"]))
            sidecar = Path(str(csv_path) + ".query.json")
            payload = {
                "query": query,
                "columns": list(PEAKS_HEADER),
                "rowOrder": "scanIndex ascending; peaks keep the file's own order",
                "source": {
                    "path": str(handle.path),
                    "mtime": handle.source_mtime,
                    "size": handle.source_size,
                },
                "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
                "coverage": coverage,
                "part": part["part"],
                "partsTotal": len(parts),
                "centroid": plan.centroid,
                "conversion": self._conversion_block(conversion),
            }
            sidecar.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            part["queryPath"] = str(sidecar.resolve())
            part["bytes"] = csv_path.stat().st_size if csv_path.exists() else 0

        warnings = list(handle.warnings)
        warnings.extend(str(item) for item in conversion.get("warnings") or [])
        if plan.subset:
            warnings.append(
                "这是**子集**：没写出的峰不代表不存在，不能据此下『未检出』的结论。"
            )
        if plan.rt_filtered:
            warnings.append(
                "RT 窗外的扫描没有解码，窗外峰数未知（coverage.peaksTotal=null）。"
            )
        if mz_min is not None or mz_max is not None or targets_mz:
            warnings.append(
                "m/z 窗与目标表默认不含同位素峰与加合物；要它们请自己加进 targetsMz 或放宽窗口。"
            )
        if min_relative_percent:
            warnings.append(
                "强度阈值会切掉痕量组分；做『找微量成分』时不要开。"
            )
        if rows == 0:
            warnings.append(
                "no_peaks_in_region：这组过滤条件下没有峰；表只有表头。"
            )
        if allow_profile and str(plan.centroid.get("state")) in ("profile", "mixed"):
            warnings.append(
                "allowProfile=true：rowsAreProfilePoints=true，这些行是采样点不是质心峰。"
            )

        result: dict[str, object] = {
            "action": "export",
            "mzmlPath": str(handle.path),
            "readMsLevel": plan.scan_ms_level,
            "scanLevelSource": plan.scan_level_source,
            "centroid": plan.centroid,
            "scansTotal": plan.scans_total,
            "scansInWindow": plan.scans_in_window,
            "scansDecoded": scans_decoded,
            "scansWithRows": scans_with_rows,
            "peaksRead": peaks_read,
            "rowCount": rows,
            "peaksWritten": rows if write_csv else 0,
            "writeCsv": bool(write_csv),
            "peaksAbove1Pct": peaks_above,
            "partCount": len(parts),
            "coverage": coverage,
            "parts": parts,
            "csvBytes": sum(int(part.get("bytes") or 0) for part in parts),
            "rowsPerSecond": round(rows / elapsed, 1) if elapsed > 0 else None,
            "elapsedS": round(elapsed, 3),
            "regionSummary": [
                {
                    "mz": round(mz_value, 5),
                    "intensity": round(intensity_value, 3),
                    "rtMin": round(rt_value, 6),
                }
                for intensity_value, mz_value, rt_value in top_rows
            ],
            "rowsAreProfilePoints": bool(
                allow_profile
                and str(plan.centroid.get("state")) in ("profile", "mixed")
            ),
            "warnings": list(dict.fromkeys(warnings)),
        }
        if len(parts) == 1:
            result["csvPath"] = parts[0]["csvPath"]
            result["queryPath"] = parts[0]["queryPath"]
        self._attach_file_content(result, handle)
        self._attach_conversion(result, conversion)
        return result

    def _attach_file_content(self, result: dict[str, object], handle: object) -> None:
        """把文件头声明的 centroid/profile 附到 `centroid.fileDeclares`。"""

        centroid = result.get("centroid")
        if not isinstance(centroid, dict):
            return
        try:
            metadata = read_mzml_metadata(getattr(handle, "path"))
            acquisition = metadata.get("acquisition") or {}
            content = acquisition.get("fileContent") or {}
            declares = {
                key: content[key]
                for key in ("centroid", "profile", "msLevelsDeclared")
                if key in content
            }
            if declares:
                centroid["fileDeclares"] = declares
        except Exception:  # noqa: BLE001 - 头读不出不影响主结果
            return

    def _attach_conversion(
        self, result: dict[str, object], conversion: dict[str, object]
    ) -> None:
        block = self._conversion_block(conversion)
        if block is not None:
            result["conversion"] = block

    @staticmethod
    def _conversion_block(conversion: dict[str, object]) -> dict[str, object] | None:
        """把转换结果裁成工具返回值与 sidecar 共用的那一小块。"""

        if conversion.get("status") in (None, "input-is-mzml"):
            return None
        return {
            key: conversion.get(key)
            for key in ("status", "mzmlPath", "elapsedS", "verification")
        }

    def eic(
        self,
        source: str | Path,
        *,
        mz: float,
        output_dir: str | Path | None = None,
        ppm: float | None = None,
        tol_da: float | None = None,
        label: str | None = None,
        scan_ms_level: int | None = None,
        combine: str = "sum",
        rt_min: float | None = None,
        rt_max: float | None = None,
        stride: int = 1,
        top_n: int = DEFAULT_EIC_TOP_N,
        write_csv: bool = True,
        **options: object,
    ) -> dict[str, object]:
        """提取**一个**离子的 EIC，并落盘 9 列 CSV + 查询 sidecar。

        多离子 = 多次调用：同一份文件、同一组过滤参数下，两次调用的 ``rtAxisDigest`` 相同、
        两份 CSV 的 ``retentionTimeMin`` 逐点相同，可以直接叠图或逐点运算；摘要不同就不该做
        逐点运算（脚本应先比对摘要，而不是插值对齐——插值会造出没测过的点）。
        """

        handle, conversion = self._handle(source, output_dir, **options)
        result = extract_eic(
            handle,
            mz=mz,
            ppm=ppm,
            tol_da=tol_da,
            scan_ms_level=scan_ms_level,
            combine=combine,
            rt_min=rt_min,
            rt_max=rt_max,
            stride=stride,
            top_n=top_n,
        )
        # 曲线数组只用于落盘，不进回传：几千个点塞进上下文就是噪音。
        retention: np.ndarray = result.pop("retentionTimes")  # type: ignore[assignment]
        intensity: np.ndarray = result.pop("intensity")  # type: ignore[assignment]
        window_peaks: np.ndarray = result.pop("windowPeakCount")  # type: ignore[assignment]
        scan_peaks: np.ndarray = result.pop("scanPeakCount")  # type: ignore[assignment]

        query = dict(result["query"])  # type: ignore[arg-type]
        if label is not None and str(label).strip():
            query["label"] = str(label).strip()
        result["query"] = query
        result["mzmlPath"] = str(handle.path)

        warnings = [str(item) for item in result.get("warnings") or []]
        warnings.extend(handle.warnings)
        if conversion.get("warnings"):
            warnings.extend(str(item) for item in conversion["warnings"])  # type: ignore[index]
        result["warnings"] = list(dict.fromkeys(warnings))

        if write_csv:
            signature = _query_digest(
                {
                    "mz": query["mz"],
                    "ppm": query["ppm"],
                    "tolDa": query["tolDa"],
                    "label": query["label"],
                    "readMsLevel": query["readMsLevel"],
                    "combine": query["combine"],
                    "rtMin": query["rtMin"],
                    "rtMax": query["rtMax"],
                    "stride": query["stride"],
                }
            )
            # 文件名带可读前缀（谁是谁一眼看得出）；label 也在签名里，所以改名字不会覆盖旧文件。
            target = derived_dir(output_dir, handle.path) / (
                f"eic_{safe_name(str(query['label']))}_{signature}.csv"
            )
            rows = [
                (
                    query["label"],
                    query["mz"],
                    query["readMsLevel"],
                    query["windowLow"],
                    query["windowHigh"],
                    float(retention_time),
                    float(value),
                    int(window_peak),
                    int(scan_peak),
                )
                for retention_time, value, window_peak, scan_peak in zip(
                    retention.tolist(),
                    intensity.tolist(),
                    window_peaks.tolist(),
                    scan_peaks.tolist(),
                )
            ]
            result["csvPath"] = write_eic_csv(target, rows)
            sidecar: dict[str, object] = {
                "tool": "ms_eic",
                "csvPath": str(target.resolve()),
                "mzml": {
                    "path": str(handle.path),
                    "mtime": handle.source_mtime,
                    "sizeBytes": handle.source_size,
                },
                "query": query,
                "rtAxisDigest": result.get("rtAxisDigest"),
                "rtAxisDigestRecipe": result.get("rtAxisDigestRecipe"),
            }
            if conversion.get("status") not in (None, "input-is-mzml"):
                sidecar["conversion"] = {
                    key: conversion.get(key)
                    for key in ("status", "mzmlPath", "elapsedS", "verification")
                }
            result["csvQueryPath"] = _write_query_sidecar(
                Path(str(result["csvPath"])), sidecar
            )

        if conversion.get("status") not in (None, "input-is-mzml"):
            result["conversion"] = {
                key: conversion.get(key)
                for key in ("status", "mzmlPath", "elapsedS", "verification")
            }
        return result

    def close(self) -> None:
        """释放所有缓存的文件句柄。"""

        self.cache.close_all()
