"""把安捷伦 ``.d`` 原始数据转换成 mzML，并校验转换是否完整。

这个模块只做三件事，但每件都做了防护：

1. **定位 msconvert**：PATH → 环境变量 ``MSCONVERT_PATH`` → 常见安装目录。
2. **构造过滤器**：过滤器的取值先按白名单校验。实测踩过的坑是
   ``threshold absolute 500`` 会报 ``unknown ThresholdFilter orientation``，
   然后 **以退出码 0 静默不产出任何文件**——所以取值要挡在前面，
   运行后还要再确认文件真的存在。
3. **校验结果**：转换后用 ``.d`` 自带的 ``MSTS.xml`` 扫描数核对 mzML 的谱图数，
   不一致就明确报错，而不是让下游拿到一个被截断的文件。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from .d_metadata import read_d_metadata
from .errors import MsError
from .paths import ensure_dir, resolve_output_dir, safe_name
from .pymzml_support import close_reader, open_reader

# msconvert 过滤器的合法取值：越界的取值会导致静默失败，所以先校验。
_PEAK_PICKING_CHOICES = ("vendor", "true")
_THRESHOLD_MODES = ("absolute", "relative")
_THRESHOLD_ORIENTATIONS = ("most-intense", "least-intense")

DEFAULT_TIMEOUT_S = 1800.0


def find_msconvert(explicit: str | Path | None = None) -> Path:
    """定位 msconvert 可执行文件。

    查找顺序：显式参数 → ``MSCONVERT_PATH`` 环境变量 → ``PATH`` →
    Windows 上 ProteoWizard 的常见安装位置。

    :param explicit: 调用方直接指定的路径。
    :returns: 可执行文件的绝对路径。
    :raises MsError: 找不到时。
    """

    candidates: list[Path] = []
    # An explicit path or MSCONVERT_PATH is a deliberate choice: if it is wrong we
    # say so instead of quietly converting with some other msconvert.
    strict: list[Path] = []
    if explicit:
        strict.append(Path(explicit))
    from_env = os.environ.get("MSCONVERT_PATH")
    if from_env:
        strict.append(Path(from_env))
    for candidate in strict:
        if not Path(candidate).is_file():
            raise MsError(
                "MSCONVERT_NOT_FOUND",
                f"指定的 msconvert 不存在：{candidate}。",
            )
        return Path(candidate).resolve()

    on_path = shutil.which("msconvert") or shutil.which("msconvert.exe")
    if on_path:
        candidates.append(Path(on_path))

    # ProteoWizard 默认装在用户目录或 Program Files 下，且带版本号后缀。
    search_roots = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Apps",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")),
    ]
    for root in search_roots:
        if not root.is_dir():
            continue
        for pattern in ("ProteoWizard*/msconvert.exe", "ProteoWizard*/msconvert"):
            candidates.extend(sorted(root.glob(pattern)))

    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).resolve()

    raise MsError(
        "MSCONVERT_NOT_FOUND",
        "找不到 msconvert。请安装 ProteoWizard，或把 msconvert 加入 PATH，"
        "或用 MSCONVERT_PATH 环境变量指向它。",
    )


def build_filter_args(
    peak_picking: str = "vendor",
    threshold_mode: str | None = None,
    threshold_value: float | None = None,
    threshold_orientation: str = "most-intense",
    ms_level: str = "1-",
) -> list[str]:
    """构造 ``--filter`` 参数列表。

    :param peak_picking: ``vendor``（用仪器峰表）或 ``true``（对 profile 做峰检测）。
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
        digest = hashlib.sha1(
            str(source_path.resolve()).encode("utf-8")
        ).hexdigest()[:8]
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


