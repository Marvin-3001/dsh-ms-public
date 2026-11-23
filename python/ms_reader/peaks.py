"""全部扫描 × 全部峰的概览与选区导出。

这个模块只做两件事，都不落大文件：

* :func:`overview` —— 一遍流式遍历，按时间切片汇总「这一段里有什么峰」；
* :func:`prepare_export` —— 校验级数/质心状态，并把「逐扫描的峰」交给调用方
  流式写 CSV（写盘在 :mod:`ms_reader.export` 与 service 层）。

设计约束（都来自 2026-11-23 的实测，见 docs）：

* **不扣背景**。按「出现在 ≥90% 扫描」取背景，会把 16–18 min 的最强峰
  （228.195、338.34/339.345）当成背景删掉；所以只报告、不扣除。
* **不按文件头判断质心**。文件头可能同时声明 centroid 与 profile，而逐谱
  cvParam ``MS:1000127`` / ``MS:1000128`` 才是判据。
* **内存里最多只有一段切片**。每个切片的峰在段末聚类后立刻丢弃。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterator, Sequence

import numpy as np

from .errors import MsError
from .mzml_reader import MzmlHandle, present_scan_levels, require_spectra, select_scan_level
from .pymzml_support import close_reader, open_reader

#: 逐谱的质心/剖面声明（mzML 的 spectrum 级 cvParam）。
CENTROID_ACCESSION = "MS:1000127"
PROFILE_ACCESSION = "MS:1000128"

#: 概览默认值。与工具 schema 里的默认值必须一致，否则模型看到的是两套数字。
DEFAULT_MAX_SLICES = 24
DEFAULT_TOP_PEAKS = 5
DEFAULT_OVERVIEW_PPM = 10.0
DEFAULT_BACKGROUND_PERCENT = 90.0
BACKGROUND_TOP_N = 12

#: 每张谱最多拿多少个最强峰参与「背景」统计。背景只是提示，不是测量。
BACKGROUND_PEAKS_PER_SCAN = 100

#: 自动切片时允许的「整齐」宽度（分钟）。
SLICE_CHOICES = (0.25, 0.5, 1.0, 2.0, 2.5, 5.0, 10.0, 15.0, 20.0, 30.0, 60.0)

#: 判定「顶格」的最小每扫描峰数。小文件里每张谱峰数相同是正常的，
#: 不能因此报「疑似上限」；真实数据在 6000 一档。
CAP_MIN_PEAKS = 100

#: `targetsMz` 的上限。再多就该用 `mzMin/mzMax` 分段调用。
MAX_TARGETS = 1000


@dataclass
class ScanBatch:
    """一张扫描经过全部过滤后剩下的一小批峰。"""

    scan_index: int
    retention_time: float
    ms_level: int
    mz: np.ndarray
    intensity: np.ndarray
    decoded_peaks: int
    base_peak: float
    peaks_above_1pct: int


@dataclass
class ExportPlan:
    """写 CSV 之前就应当知道的事实；`coverage` 由调用方补齐计数。"""

    scan_ms_level: int
    scan_level_source: str
    scans_total: int
    scans_in_window: int
    rt_filtered: bool
    subset: bool
    centroid: dict[str, object]


def _cv_flag(spectrum: object, accession: str) -> bool | None:
    """读一个逐谱 cvParam；``None`` 表示文件没写这一条。"""

    try:
        value = spectrum[accession]  # type: ignore[index]
    except Exception:  # noqa: BLE001 - pymzML 的取值异常类型不稳定
        return None
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    try:
        return bool(value)
    except Exception:  # noqa: BLE001
        return None


def centroid_state(centroid: int, profile: int) -> str:
    """把逐谱计数折成四值状态。"""

    if centroid > 0 and profile > 0:
        return "mixed"
    if profile > 0:
        return "profile"
    if centroid > 0:
        return "centroid"
    return "unknown"


def centroid_inventory(handle: MzmlHandle, level: int) -> dict[str, object]:
    """逐谱统计选中级数的 centroid/profile 声明（不解码二进制）。"""

    scans = 0
    centroid = 0
    profile = 0
    neither = 0
    reader = open_reader(handle.path)
    try:
        for spectrum in reader:
            try:
                scan_level = int(spectrum.ms_level)
            except (AttributeError, TypeError, ValueError):
                scan_level = 1
            if scan_level != level:
                continue
            scans += 1
            is_centroid = _cv_flag(spectrum, CENTROID_ACCESSION)
            is_profile = _cv_flag(spectrum, PROFILE_ACCESSION)
            if is_centroid:
                centroid += 1
            if is_profile:
                profile += 1
            if not is_centroid and not is_profile:
                neither += 1
    finally:
        close_reader(reader)
    return {
        "state": centroid_state(centroid, profile),
        "scansCentroid": centroid,
        "scansProfile": profile,
        "scansNeither": neither,
        "scans": scans,
        "source": "per-spectrum cvParam MS:1000127/MS:1000128",
    }


def _profile_refusal(centroid: dict[str, object], level: int) -> MsError:
    """构造「这是 profile 数据」的拒答消息。"""

    total = int(centroid.get("scans") or 0)
    profile = int(centroid.get("scansProfile") or 0)
    return MsError(
        "PROFILE_INPUT",
        f"这份 mzML 的 MS{level} 谱里有 {profile}/{total} 张逐谱声明为 profile："
        "每张谱是采样点，不是质心峰；把点当峰会算错峰数、峰高与同位素。"
        "先用 ms_convert(peakPicking='vendor' 或 'cwt') 重新转换；"
        "确实要看原始点时显式给 allowProfile=true，返回值会标 rowsAreProfilePoints。",
    )


def _check_centroid(centroid: dict[str, object], level: int, allow_profile: bool) -> None:
    """只有**已证** profile/mixed 才拒；unknown 放行。"""

    state = str(centroid.get("state"))
    if allow_profile:
        return
    if state in ("profile", "mixed"):
        raise _profile_refusal(centroid, level)


def level_plan(
    handle: MzmlHandle, requested: int | None, *, strict: bool
) -> tuple[int | None, str]:
    """决定这次用哪一级；``strict=False`` 时多级返回 ``(None, "ambiguous")``。

    这与 `ms_eic` 的规则一致：一级自动、多级不猜、没有「全部级数」。
    """

    require_spectra(handle)
    levels = present_scan_levels(handle)
    if requested is not None:
        return select_scan_level(handle, requested)
    if len(levels) == 1:
        return levels[0], "auto"
    if strict:
        return select_scan_level(handle, None)
    return None, "ambiguous"


def slice_width(rt_span: float, requested: float | None, max_slices: int) -> float:
    """决定切片宽度；给定时必须是正数。"""

    if requested is not None:
        width = float(requested)
        if not math.isfinite(width) or width <= 0:
            raise MsError("BAD_ARGUMENT", f"sliceMin 必须是正数（分钟），收到 {requested}。")
        return width
    span = max(0.0, float(rt_span))
    cap = max(1, int(max_slices))
    if span <= 0:
        return 1.0
    candidate = span / cap
    for choice in SLICE_CHOICES:
        if choice >= candidate:
            return choice
    return SLICE_CHOICES[-1]


def _levels_inventory(handle: MzmlHandle) -> list[dict[str, object]]:
    """索引里每一级的谱数与 RT 范围（不解码）。"""

    inventory: list[dict[str, object]] = []
    for level in present_scan_levels(handle):
        mask = handle.ms_levels == level
        times = handle.retention_times[mask]
        if times.size == 0:
            continue
        inventory.append(
            {
                "level": int(level),
                "scans": int(times.size),
                "rtRangeMin": [round(float(times.min()), 6), round(float(times.max()), 6)],
            }
        )
    return inventory


def _target_windows(
    targets: Sequence[float] | None, ppm: float | None, tol_da: float | None
) -> list[tuple[float, float]] | None:
    """把目标 m/z 变成一组闭区间；两个容差参数互斥。"""

    if not targets:
        return None
    if ppm is not None and tol_da is not None:
        raise MsError(
            "BAD_ARGUMENT",
            "targetsPpm 与 targetsTolDa 只能给一个：一个是相对容差，一个是绝对容差。",
        )
    if len(targets) > MAX_TARGETS:
        raise MsError(
            "TOO_MANY_TARGETS",
            f"targetsMz 最多 {MAX_TARGETS} 个，收到 {len(targets)} 个；"
            "更多目标请用 mzMin/mzMax 分段，或拆成多次调用。",
        )
    windows: list[tuple[float, float]] = []
    for value in targets:
        target = float(value)
        if not math.isfinite(target) or target <= 0:
            raise MsError("BAD_ARGUMENT", f"targetsMz 必须是正数，收到 {value}。")
        if tol_da is not None:
            half = float(tol_da)
        else:
            half = target * float(ppm if ppm is not None else 10.0) * 1e-6
        windows.append((target - half, target + half))
    return windows


def _target_mask(mz: np.ndarray, windows: Sequence[tuple[float, float]]) -> np.ndarray:
    """在已排序的 m/z 上按窗口取并集。"""

    order = np.argsort(mz)
    ordered = mz[order]
    mask = np.zeros(mz.size, dtype=bool)
    for low, high in windows:
        left = int(np.searchsorted(ordered, low, side="left"))
        right = int(np.searchsorted(ordered, high, side="right"))
        if right > left:
            mask[order[left:right]] = True
    return mask


def iter_scan_batches(
    handle: MzmlHandle,
    *,
    level: int,
    rt_min: float | None,
    rt_max: float | None,
    mz_min: float | None,
    mz_max: float | None,
    min_intensity: float | None,
    min_relative_percent: float | None,
    windows: Sequence[tuple[float, float]] | None,
) -> Iterator[ScanBatch]:
    """按扫描顺序流式产出过滤后的峰；一张谱进、一批峰出、立刻丢。"""

    index_by_id = {
        str(spectrum_id): index
        for index, spectrum_id in enumerate(handle.spectrum_ids.tolist())
    }
    percent = float(min_relative_percent or 0.0)
    reader = open_reader(handle.path)
    try:
        for spectrum in reader:
            try:
                retention_time = float(spectrum.scan_time_in_minutes())
            except (AttributeError, TypeError, ValueError):
                continue
            try:
                scan_level = int(spectrum.ms_level)
            except (AttributeError, TypeError, ValueError):
                scan_level = 1
            if scan_level != level:
                continue
            if rt_min is not None and retention_time < rt_min:
                continue
            if rt_max is not None and retention_time > rt_max:
                continue
            spectrum_id = str(spectrum.ID)
            scan_index = index_by_id.get(spectrum_id)
            if scan_index is None:
                # 索引阶段被跳过的谱（缺 RT/ID）不再出现，索引与流的对齐由它保证。
                continue
            mz = np.asarray(spectrum.mz, dtype=float)
            intensity = np.asarray(spectrum.i, dtype=float)
            decoded = int(mz.size)
            base = float(intensity.max()) if decoded else 0.0

            keep = np.ones(decoded, dtype=bool)
            if decoded:
                keep &= np.isfinite(mz) & np.isfinite(intensity)
            if mz_min is not None:
                keep &= mz >= mz_min
            if mz_max is not None:
                keep &= mz <= mz_max
            if windows is not None:
                keep &= _target_mask(mz, windows)
            if min_intensity is not None:
                keep &= intensity >= float(min_intensity)
            if percent > 0 and base > 0:
                keep &= intensity >= base * percent / 100.0

            kept_mz = mz[keep]
            kept_intensity = intensity[keep]
            above = (
                int(np.count_nonzero(kept_intensity >= base * 0.01))
                if base > 0 and kept_intensity.size
                else 0
            )
            yield ScanBatch(
                scan_index=scan_index,
                retention_time=retention_time,
                ms_level=scan_level,
                mz=kept_mz,
                intensity=kept_intensity,
                decoded_peaks=decoded,
                base_peak=base,
                peaks_above_1pct=above,
            )
    finally:
        close_reader(reader)


@dataclass
class _Clusters:
    """一次聚类的结果，按强度从高到低排好。"""

    centers: np.ndarray
    sums: np.ndarray
    order: np.ndarray
    starts: np.ndarray
    scan_ids: np.ndarray


def _cluster(mz: np.ndarray, intensity: np.ndarray, scan_ids: np.ndarray, ppm: float) -> _Clusters:
    """按 ``ppm`` 把相邻 m/z 合成一个簇（排序 + 相邻间隙）。"""

    if mz.size == 0:
        empty = np.zeros(0, dtype=float)
        return _Clusters(empty, empty, np.zeros(0, dtype=int), np.zeros(0, dtype=int), scan_ids)
    order = np.argsort(mz, kind="stable")
    sorted_mz = mz[order]
    sorted_intensity = intensity[order]
    sorted_scans = scan_ids[order]
    tolerance = np.maximum(sorted_mz * float(ppm) * 1e-6, 1e-9)
    new_cluster = np.empty(sorted_mz.size, dtype=bool)
    new_cluster[0] = True
    new_cluster[1:] = (sorted_mz[1:] - sorted_mz[:-1]) > tolerance[1:]
    starts = np.flatnonzero(new_cluster)
    sums = np.add.reduceat(sorted_intensity, starts)
    weighted = np.add.reduceat(sorted_mz * sorted_intensity, starts)
    centers = np.divide(
        weighted, sums, out=np.zeros_like(sums), where=sums > 0
    )
    rank = np.argsort(sums)[::-1]
    return _Clusters(centers, sums, rank, starts, sorted_scans)


def _unique_scans(clusters: _Clusters, index: int) -> int:
    """某个簇里出现过多少张不同的扫描。"""

    start = int(clusters.starts[index])
    end = (
        int(clusters.starts[index + 1])
        if index + 1 < clusters.starts.size
        else int(clusters.scan_ids.size)
    )
    if end <= start:
        return 0
    return int(np.unique(clusters.scan_ids[start:end]).size)


class _Background:
    """按「多数扫描里都出现」收集背景候选；只报告，不扣除。"""

    def __init__(self, ppm: float) -> None:
        self.ppm = float(ppm)
        self.mz: list[np.ndarray] = []
        self.intensity: list[np.ndarray] = []
        self.scans: list[np.ndarray] = []

    def add(self, batch: ScanBatch) -> None:
        if batch.mz.size == 0:
            return
        take = min(BACKGROUND_PEAKS_PER_SCAN, batch.mz.size)
        if take < batch.mz.size:
            top = np.argpartition(batch.intensity, -take)[-take:]
            mz = batch.mz[top]
            intensity = batch.intensity[top]
        else:
            mz = batch.mz
            intensity = batch.intensity
        self.mz.append(mz)
        self.intensity.append(intensity)
        self.scans.append(np.full(mz.size, batch.scan_index, dtype=np.int32))

    def top(self, scans_in_window: int, percent: float) -> dict[str, object]:
        if not self.mz or scans_in_window <= 0:
            return {
                "criterion": f"present in >={percent:g}% of scans",
                "binsMeetingCriterion": 0,
                "top": [],
            }
        mz = np.concatenate(self.mz)
        intensity = np.concatenate(self.intensity)
        scan_ids = np.concatenate(self.scans)
        clusters = _cluster(mz, intensity, scan_ids, self.ppm)
        threshold = max(1, int(math.ceil(scans_in_window * float(percent) / 100.0)))
        present = np.array(
            [_unique_scans(clusters, index) for index in range(clusters.centers.size)],
            dtype=int,
        )
        candidates = np.flatnonzero(present >= threshold)
        if candidates.size == 0:
            return {
                "criterion": f"present in >={percent:g}% of scans",
                "binsMeetingCriterion": 0,
                "top": [],
            }
        sums = clusters.sums[candidates]
        presence = present[candidates]
        means = sums / np.maximum(presence, 1)
        rank = np.argsort(means)[::-1][:BACKGROUND_TOP_N]
        top = [
            {
                "mz": round(float(clusters.centers[candidates[index]]), 5),
                "scansPresent": int(presence[index]),
                "meanIntensity": round(float(means[index]), 3),
            }
            for index in rank
        ]
        return {
            "criterion": f"present in >={percent:g}% of scans; ranked by mean intensity per presence",
            "binsMeetingCriterion": int(candidates.size),
            "top": top,
            "note": "持续性不等于背景：这里只报告，不扣除；请结合切片 top 判断。",
        }


def _slice_top(
    mz: np.ndarray,
    intensity: np.ndarray,
    scan_ids: np.ndarray,
    *,
    ppm: float,
    top_n: int,
) -> list[dict[str, object]]:
    if mz.size == 0:
        return []
    clusters = _cluster(mz, intensity, scan_ids, ppm)
    result: list[dict[str, object]] = []
    for index in clusters.order[: max(0, top_n)]:
        result.append(
            {
                "mz": round(float(clusters.centers[index]), 5),
                "intensity": round(float(clusters.sums[index]), 3),
                "scansPresent": _unique_scans(clusters, int(index)),
            }
        )
    return result


def _rt_span(handle: MzmlHandle, level: int, rt_min: float | None, rt_max: float | None) -> tuple[float, float]:
    mask = handle.ms_levels == level
    times = handle.retention_times[mask]
    if times.size == 0:
        raise MsError("NO_SCANS_IN_RANGE", f"文件里没有 MS{level} 的谱。")
    low = float(times.min())
    high = float(times.max())
    if rt_min is not None:
        low = max(low, float(rt_min))
    if rt_max is not None:
        high = min(high, float(rt_max))
    if high < low:
        raise MsError(
            "NO_SCANS_IN_RANGE",
            f"RT 窗口 [{rt_min}, {rt_max}] 内没有 MS{level} 的谱；"
            f"文件里 MS{level} 的 RT 范围是 {float(times.min()):.4f}–{float(times.max()):.4f} min。",
        )
    return low, high


def overview(
    handle: MzmlHandle,
    *,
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
    background_percent: float = DEFAULT_BACKGROUND_PERCENT,
    allow_profile: bool = False,
) -> dict[str, object]:
    """一遍流式遍历，返回一屏「这段数据里有什么」的摘要。"""

    require_spectra(handle)
    level, source = level_plan(handle, scan_ms_level, strict=False)
    levels = _levels_inventory(handle)
    base: dict[str, object] = {
        "mzmlPath": str(handle.path),
        "scanCount": handle.scan_count,
        "levels": levels,
        "scanLevelVerified": handle.unreadable_level_scans == 0,
        "scanMsLevel": level,
        "scanLevelSource": source,
        "warnings": list(handle.warnings),
    }
    if level is None:
        base["slices"] = None
        base["slicesOmitted"] = "MULTIPLE_MS_LEVELS"
        base["hint"] = (
            "文件里有多个 ms level；先用 scanMsLevel 指定一级，"
            "再取切片。没有『全部级数』这一档：把 MS1 与 MS2 的峰混在一张表里没有物理含义。"
        )
        return base

    centroid = centroid_inventory(handle, level)
    _check_centroid(centroid, level, allow_profile)
    base["centroid"] = centroid
    if str(centroid.get("state")) == "unknown":
        base["warnings"] = [
            *list(base["warnings"]),
            f"有 {int(centroid.get('scansNeither') or 0)} 张 MS{level} 谱没有 centroid/profile 声明；"
            "无法确认峰表是不是质心峰（state=unknown）。",
        ]
    if allow_profile and str(centroid.get("state")) in ("profile", "mixed"):
        base["warnings"] = [
            *list(base["warnings"]),
            "allowProfile=true：按文件里的原始点处理；这些行是采样点，不是质心峰。",
        ]

    rt_low, rt_high = _rt_span(handle, level, rt_min, rt_max)
    width = slice_width(rt_high - rt_low, slice_min, max_slices)
    start_key = int(math.floor(rt_low / width))
    end_key = int(math.floor(rt_high / width))
    if slice_min is not None and end_key - start_key + 1 > max(1, int(max_slices)):
        raise MsError(
            "SLICE_BUDGET_EXCEEDED",
            f"sliceMin={slice_min} 会把这段数据切成 {end_key - start_key + 1} 段，"
            f"超过 maxSlices={max_slices}；调大 sliceMin 或 maxSlices。",
        )

    # 背景只是提示，不必逐谱都收：超长运行按固定步长抽样，避免把几十万张谱的
    # top-100 全留在内存里（上限约 2000 谱 × 100 峰）。
    level_times = handle.retention_times[handle.ms_levels == level]
    if rt_min is not None:
        level_times = level_times[level_times >= rt_min]
    if rt_max is not None:
        level_times = level_times[level_times <= rt_max]
    background_stride = max(1, int(level_times.size) // 2000)
    background_seen = 0

    batches = iter_scan_batches(
        handle,
        level=level,
        rt_min=rt_min,
        rt_max=rt_max,
        mz_min=mz_min,
        mz_max=mz_max,
        min_intensity=min_intensity,
        min_relative_percent=min_relative_percent,
        windows=None,
    )

    slice_mz: dict[int, list[np.ndarray]] = {}
    slice_intensity: dict[int, list[np.ndarray]] = {}
    slice_scans: dict[int, list[np.ndarray]] = {}
    slice_stats: dict[int, dict[str, float]] = {}
    background = _Background(overview_ppm)
    peak_counts: list[int] = []
    peaks_read = 0
    peaks_kept = 0
    scans_in_window = 0
    scans_with_peaks = 0
    empty_scans = 0
    tic_apex: tuple[float, float] | None = None
    mz_low: float | None = None
    mz_high: float | None = None

    for batch in batches:
        scans_in_window += 1
        peaks_read += batch.decoded_peaks
        peak_counts.append(batch.decoded_peaks)
        if batch.decoded_peaks == 0:
            empty_scans += 1
        kept = int(batch.mz.size)
        peaks_kept += kept
        if kept:
            scans_with_peaks += 1
            if mz_low is None or float(batch.mz.min()) < mz_low:
                mz_low = float(batch.mz.min())
            if mz_high is None or float(batch.mz.max()) > mz_high:
                mz_high = float(batch.mz.max())
        tic = float(batch.intensity.sum())
        if tic_apex is None or tic > tic_apex[1]:
            tic_apex = (batch.retention_time, tic)

        key = int(math.floor(batch.retention_time / width))
        slice_mz.setdefault(key, []).append(batch.mz)
        slice_intensity.setdefault(key, []).append(batch.intensity)
        slice_scans.setdefault(key, []).append(
            np.full(batch.mz.size, batch.scan_index, dtype=np.int32)
        )
        stats = slice_stats.setdefault(
            key,
            {
                "scans": 0.0,
                "peaks": 0.0,
                "ticSum": 0.0,
                "ticApex": 0.0,
                "apexRt": 0.0,
                "above1pct": 0.0,
                "rtLow": math.inf,
                "rtHigh": -math.inf,
            },
        )
        stats["scans"] += 1
        stats["peaks"] += kept
        stats["ticSum"] += tic
        stats["above1pct"] += batch.peaks_above_1pct
        stats["rtLow"] = min(stats["rtLow"], batch.retention_time)
        stats["rtHigh"] = max(stats["rtHigh"], batch.retention_time)
        if tic > stats["ticApex"]:
            stats["ticApex"] = tic
            stats["apexRt"] = batch.retention_time
        if kept and background_seen % background_stride == 0:
            background.add(batch)
        background_seen += 1

    slices: list[dict[str, object]] = []
    for key in range(start_key, end_key + 1):
        stats = slice_stats.get(key)
        mz_chunks = slice_mz.get(key)
        left = max(key * width, rt_low)
        right = min((key + 1) * width, rt_high)
        if not stats or not mz_chunks:
            slices.append(
                {
                    "rtMin": [round(left, 6), round(right, 6)],
                    "scansRtRange": None,
                    "scans": 0,
                    "peaks": 0,
                    "ticApex": None,
                    "ticMean": None,
                    "peaksAbove1Pct": 0,
                    "top": [],
                }
            )
            continue
        mz = np.concatenate(mz_chunks)
        intensity = np.concatenate(slice_intensity[key])
        scan_ids = np.concatenate(slice_scans[key])
        scans_count = int(stats["scans"])
        slices.append(
            {
                "rtMin": [round(left, 6), round(right, 6)],
                "scansRtRange": [
                    round(float(stats["rtLow"]), 6),
                    round(float(stats["rtHigh"]), 6),
                ],
                "scans": scans_count,
                "peaks": int(stats["peaks"]),
                "ticApex": {
                    "rtMin": round(float(stats["apexRt"]), 6),
                    "intensity": round(float(stats["ticApex"]), 3),
                },
                "ticMean": round(float(stats["ticSum"]) / scans_count, 3) if scans_count else None,
                "peaksAbove1Pct": int(stats["above1pct"]),
                "top": _slice_top(
                    mz, intensity, scan_ids, ppm=overview_ppm, top_n=top_peaks
                ),
            }
        )

    counts = np.asarray(peak_counts, dtype=int)
    max_count = int(counts.max()) if counts.size else 0
    median_count = int(np.median(counts)) if counts.size else 0
    at_max = float((counts == max_count).mean()) if counts.size and max_count else 0.0
    cap_suspected = bool(
        max_count >= CAP_MIN_PEAKS and max_count == median_count and at_max >= 0.9
    )
    if cap_suspected:
        base["warnings"] = [
            *list(base["warnings"]),
            f"{at_max * 100:.1f}% 的扫描恰好 {max_count} 个峰（等于中位数），"
            "疑似采集/导出端的每扫描峰数上限；峰表只承载了部分离子，缺的峰不在文件里。",
        ]
    if peaks_kept < peaks_read:
        base["warnings"] = [
            *list(base["warnings"]),
            f"写出 {peaks_kept} / 共 {peaks_read} 个峰；被过滤掉的不代表不存在。",
        ]

    base.update(
        {
            "rtRangeMin": [round(rt_low, 6), round(rt_high, 6)],
            "mzRange": [
                round(mz_low, 5) if mz_low is not None else None,
                round(mz_high, 5) if mz_high is not None else None,
            ],
            "sliceMin": width,
            "sliceCount": len(slices),
            "slices": slices,
            "background": {
                **background.top(scans_in_window, background_percent),
                "sampledEveryNthScan": background_stride,
            },
            "peaks": {
                "total": peaks_kept,
                "read": peaks_read,
                "perScan": {
                    "min": int(counts.min()) if counts.size else 0,
                    "median": median_count,
                    "max": max_count,
                },
                "atMaxShare": round(at_max, 4),
                "capSuspected": cap_suspected,
            },
            "scansInWindow": scans_in_window,
            "scansWithPeaks": scans_with_peaks,
            "emptyScans": empty_scans,
            "ticApex": (
                None
                if tic_apex is None
                else {
                    "rtMin": round(float(tic_apex[0]), 6),
                    "intensity": round(float(tic_apex[1]), 3),
                }
            ),
            "percentileUnit": "counts",
            "rowsAreProfilePoints": bool(
                allow_profile and str(centroid.get("state")) in ("profile", "mixed")
            ),
        }
    )
    return base


def prepare_export(
    handle: MzmlHandle,
    *,
    scan_ms_level: int | None = None,
    rt_min: float | None = None,
    rt_max: float | None = None,
    mz_min: float | None = None,
    mz_max: float | None = None,
    min_intensity: float | None = None,
    min_relative_percent: float | None = None,
    targets: Sequence[float] | None = None,
    targets_ppm: float | None = None,
    targets_tol_da: float | None = None,
    allow_profile: bool = False,
) -> tuple[ExportPlan, Iterator[ScanBatch]]:
    """校验级数与质心状态，返回计划 + 逐扫描的批次生成器。

    级数规则是 ``strict=True``：多级且未指定就拒答（与 `ms_eic` 一致）。
    """

    require_spectra(handle)
    level, source = level_plan(handle, scan_ms_level, strict=True)
    assert level is not None
    centroid = centroid_inventory(handle, level)
    _check_centroid(centroid, level, allow_profile)
    windows = _target_windows(targets, targets_ppm, targets_tol_da)

    mask = handle.ms_levels == level
    times = handle.retention_times[mask]
    total = int(times.size)
    in_window_times = times
    if rt_min is not None:
        in_window_times = in_window_times[in_window_times >= rt_min]
    if rt_max is not None:
        in_window_times = in_window_times[in_window_times <= rt_max]
    in_window = int(in_window_times.size)
    rt_filtered = in_window < total
    level_filtered = total < int(handle.scan_count)
    peak_filtered = any(
        value is not None
        for value in (mz_min, mz_max, min_intensity, min_relative_percent)
    ) or bool(windows)
    plan = ExportPlan(
        scan_ms_level=level,
        scan_level_source=source,
        scans_total=handle.scan_count,
        scans_in_window=in_window,
        rt_filtered=rt_filtered,
        subset=bool(rt_filtered or level_filtered or peak_filtered),
        centroid=centroid,
    )
    generator = iter_scan_batches(
        handle,
        level=level,
        rt_min=rt_min,
        rt_max=rt_max,
        mz_min=mz_min,
        mz_max=mz_max,
        min_intensity=min_intensity,
        min_relative_percent=min_relative_percent,
        windows=windows,
    )
    return plan, generator

