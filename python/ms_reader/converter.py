"""把厂商原始数据转换成 mzML，并校验转换是否完整。

当前支持两类输入：**安捷伦 ``.d`` 目录**与 **Thermo ``.raw`` 文件**。
输入类型由 :mod:`ms_reader.formats` 按内容识别，不靠扩展名。

这个模块只做三件事，但每件都做了防护：

1. **定位 msconvert**：PATH → 环境变量 ``MSCONVERT_PATH`` → 常见安装目录。
2. **构造过滤器**：过滤器的取值先按白名单校验。实测踩过的坑是
   ``threshold absolute 500`` 会报 ``unknown ThresholdFilter orientation``，
   然后 **以退出码 0 静默不产出任何文件**——所以取值要挡在前面，
   运行后还要再确认文件真的存在。
3. **校验结果**：用**厂商侧**的谱图数核对 mzML 的谱图数，不一致就明确报错，
   而不是让下游拿到一个被截断的文件。安捷伦读 ``MSTS.xml``；
   其他厂商用 ``msaccess spectrum_table``（见 :mod:`ms_reader.msaccess`）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time

from .d_metadata import read_d_metadata
from .errors import MsError
from .formats import SourceFormat, detect_source_format, unsupported_message
from .msaccess import read_spectrum_table
from .paths import ensure_dir, path_digest, resolve_output_dir, safe_name
from .proteowizard import DEFAULT_TIMEOUT_S, find_msconvert
from .pymzml_support import close_reader, open_reader

# msconvert 过滤器的合法取值：越界的取值会导致静默失败，所以先校验。
#
# 本机 msconvert 的帮助明确写 PickerType 只能是 "cwt" 或 "vendor"；
# "true" 是旧版的布尔式写法，保留它只为兼容既有调用，不推荐新用。
_PEAK_PICKING_CHOICES = ("vendor", "cwt", "true")
_THRESHOLD_MODES = ("absolute", "relative")
_THRESHOLD_ORIENTATIONS = ("most-intense", "least-intense")


# find_msconvert 现在住在 ms_reader.proteowizard（msaccess 也要用它，
# 放在那边可以避免两个模块互相 import）。这里继续导出这个名字，
# 让既有调用方与 __init__ 不必改动。
__all__ = ["DEFAULT_TIMEOUT_S", "find_msconvert"]


def build_filter_args(
    peak_picking: str = "vendor",
    threshold_mode: str | None = None,
    threshold_value: float | None = None,
    threshold_orientation: str = "most-intense",
    ms_level: str = "1-",
) -> list[str]:
    """构造 ``--filter`` 参数列表。

    :param peak_picking: ``vendor`` 用厂商 DLL 的质心化（须置于过滤器链首位），
        ``cwt`` 用 ProteoWizard 自己的小波算法（不依赖厂商 DLL）。
        本机帮助写明 PickerType 只能是这两个；``true`` 是旧版布尔式写法，仅为兼容保留。
    :param threshold_mode: ``absolute``/``relative``；None 表示不做阈值过滤。
    :param threshold_value: 阈值大小，必须与 mode 同时给出。
    :param threshold_orientation: ``most-intense`` 或 ``least-intense``。
    :param ms_level: 应用峰检测的 ms level 表达式（msconvert 的 int_set）。
        ``1-`` 表示所有水平，这也是 ProteoWizard 自己给这类参数用的默认写法；
        ``2`` 只处理 MS2，``2-`` 处理 MS2 及以上。
    :returns: 交替出现的 ``--filter`` 与过滤器字符串。
    :raises MsError: 任一取值不在白名单内。
    """

    if peak_picking not in _PEAK_PICKING_CHOICES:
        raise MsError(
            "BAD_FILTER",
            f"peakPicking 只能是 {_PEAK_PICKING_CHOICES} 之一，收到 {peak_picking!r}。",
        )
    if threshold_mode is None and threshold_value is not None:
        raise MsError("BAD_FILTER", "给出了 threshold_value 但没有 threshold_mode。")
    if threshold_mode is not None and threshold_value is None:
        raise MsError("BAD_FILTER", "给出了 threshold_mode 但没有 threshold_value。")
    if threshold_mode is not None and threshold_mode not in _THRESHOLD_MODES:
        raise MsError(
            "BAD_FILTER",
            f"threshold_mode 只能是 {_THRESHOLD_MODES} 之一，收到 {threshold_mode!r}。",
        )
    if threshold_orientation not in _THRESHOLD_ORIENTATIONS:
        raise MsError(
            "BAD_FILTER",
            "threshold_orientation 只能是 "
            f"{_THRESHOLD_ORIENTATIONS} 之一，收到 {threshold_orientation!r}；"
            "缺了这一项 msconvert 会以退出码 0 静默不产出文件。",
        )

    filters = [f"peakPicking {peak_picking} msLevel={ms_level}"]
    if threshold_mode is not None:
        filters.append(
            f"threshold {threshold_mode} {threshold_value:g} {threshold_orientation}"
        )
    filters.append("zeroSamples removeExtra")

    args: list[str] = []
    for item in filters:
        args.extend(["--filter", item])
    return args


# --filter 与它后面的取值是分开的两个列表项，讲人话时要把 --filter 本身滤掉。
_FILTER_FLAG = "--filter"


def _conversion_options(
    filter_args: list[str], conversion_flags: list[str]
) -> dict[str, list[str]]:
    """一次转换的选项，与 sidecar 里记录的两个字段同构，因此可以直接比较。"""

    return {"filters": list(filter_args), "conversionFlags": list(conversion_flags)}


def _describe_conversion(options: dict[str, list[str]]) -> str:
    """把转换选项讲成人话，用在"缓存与本次请求不一致"的警告里。"""

    filters = [item for item in options["filters"] if item != _FILTER_FLAG]
    flags = list(options["conversionFlags"])
    text = "、".join(filters) if filters else "无过滤器"
    return f"{text}；开关={'、'.join(flags) if flags else '无'}"


def mzml_output_path(source: str | Path, output_dir: str | Path | None = None) -> Path:
    """推导 mzML 输出路径。

    命名沿用「上一级目录名_文件名.mzML」。只有当同名的 mzML 旁边有 sidecar
    且 sidecar 记录的是**另一个**源数据时，才追加路径哈希——那才是确凿的撞名。
    没有 sidecar 的同名文件按「本样品的缓存」处理，并在复用时做完整性校验。
    """

    source_path = Path(source)
    directory = resolve_output_dir(output_dir)
    base = f"{safe_name(source_path.parent.name)}_{safe_name(source_path.stem)}"
    candidate = directory / f"{base}.mzML"

    sidecar = _sidecar_path(candidate)
    if candidate.exists() and sidecar.is_file() and not _sidecar_matches(sidecar, source_path):
        # 与派生 CSV 目录共用同一套"路径摘要"命名法（paths.path_digest）。
        digest = path_digest(source_path.resolve())
        candidate = directory / f"{base}_{digest}.mzML"
    return candidate


def _sidecar_path(mzml_path: Path) -> Path:
    """mzML 旁边记录来源信息的 sidecar 文件路径。"""

    return mzml_path.with_suffix(mzml_path.suffix + ".source.json")


def _source_fingerprint(source: Path) -> dict[str, object]:
    """源数据的指纹：修改时间 + 体积 + 官方扫描数。"""

    stat = source.stat()
    fingerprint: dict[str, object] = {
        "path": str(source.resolve()),
        "mtime": stat.st_mtime,
        "isDir": source.is_dir(),
    }
    if source.is_dir():
        fingerprint["sizeMb"] = round(
            sum(
                item.stat().st_size
                for item in source.rglob("*")
                if item.is_file()
            )
            / (1024 * 1024),
            2,
        )
    else:
        fingerprint["sizeMb"] = round(stat.st_size / (1024 * 1024), 2)
    return fingerprint


def _sidecar_matches(sidecar: Path, source: Path) -> bool:
    """sidecar 是否描述的就是这个源数据。"""

    if not sidecar.is_file():
        return False
    try:
        recorded = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    recorded_source = recorded.get("source", {})
    return recorded_source.get("path") == str(Path(source).resolve())


def _sidecar_is_fresh(sidecar: Path, source: Path) -> bool:
    """sidecar 是否既属于该源数据、又记录着当前的源修改时间。"""

    if not _sidecar_matches(sidecar, source):
        return False
    try:
        recorded = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return recorded.get("source", {}).get("mtime") == source.stat().st_mtime


def convert_to_mzml(
    source: str | Path,
    output_dir: str | Path | None = None,
    *,
    peak_picking: str = "vendor",
    threshold_mode: str | None = None,
    threshold_value: float | None = None,
    threshold_orientation: str = "most-intense",
    ms_level: str = "1-",
    sim_as_spectra: bool = False,
    srm_as_spectra: bool = False,
    msconvert_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    overwrite: bool = False,
) -> dict[str, object]:
    """把厂商原始数据转换成 mzML，并校验结果。

    :param source: 安捷伦 ``.d`` 目录或 Thermo ``.raw`` 文件。
    :param output_dir: 输出目录；None 表示 ``<cwd>/output``。
    :param peak_picking: ``vendor``（厂商 DLL 质心化）或 ``cwt``（ProteoWizard 小波算法）。
    :param threshold_mode: ``absolute``/``relative``，可选。
    :param threshold_value: 阈值，需与 mode 同时给出。
    :param threshold_orientation: 阈值方向，默认 ``most-intense``。
    :param ms_level: 峰检测应用的 ms level 表达式，默认 ``1-``（所有水平）。
    :param sim_as_spectra: 把 SIM（选择离子监测）写成谱图而不是色谱。
        Thermo 的 SIM 数据默认只以色谱存在，不开这个开关就**没有这些谱**。
    :param srm_as_spectra: 同上，针对 SRM/PRM。
    :param msconvert_path: 显式指定 msconvert。
    :param timeout_s: 子进程超时（秒）。
    :param overwrite: 为 True 时忽略已存在的 mzML，重新转换。
    :returns: 含输出路径、耗时、校验结论的字典。
    :raises MsError: 输入不合法或不受支持、找不到 msconvert、转换失败、结果不完整。
    """

    source_path = Path(source).expanduser()
    if not source_path.exists():
        raise MsError("PATH_NOT_FOUND", f"找不到输入路径：{source_path}")

    source_format = detect_source_format(source_path)
    if not source_format.convertible:
        raise MsError("UNSUPPORTED_INPUT", unsupported_message(source_path, source_format))

    executable = find_msconvert(msconvert_path)
    output_path = mzml_output_path(source_path, output_dir)

    # 本次请求的转换选项必须在复用判定**之前**算出来：缓存的 mzML 是**某一次**
    # 转换的产物，只有选项一致时它才是本次请求的答案。顺带一个收益：过滤器取值
    # 非法时现在会当场报错，而不是被"缓存命中"掩盖过去。
    filter_args = build_filter_args(
        peak_picking=peak_picking,
        threshold_mode=threshold_mode,
        threshold_value=threshold_value,
        threshold_orientation=threshold_orientation,
        ms_level=ms_level,
    )

    # 这两个是 msconvert 的**顶层开关**而不是 --filter 项：
    # Thermo 的 SIM/SRM 数据默认只写成色谱，不开就真的没有谱。
    conversion_flags: list[str] = []
    if sim_as_spectra:
        conversion_flags.append("--simAsSpectra")
    if srm_as_spectra:
        conversion_flags.append("--srmAsSpectra")

    requested_options = _conversion_options(filter_args, conversion_flags)

    reuse_blocker: str | None = None
    if output_path.exists() and not overwrite:
        sidecar = _sidecar_path(output_path)
        if _sidecar_matches(sidecar, source_path):
            if not _sidecar_is_fresh(sidecar, source_path):
                reuse_blocker = "源数据在该 mzML 生成之后被修改过"
            else:
                # sidecar 新鲜：直接采信它记录的校验结论。这样一次缓存命中
                # 不必再去跑厂商侧基准（Thermo 上 spectrum_table 要数秒）。
                recorded = _read_sidecar(sidecar)
                cached_options = _conversion_options(
                    recorded.get("filters") or [],
                    recorded.get("conversionFlags") or [],
                )
                if cached_options != requested_options:
                    # 缓存是**另一次**转换的产物，不能当作本次请求的答案。
                    # 缺这两个字段的老 sidecar 也会落到这里——不确定就重转。
                    reuse_blocker = (
                        "已有 mzML 的转换选项与本次请求不一致"
                        f"（缓存：{_describe_conversion(cached_options)}；"
                        f"本次：{_describe_conversion(requested_options)}）"
                    )
                else:
                    return {
                        "status": "reused",
                        "mzmlPath": str(output_path),
                        "sizeMb": round(output_path.stat().st_size / (1024 * 1024), 2),
                        "elapsedS": 0.0,
                        "msconvertPath": str(executable),
                        # 回传**记录的真实选项**而不是空列表：复用结果要能自证
                        # 它是怎么转出来的。
                        "filters": cached_options["filters"],
                        "conversionFlags": cached_options["conversionFlags"],
                        "message": "已存在同名 mzML，且转换选项一致，直接复用；需要重转请传 overwrite=true。",
                        "verification": recorded.get("verification")
                        or {"checked": False, "reason": "sidecar 里没有校验结论。"},
                        "warnings": [],
                    }
        else:
            # 没有 sidecar、或 sidecar 属于别的源数据：先校验再决定能否复用。
            check = _verify_against_source(
                source_path,
                output_path,
                source_format,
                strict=False,
                msconvert_path=msconvert_path,
                timeout_s=timeout_s,
            )
            verification = check.get("verification", {})
            if isinstance(verification, dict) and verification.get("matches") is False:
                reuse_blocker = (
                    "缓存 mzML 的谱图数"
                    f"（{verification.get('actualScans')}）与厂商侧的"
                    f"（{verification.get('expectedScans')}）不一致"
                )
            else:
                return {
                    "status": "reused",
                    "mzmlPath": str(output_path),
                    "sizeMb": round(output_path.stat().st_size / (1024 * 1024), 2),
                    "elapsedS": 0.0,
                    "msconvertPath": str(executable),
                    "filters": [],
                    "message": "已存在同名 mzML，直接复用；需要重转请传 overwrite=true。",
                    **check,
                }

    ensure_dir(output_path.parent)

    command = [
        str(executable),
        str(source_path),
        "-o",
        str(output_path.parent),
        "--outfile",
        output_path.name,
        "--mzML",
        *conversion_flags,
        *filter_args,
        "--64",
        "-z",
    ]

    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise MsError(
            "CONVERT_TIMEOUT",
            f"msconvert 超过 {timeout_s:g} 秒仍未结束，已放弃等待。"
            "可加大 timeout_s，或先用阈值过滤缩小数据量。",
        ) from error
    except OSError as error:
        raise MsError("CONVERT_FAILED", f"无法启动 msconvert：{error}") from error
    elapsed = time.perf_counter() - started

    log_tail = _log_tail(completed.stdout, completed.stderr)

    # 实测的静默失败模式：退出码 0 但根本没写文件。所以先看文件在不在。
    if not output_path.exists():
        raise MsError(
            "CONVERT_NO_OUTPUT",
            "msconvert 结束但没有生成 mzML 文件"
            f"（退出码 {completed.returncode}）。日志尾部：{log_tail}",
        )
    if completed.returncode != 0:
        raise MsError(
            "CONVERT_FAILED",
            f"msconvert 以退出码 {completed.returncode} 失败。日志尾部：{log_tail}",
        )

    result: dict[str, object] = {
        "status": "converted",
        "mzmlPath": str(output_path),
        "sizeMb": round(output_path.stat().st_size / (1024 * 1024), 2),
        "elapsedS": round(elapsed, 2),
        "msconvertPath": str(executable),
        "sourceFormat": {
            "vendor": source_format.vendor,
            "label": source_format.label,
            "layout": source_format.layout,
        },
        "filters": filter_args,
        "conversionFlags": conversion_flags,
        "command": command,
        "logTail": log_tail,
    }

    result.update(
        _verify_against_source(
            source_path,
            output_path,
            source_format,
            msconvert_path=msconvert_path,
            timeout_s=timeout_s,
        )
    )
    if reuse_blocker is not None:
        existing = result.get("warnings")
        note = f"未复用已有 mzML，已重新转换：{reuse_blocker}。"
        result["warnings"] = (
            [note, *existing] if isinstance(existing, list) else [note]
        )
    _write_sidecar(output_path, source_path, result)
    return result


def _log_tail(stdout: str | None, stderr: str | None, lines: int = 15) -> str:
    """取日志尾部若干行，用于把 msconvert 的真实报错带回给调用方。"""

    merged = "\n".join(part for part in (stdout, stderr) if part)
    stripped = [line for line in merged.splitlines() if line.strip()]
    return "\n".join(stripped[-lines:])


def _verify_against_source(
    source: Path,
    output_path: Path,
    source_format: SourceFormat,
    *,
    strict: bool = True,
    msconvert_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, object]:
    """用厂商侧的谱图数核对转换结果。

    :param source_format: 已识别的输入格式，决定去哪个厂商侧取基准。
    :param strict: True 时，谱图数**少于**厂商侧基准按「转换被截断」直接报错；
        多于基准只告警（不同工具对扫描与谱图的计数口径可能不同）。
        False 时一律只告警，用于判断缓存是否还能用。
    :returns: 含 ``verification`` 与 ``warnings`` 的字段。
    """

    baseline = expected_spectra(
        source, source_format, msconvert_path=msconvert_path, timeout_s=timeout_s
    )
    warnings = [str(item) for item in baseline.get("warnings") or []]
    expected_scans = baseline.get("expectedScans")
    actual_scans = count_spectra(output_path)

    verification: dict[str, object] = {
        "checked": expected_scans is not None,
        "expectedScans": expected_scans,
        "actualScans": actual_scans,
        "matches": None,
        "baselineSource": baseline.get("source"),
        "byMsLevel": baseline.get("byMsLevel"),
    }

    if expected_scans is None:
        warnings.append("厂商侧没有提供可用的谱图数，无法核对转换是否完整。")
    elif actual_scans is None:
        warnings.append("无法读取 mzML 的谱图数，未做完整性校验。")
    else:
        verification["matches"] = expected_scans == actual_scans
        if actual_scans < expected_scans:
            message = (
                f"谱图数不一致：厂商侧为 {expected_scans}，"
                f"mzML 里只有 {actual_scans} 张谱图，转换被截断了。"
            )
            if strict:
                raise MsError("INCOMPLETE_CONVERSION", message)
            warnings.append(message)
        elif actual_scans > expected_scans:
            warnings.append(
                f"mzML 的谱图数（{actual_scans}）多于厂商侧的 {expected_scans}；"
                "通常是计数口径不同，请留意。"
            )

    rt_start = baseline.get("rtStartMin")
    rt_end = baseline.get("rtEndMin")
    if rt_start is not None and rt_end is not None:
        verification["sourceRtRangeMin"] = [rt_start, rt_end]

    return {"verification": verification, "warnings": warnings}


def expected_spectra(
    source: str | Path,
    source_format: SourceFormat | None = None,
    *,
    msconvert_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, object]:
    """取**厂商侧**的谱图数基准，供 :func:`_verify_against_source` 与 probe 使用。

    基线的来源必须是厂商自己，而不是我们转出来的 mzML：

    * 安捷伦：``AcqData/MSTS.xml`` 的 ``NumOfScans``——瞬时、不起子进程。
    * 其他厂商：``msaccess -x spectrum_table`` 的逐谱清单——厂商无关，
      而且逐谱带 ``msLevel``，对含 MS2 的 DDA 数据也是**总**谱数
      （``run_summary`` 只报 MS1 数，会低估）。

    :returns: ``{expectedScans, source, rtStartMin, rtEndMin, byMsLevel, warnings}``；
        取不到基准时 ``expectedScans`` 为 None——**不猜数**。
    """

    path = Path(source).expanduser()
    if source_format is None:
        source_format = detect_source_format(path)

    if source_format.vendor == "agilent":
        try:
            metadata = read_d_metadata(path)
        except MsError as error:
            return {
                "expectedScans": None,
                "source": "MSTS.xml",
                "warnings": [f"无法读取 .d 元数据：{error.message}"],
            }
        return {
            "expectedScans": metadata.get("scans"),
            "source": "MSTS.xml (NumOfScans)",
            "rtStartMin": metadata.get("rtStartMin"),
            "rtEndMin": metadata.get("rtEndMin"),
            "byMsLevel": None,
            "warnings": [str(item) for item in metadata.get("warnings") or []],
        }

    try:
        table = read_spectrum_table(
            path, msaccess_path=msconvert_path, timeout_s=timeout_s
        )
    except MsError as error:
        return {
            "expectedScans": None,
            "source": "msaccess spectrum_table",
            "warnings": [f"无法取得厂商侧谱图基准：{error.message}"],
        }

    return {
        "expectedScans": table.get("spectrumCount"),
        "source": "msaccess spectrum_table",
        "rtStartMin": table.get("rtStartMin"),
        "rtEndMin": table.get("rtEndMin"),
        "byMsLevel": table.get("byMsLevel"),
        "warnings": [],
    }


def _read_sidecar(sidecar: Path) -> dict[str, object]:
    """读 sidecar；坏了就当作空。"""

    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def count_spectra(mzml_path: str | Path) -> int | None:
    """快速统计 mzML 的谱图数。

    优先用 mzML 自带索引里的计数（无需遍历）；拿不到就退化为遍历一次。
    这里刻意走 :func:`open_reader` 而不是自己构造 Reader——那层有「不像 mzML
    就直接拒绝」的守卫，否则解析失败会漏掉文件句柄并锁住文件。
    """

    reader = None
    try:
        reader = open_reader(mzml_path)
        counted = reader.get_spectrum_count()
        if isinstance(counted, int) and counted > 0:
            return counted
        return sum(1 for _ in reader)
    except Exception:  # noqa: BLE001 - 统计失败不该掩盖转换本身的结果
        return None
    finally:
        close_reader(reader)


def _write_sidecar(
    output_path: Path, source_path: Path, result: dict[str, object]
) -> None:
    """记录来源指纹，供下次判断能否复用。"""

    payload = {
        "source": _source_fingerprint(source_path),
        "generatedAt": datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"
        ),
        "sourceFormat": result.get("sourceFormat"),
        "msconvertPath": result.get("msconvertPath"),
        "filters": result.get("filters"),
        "conversionFlags": result.get("conversionFlags"),
        "verification": result.get("verification"),
        "mzml": {
            "path": str(output_path),
            "sizeMb": result.get("sizeMb"),
        },
    }
    try:
        _sidecar_path(output_path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        # sidecar 只是缓存优化，写不进去不影响本次转换结果。
        pass


def ensure_mzml(
    source: str | Path,
    output_dir: str | Path | None = None,
    **convert_options: object,
) -> dict[str, object]:
    """统一入口：厂商原始数据就转换，mzML 就直接用。

    :param source: 安捷伦 ``.d`` 目录、Thermo ``.raw`` 文件，或 mzML 文件。
    :param output_dir: 转换输出目录。
    :param convert_options: 透传给 :func:`convert_to_mzml`。
    :returns: 与 :func:`convert_to_mzml` 同构的结果字典；
        输入本来就是 mzML 时 ``status`` 为 ``"input-is-mzml"``。
    :raises MsError: 路径不存在，或格式可识别但当前不支持转换。
    """

    source_path = Path(source).expanduser()
    suffix = source_path.suffix.lower()

    # mzML 按扩展名直接放行：内容是否真的是 mzML 由读取层在打开时判定，
    # 那里能给出比这里更准确的诊断（NOT_MZML 会带上文件头片段）。
    if suffix in (".mzml", ".mzml.gz"):
        if not source_path.is_file():
            raise MsError("PATH_NOT_FOUND", f"找不到 mzML 文件：{source_path}")
        return {
            "status": "input-is-mzml",
            "mzmlPath": str(source_path.resolve()),
            "sizeMb": round(source_path.stat().st_size / (1024 * 1024), 2),
            "elapsedS": 0.0,
            "verification": {"checked": False, "reason": "输入本身就是 mzML。"},
            "warnings": [],
        }

    if not source_path.exists():
        raise MsError("PATH_NOT_FOUND", f"找不到输入路径：{source_path}")

    source_format = detect_source_format(source_path)
    if not source_format.convertible:
        raise MsError("UNSUPPORTED_INPUT", unsupported_message(source_path, source_format))

    return convert_to_mzml(source_path, output_dir, **convert_options)  # type: ignore[arg-type]


# 旧名字保留为别名：它原先只能处理 .d，现在实际支持的不止 .d。
convert_d_to_mzml = convert_to_mzml