def convert_d_to_mzml(
    source: str | Path,
    output_dir: str | Path | None = None,
    *,
    peak_picking: str = "vendor",
    threshold_mode: str | None = None,
    threshold_value: float | None = None,
    threshold_orientation: str = "most-intense",
    ms_level: str = "1-",
    msconvert_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    overwrite: bool = False,
) -> dict[str, object]:
    """把 ``.d`` 转换成 mzML，并校验结果。

    :param source: ``.d`` 目录。
    :param output_dir: 输出目录；None 表示 ``<cwd>/output``。
    :param peak_picking: ``vendor`` 或 ``true``。
    :param threshold_mode: ``absolute``/``relative``，可选。
    :param threshold_value: 阈值，需与 mode 同时给出。
    :param threshold_orientation: 阈值方向，默认 ``most-intense``。
    :param ms_level: 峰检测应用的 ms level 表达式，默认 ``1-``（所有水平）。
    :param msconvert_path: 显式指定 msconvert。
    :param timeout_s: 子进程超时（秒）。
    :param overwrite: 为 True 时忽略已存在的 mzML，重新转换。
    :returns: 含输出路径、耗时、校验结论的字典。
    :raises MsError: 输入不合法、找不到 msconvert、转换失败或结果不完整。
    """

    source_path = Path(source).expanduser()
    if not source_path.exists():
        raise MsError("PATH_NOT_FOUND", f"找不到输入路径：{source_path}")
    if not source_path.is_dir():
        raise MsError(
            "NOT_A_D_DIRECTORY",
            f"{source_path} 不是目录；.d 原始数据应为文件夹。"
            "如果已经是 mzML，请直接把它当输入，不必转换。",
        )

    executable = find_msconvert(msconvert_path)
    output_path = mzml_output_path(source_path, output_dir)

    reuse_blocker: str | None = None
    if output_path.exists() and not overwrite:
        sidecar = _sidecar_path(output_path)
        if _sidecar_matches(sidecar, source_path) and not _sidecar_is_fresh(
            sidecar, source_path
        ):
            reuse_blocker = "源数据在该 mzML 生成之后被修改过"
        else:
            check = _verify_against_source(source_path, output_path, strict=False)
            verification = check.get("verification", {})
            if isinstance(verification, dict) and verification.get("matches") is False:
                reuse_blocker = (
                    "缓存 mzML 的谱图数"
                    f"（{verification.get('actualScans')}）与 .d 声明的"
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
    filter_args = build_filter_args(
        peak_picking=peak_picking,
        threshold_mode=threshold_mode,
        threshold_value=threshold_value,
        threshold_orientation=threshold_orientation,
        ms_level=ms_level,
    )

    command = [
        str(executable),
        str(source_path),
        "-o",
        str(output_path.parent),
        "--outfile",
        output_path.name,
        "--mzML",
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
        "filters": filter_args,
        "command": command,
        "logTail": log_tail,
    }

    result.update(_verify_against_source(source_path, output_path))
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
    source: Path, output_path: Path, *, strict: bool = True
) -> dict[str, object]:
    """用 ``.d`` 自带元数据核对转换结果。

    :param strict: True 时，谱图数**少于**声明值按「转换被截断」直接报错；
        多于声明值只告警（不同 msconvert 版本对扫描与谱图的计数口径可能不同）。
        False 时一律只告警，用于判断缓存是否还能用。
    :returns: 含 ``verification`` 与 ``warnings`` 的字段。
    """

    warnings: list[str] = []
    try:
        metadata = read_d_metadata(source)
    except MsError as error:
        return {
            "verification": {"checked": False, "reason": error.message},
            "warnings": [f"无法读取 .d 元数据，跳过完整性校验：{error.message}"],
        }

    expected_scans = metadata.get("scans")
    actual_scans = count_spectra(output_path)
    verification: dict[str, object] = {
        "checked": expected_scans is not None,
        "expectedScans": expected_scans,
        "actualScans": actual_scans,
        "matches": None,
    }

    if expected_scans is None:
        warnings.append("源文件未提供扫描数，无法核对转换是否完整。")
    elif actual_scans is None:
        warnings.append("无法读取 mzML 的谱图数，未做完整性校验。")
    else:
        verification["matches"] = expected_scans == actual_scans
        if actual_scans < expected_scans:
            message = (
                f"谱图数不一致：.d 声明 {expected_scans} 次扫描，"
                f"mzML 里只有 {actual_scans} 张谱图，转换被截断了。"
            )
            if strict:
                raise MsError("INCOMPLETE_CONVERSION", message)
            warnings.append(message)
        elif actual_scans > expected_scans:
            warnings.append(
                f"mzML 的谱图数（{actual_scans}）多于 .d 声明的扫描数"
                f"（{expected_scans}）；通常是计数口径不同，请留意。"
            )

    rt_start = metadata.get("rtStartMin")
    rt_end = metadata.get("rtEndMin")
    if rt_start is not None and rt_end is not None:
        verification["sourceRtRangeMin"] = [rt_start, rt_end]
    if metadata.get("warnings"):
        warnings.extend(str(item) for item in metadata["warnings"])  # type: ignore[index]

    return {"verification": verification, "warnings": warnings}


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
        "msconvertPath": result.get("msconvertPath"),
        "filters": result.get("filters"),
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
    """统一入口：给 ``.d`` 就转换，给 mzML 就直接用。

    :param source: ``.d`` 目录或 mzML 文件。
    :param output_dir: 转换输出目录。
    :param convert_options: 透传给 :func:`convert_d_to_mzml`。
    :returns: 与 :func:`convert_d_to_mzml` 同构的结果字典；
        输入本来就是 mzML 时 ``status`` 为 ``"input-is-mzml"``。
    """

    source_path = Path(source).expanduser()
    suffix = source_path.suffix.lower()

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

    if suffix != ".d" and not source_path.is_dir():
        raise MsError(
            "UNSUPPORTED_INPUT",
            f"不支持的输入：{source_path}。请给安捷伦 .d 目录或 .mzML 文件。",
        )

    return convert_d_to_mzml(source_path, output_dir, **convert_options)  # type: ignore[arg-type]
