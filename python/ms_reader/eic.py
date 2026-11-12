"""提取离子色谱（EIC）：**一个** m/z 窗口沿保留时间走出来的曲线。

每一条设计都对应一个实测结论或一条工作区纪律：

* **容差只有两种写法**：``ppm``（相对，缺省 10）或 ``tolDa``（绝对），二选一，窗口闭区间，
  相对基准是调用方给的中心。缺省值在标称质量数据上是危险的——实测一份单位分辨 GC-EI 数据，
  1–200 ppm 六个档位的结果**逐点完全相同**、93.6% 的扫描窗口为空、空窗口时最近的峰中位在
  **975 ppm**（≈0.039 Da）之外。所以空曲线必须给出原因，见下面的诊断。
* **只看一个 ms level**：MS1 里的 m/z 是母离子、MS2 里同一个 m/z 是碎片，把两者加进同一条曲线
  没有物理含义，却每一级都不报错。文件里多于一种级数而调用方没指定时**拒答**，不猜；
  也没有"全部级数"这一档（``scanMsLevel = 0`` 直接报错）。
* **0 有两种含义**：``scanPeakCount == 0`` 是"这张谱没有数据点（未测）"，
  ``windowPeakCount == 0 且 scanPeakCount > 0`` 是"测了，窗口内没有峰"。两者都写进 CSV 的独立列，
  不靠猜。
* **空曲线要能自证为什么空**：给出"窗前最近峰"距中心的 ppm，把"窗口选错"与"真的没检出"分开。
* **轴一致性可被外部复算**：``rt_axis_digest`` 只覆盖 (msLevel, RT 数组, stride)，且 RT 用与 CSV
  相同的 6 位小数——脚本拿 CSV 的第一列就能自己重算，独立验证"这两条曲线是不是同一根轴"。
"""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

import numpy as np

from . import mzml_reader
from .errors import MsError
from .mzml_reader import (
    MzmlHandle,
    describe_scan_levels,
    select_scan_level,
)

#: 容差缺省值（ppm）。**必须与工具 schema 里 `ppm` 声明的默认值一致**，
#: 否则模型看到的是"声称 10、实际按别的数走"的错位。
DEFAULT_PPM = 10.0

#: 句柄上最多缓存几条 EIC 曲线。同一份数据上反复调同一个查询很常见，重算要再遍历一遍全部谱。
EIC_CACHE_ENTRIES = 4

#: `unit_resolution_tolerance` 的阈值：半个标称质量（Da）。
UNIT_RESOLUTION_TOL_DA = 0.25

#: `few_points` 的阈值：少于这么多点，apex 与形状都不可靠。
MIN_POINTS = 5

#: `window_much_narrower_than_peak_spacing` 的倍数阈值：窗前最近峰离中心的距离超过当前容差的
#: 这么多倍，才算"不是没检出，是容差框不住"。取 2 是刻意的保守值——只比容差大一点点的峰，
#: 收窄一点窗口就能框住，不值得用这条诊断去否定整条曲线。
NARROW_WINDOW_FACTOR = 2.0

#: 同上那条诊断的"大部分窗口是空的"阈值（占**有数据点**的谱的比例）。
#: 实测依据：默认 10 ppm 在一份单位分辨 GC-EI 数据上，**96.7%** 的有数据谱窗口为空、
#: 窗前最近峰中位 **1250 ppm** 之外，但因为个别扫描点恰好命中，曲线并不是全 0——
#: 只按"全部为空"触发，会让这条诊断在最需要它的时候沉默。
MOSTLY_EMPTY_FRACTION = 0.5

#: `combine` 的取值。
COMBINE_METHODS = ("sum", "max")


def default_label(mz: float) -> str:
    """不给 ``label`` 时用它生成曲线名字（如 ``mz100.05``）。"""

    text = f"{float(mz):.4f}".rstrip("0").rstrip(".")
    return f"mz{text or '0'}"


def _round6(value: object) -> float | None:
    """把回显用的浮点值收成 6 位小数（``None`` 原样返回）。"""

    if value is None:
        return None
    return round(float(value), 6)


def resolve_window(
    mz: float,
    *,
    ppm: float | None = None,
    tol_da: float | None = None,
) -> dict[str, Any]:
    """把（中心 m/z, 容差）解析成一个闭区间窗口，并说明容差从哪来。

    窗口半宽：``ppm`` 时是 ``mz * ppm * 1e-6``（相对中心），``tolDa`` 时是 ``tolDa``（绝对）。
    两端都算命中（闭区间），与 :func:`ms_reader.mzml_reader.tic_from_spectra` 的口径一致。

    :param mz: 离子中心 m/z（Th），必须 > 0。
    :param ppm: 相对容差；与 ``tol_da`` 只能给一个。都不给时用 :data:`DEFAULT_PPM`。
    :param tol_da: 绝对容差（Da）。
    :returns: 含 ``mz`` / ``ppm`` / ``tolDa`` / ``windowLow`` / ``windowHigh`` /
        ``toleranceSource``（``default-ppm`` / ``explicit-ppm`` / ``explicit-tolDa``）的字典。
    :raises MsError: 中心非法（``BAD_MZ``）、两个容差同时给出（``TOLERANCE_CONFLICT``）、
        容差非正（``BAD_TOLERANCE``）。
    """

    center = float(mz)
    if not np.isfinite(center) or center <= 0:
        raise MsError("BAD_MZ", f"离子中心 mz 必须是有限正数，收到 {mz!r}。")

    if ppm is not None and tol_da is not None:
        raise MsError(
            "TOLERANCE_CONFLICT",
            "ppm 与 tolDa 只能给一个：它们描述的是同一个窗口半宽，同时给出时无法判断"
            "该用哪一个（不做'谁优先'的猜测）。",
        )

    if tol_da is not None:
        half = float(tol_da)
        if not np.isfinite(half) or half <= 0:
            raise MsError("BAD_TOLERANCE", f"tolDa 必须是有限正数，收到 {tol_da!r}。")
        used_ppm: float | None = None
        source = "explicit-tolDa"
    else:
        used_ppm = DEFAULT_PPM if ppm is None else float(ppm)
        if not np.isfinite(used_ppm) or used_ppm <= 0:
            raise MsError("BAD_TOLERANCE", f"ppm 必须是有限正数，收到 {ppm!r}。")
        half = center * used_ppm * 1e-6
        source = "default-ppm" if ppm is None else "explicit-ppm"

    return {
        "mz": center,
        "ppm": used_ppm,
        "tolDa": None if tol_da is None else float(tol_da),
        "halfWidth": half,
        "windowLow": center - half,
        "windowHigh": center + half,
        "toleranceSource": source,
    }


def rt_axis_digest(scan_ms_level: int, stride: int, retention_times: Sequence[float]) -> str:
    """曲线所用 RT 轴的短摘要（sha1 前 8 位）。

    **只覆盖 (msLevel, stride, RT 数组)**，不含 m/z——所以同一份文件、同一组过滤参数下，
    不同离子的曲线得到同一个摘要；这正是"能不能逐点比较"的判据。

    RT 用 ``%.6f`` 格式化，与落盘 CSV 里的 ``retentionTimeMin`` 列**逐字相同**，
    因此脚本可以拿 CSV 的第一列自己重算这个摘要（见 ``rtAxisDigestRecipe``）。
    """

    blob = f"{int(scan_ms_level)}|{int(stride)}|" + ";".join(
        f"{float(rt):.6f}" for rt in retention_times
    )
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:8]


def rt_axis_digest_recipe() -> str:
    """把摘要算法写成一句可照做的说明，随 sidecar 落盘。"""

    return (
        'sha1(scanMsLevel + "|" + stride + "|" + join(";", 每行 retentionTimeMin 按 "%.6f"))[:8]；'
        "scanMsLevel 与 stride 见本 sidecar，retentionTimeMin 取 CSV 第一行数据起的第 6 列。"
    )


def _curve_key(
    *,
    mz: float,
    ppm: float | None,
    tol_da: float | None,
    scan_ms_level: int,
    combine: str,
    rt_min: float | None,
    rt_max: float | None,
    stride: int,
) -> str:
    """缓存键：决定曲线内容的参数一个不少，决定回传视图的（top_n 等）一个不多。"""

    return "|".join(
        [
            f"{mz!r}",
            f"{ppm!r}",
            f"{tol_da!r}",
            f"{int(scan_ms_level)}",
            combine,
            f"{rt_min!r}",
            f"{rt_max!r}",
            f"{int(stride)}",
        ]
    )


def _compute_curve(
    handle: MzmlHandle,
    *,
    window: dict[str, Any],
    scan_ms_level: int,
    combine: str,
    rt_min: float | None,
    rt_max: float | None,
    stride: int,
) -> dict[str, Any]:
    """一次遍历算出曲线与全部诊断（不含 ``topPoints`` / 参数回显，那些与曲线无关）。"""

    center = float(window["mz"])
    low = float(window["windowLow"])
    high = float(window["windowHigh"])
    levels = handle.ms_levels
    times = handle.retention_times

    inside_level = levels == scan_ms_level
    inside_rt = np.ones(handle.scan_count, dtype=bool)
    if rt_min is not None:
        inside_rt &= times >= float(rt_min)
    if rt_max is not None:
        inside_rt &= times <= float(rt_max)

    points = np.flatnonzero(inside_level & inside_rt)[::stride]
    scans_skipped_other_levels = int(np.count_nonzero(~inside_level))
    scans_skipped_outside_rt = int(np.count_nonzero(inside_level & ~inside_rt))

    if points.size == 0:
        inside = times[inside_level]
        detail = (
            f"本文件 MS{scan_ms_level} 的 RT 范围是 "
            f"{float(inside.min()):.4f}–{float(inside.max()):.4f} min。"
            if inside.size
            else "本文件没有该级数的谱。"
        )
        raise MsError(
            "RT_RANGE_EMPTY",
            "按 ms level 与保留时间过滤之后一张谱都不剩，没有曲线可算。" + detail,
        )

    retention = times[points].copy()
    intensity = np.zeros(points.size, dtype=float)
    window_peaks = np.zeros(points.size, dtype=np.int64)
    scan_peaks = np.zeros(points.size, dtype=np.int64)
    gaps_ppm: list[float] = []
    empty_scans = 0

    for position, index in enumerate(points.tolist()):
        # 走模块属性而不是本地名：这样读谱只有一个补丁点
        # （`ms_reader.mzml_reader.read_spectrum_by_index`），测试与将来的调用方都只需记住一个。
        mz_values, intensity_values, _, _, _ = mzml_reader.read_spectrum_by_index(
            handle, int(index)
        )
        finite = np.isfinite(mz_values) & np.isfinite(intensity_values)
        mz_values = mz_values[finite]
        intensity_values = intensity_values[finite]
        count_in_scan = int(mz_values.size)
        scan_peaks[position] = count_in_scan
        if count_in_scan == 0:
            empty_scans += 1
            continue
        mask = (mz_values >= low) & (mz_values <= high)
        hits = int(np.count_nonzero(mask))
        window_peaks[position] = hits
        if hits:
            selected = intensity_values[mask]
            intensity[position] = (
                float(selected.sum()) if combine == "sum" else float(selected.max())
            )
        else:
            # 只有空窗口才需要"最近峰有多远"——它是把"窗口选错"与"没检出"分开的唯一依据。
            gap = float(np.min(np.abs(mz_values - center)))
            gaps_ppm.append(gap / center * 1e6)

    max_intensity = float(intensity.max()) if intensity.size else 0.0
    apex_position = int(np.argmax(intensity)) if intensity.size else -1
    points_with_peak = int(np.count_nonzero(window_peaks > 0))
    points_empty_scan = int(np.count_nonzero(scan_peaks == 0))
    points_without_peak = int(
        np.count_nonzero((window_peaks == 0) & (scan_peaks > 0))
    )
    nearest_median = float(np.median(gaps_ppm)) if gaps_ppm else None

    findings: list[dict[str, str]] = []

    def add_finding(code: str, detail: str) -> None:
        findings.append({"code": code, "detail": detail})

    if points_with_peak == 0:
        detail = (
            f"m/z {center:.4f} 的窗口 {low:.5f}–{high:.5f} 在全部 {points.size} 个扫描点里"
            "一个峰都没框住。"
        )
        if nearest_median is not None:
            detail += (
                f"窗前最近的峰距中心中位 {nearest_median:.1f} ppm"
                f"（≈{nearest_median * center * 1e-6:.5f} Da）。"
            )
        add_finding("no_peaks_in_window", detail)

    effective_ppm = (
        float(window["ppm"])
        if window["ppm"] is not None
        else float(window["tolDa"]) / center * 1e6
    )
    # "没框住"的分母是**有数据点**的谱：空谱是"未测"，不该算进"窗口选错"的账里。
    scanned_points = int(points.size) - points_empty_scan
    empty_ratio = points_without_peak / scanned_points if scanned_points > 0 else 0.0
    if (
        empty_ratio >= MOSTLY_EMPTY_FRACTION
        and nearest_median is not None
        and nearest_median > effective_ppm * NARROW_WINDOW_FACTOR
    ):
        add_finding(
            "window_much_narrower_than_peak_spacing",
            f"{points_without_peak}/{scanned_points} 张有数据的谱（{empty_ratio:.1%}）在该窗口内没有峰，"
            f"而窗前最近的峰中位在 {nearest_median:.1f} ppm 之外（当前容差折合 {effective_ppm:.2f} ppm，"
            f"阈值 {NARROW_WINDOW_FACTOR:g} 倍）。这不是'没检出'，是容差框不住："
            "标称质量 / 单位分辨数据请改用 tolDa（例如 0.3–0.5）。",
        )

    window_peak_max = int(window_peaks.max()) if window_peaks.size else 0
    if window_peak_max > 1 and combine == "sum":
        add_finding(
            "tolerance_covers_neighbour_peaks",
            f"有扫描点在一个窗口里框住了最多 {window_peak_max} 个峰，而 combine='sum' 把它们"
            "加在了一起：容差放宽时 sum 会把外来峰算进来、整条曲线被抬高。"
            "用 combine='max' 再跑一次，两条形状差很多就说明该收窄窗口。",
        )

    if window["tolDa"] is not None and float(window["tolDa"]) >= UNIT_RESOLUTION_TOL_DA:
        add_finding(
            "unit_resolution_tolerance",
            f"tolDa = {float(window['tolDa']):g} Da 已达半个标称质量（≥{UNIT_RESOLUTION_TOL_DA:g}），"
            "这是标称质量窗口，不能当高分辨容差用。",
        )

    if points.size < MIN_POINTS:
        add_finding(
            "few_points",
            f"曲线只有 {points.size} 个点（少于 {MIN_POINTS}），apex 与形状都不可靠"
            "（被 rtMin/rtMax 或 stride 缩减过？）。",
        )

    if stride > 1:
        add_finding(
            "stride_used",
            f"stride = {stride}，曲线被抽样：apex 可能落在被跳过的扫描点之间。",
        )

    unreadable = int(getattr(handle, "unreadable_level_scans", 0))
    if unreadable:
        add_finding(
            "scan_level_unverified",
            f"文件里有 {unreadable} 张谱没有可用的 ms level 标注（缺失或非法值），已按 MS1 记入索引："
            "这条曲线的级数是缺省来的，不是读出来的。"
            f"本文件读到的级数分布：{describe_scan_levels(handle)}。",
        )

    return {
        "retentionTimes": retention,
        "intensity": intensity,
        "windowPeakCount": window_peaks,
        "scanPeakCount": scan_peaks,
        "pointCount": int(points.size),
        "scansTotal": int(handle.scan_count),
        "scansSkippedOtherLevels": scans_skipped_other_levels,
        "scansSkippedOutsideRt": scans_skipped_outside_rt,
        "rtStartMin": float(retention.min()),
        "rtEndMin": float(retention.max()),
        "apexRetentionTimeMin": (
            float(retention[apex_position]) if max_intensity > 0 else None
        ),
        "apexIntensity": max_intensity,
        "totalIntensity": float(intensity.sum()),
        "maxIntensity": max_intensity,
        "pointsWithPeak": points_with_peak,
        "pointsWithoutPeak": points_without_peak,
        "pointsEmptyScan": points_empty_scan,
        "peaksInWindowTotal": int(window_peaks.sum()),
        "windowPeakCountMedian": float(np.median(window_peaks)) if window_peaks.size else 0.0,
        "windowPeakCountMax": window_peak_max,
        "nearestPeakPpmMedian": nearest_median,
        "rtAxisDigest": rt_axis_digest(scan_ms_level, stride, retention),
        "scanLevelVerified": unreadable == 0,
        "scanLevelUnreadableScans": unreadable,
        "findings": findings,
        "warnings": [f"有 {empty_scans} 张谱图没有数据点，其强度记为 0。"] if empty_scans else [],
    }


def extract_eic(
    handle: MzmlHandle,
    *,
    mz: float,
    ppm: float | None = None,
    tol_da: float | None = None,
    scan_ms_level: int | None = None,
    combine: str = "sum",
    rt_min: float | None = None,
    rt_max: float | None = None,
    stride: int = 1,
    top_n: int = 5,
) -> dict[str, Any]:
    """算出**一个**离子的 EIC，并给出摘要、诊断与参数回显。

    :param handle: 已建索引的文件句柄。
    :param mz: 离子中心 m/z。
    :param ppm: 相对容差；``tol_da`` 与它二选一；都不给用 :data:`DEFAULT_PPM`。
    :param tol_da: 绝对容差（Da），给了它就不使用 ppm。
    :param scan_ms_level: 只看这一级数的谱（整数 ≥ 1）。缺省时：文件只有一级就用它，
        多于一级则**拒答**（``MSLEVEL_AMBIGUOUS``）。
    :param combine: ``sum``（缺省）或 ``max``——一个扫描点里窗口框住多个峰时的取法。
    :param rt_min: 只保留该 RT 以上的扫描点（闭区间）。
    :param rt_max: 只保留该 RT 以下的扫描点（闭区间）。
    :param stride: 每 N 个**通过过滤的**扫描点取一个。
    :param top_n: 内联回传的最强点个数（完整曲线不在这里）。
    :returns: 可直接 JSON 序列化的字典（曲线数组也在里面，由 service 层决定是否落盘后剔除）。
    :raises MsError: 见各 ``code``：``BAD_MZ`` / ``TOLERANCE_CONFLICT`` / ``BAD_TOLERANCE`` /
        ``BAD_MS_LEVEL`` / ``MS_LEVEL_NOT_PRESENT`` / ``MSLEVEL_AMBIGUOUS`` / ``BAD_RT_RANGE`` /
        ``BAD_STRIDE`` / ``BAD_COMBINE`` / ``RT_RANGE_EMPTY``。
    """

    if combine not in COMBINE_METHODS:
        raise MsError(
            "BAD_COMBINE",
            f"combine 只能是 {' 或 '.join(COMBINE_METHODS)}，收到 {combine!r}。",
        )
    if stride < 1:
        raise MsError("BAD_STRIDE", f"stride 至少为 1，收到 {stride}。")
    if rt_min is not None and rt_max is not None and float(rt_min) > float(rt_max):
        raise MsError(
            "BAD_RT_RANGE",
            f"rtMin ({rt_min}) 不能大于 rtMax ({rt_max})；两端都是闭区间。",
        )

    window = resolve_window(mz, ppm=ppm, tol_da=tol_da)
    level, level_source = select_scan_level(handle, scan_ms_level)

    key = _curve_key(
        mz=window["mz"],
        ppm=window["ppm"],
        tol_da=window["tolDa"],
        scan_ms_level=level,
        combine=combine,
        rt_min=rt_min,
        rt_max=rt_max,
        stride=int(stride),
    )
    cache: dict[str, Any] = getattr(handle, "_derived_cache", None)  # type: ignore[assignment]
    if cache is None:  # 手工构造的句柄（测试）可能没有这个字段
        cache = {}
        handle._derived_cache = cache  # type: ignore[attr-defined]
    cached = cache.get(f"eic:{key}")
    if cached is None:
        cached = _compute_curve(
            handle,
            window=window,
            scan_ms_level=level,
            combine=combine,
            rt_min=rt_min,
            rt_max=rt_max,
            stride=int(stride),
        )
        if len(cache) >= EIC_CACHE_ENTRIES:
            cache.pop(next(iter(cache)))
        cache[f"eic:{key}"] = cached

    label = default_label(window["mz"])
    result = dict(cached)  # 浅拷贝：调用方可以安全地删键，不会污染缓存
    retention: np.ndarray = result["retentionTimes"]
    intensity: np.ndarray = result["intensity"]
    count = min(max(1, int(top_n)), int(retention.size))
    order = np.argsort(intensity)[::-1][:count]
    result["topPoints"] = [
        [round(float(retention[i]), 6), round(float(intensity[i]), 6)]
        for i in sorted(order.tolist(), key=lambda i: float(retention[i]))
    ]
    # 窗口边界与容差按 6 位小数回显：`mz + half` 会带出 1e-14 级的浮点噪声（如 144.99249999999998），
    # 那既难读也没有意义。6 位小数（1e-6 Da）比 CSV 的 mz 定点精度（1e-5 Da）还细，落盘结果不受影响。
    result["query"] = {
        "mz": window["mz"],
        "label": label,
        "ppm": _round6(window["ppm"]),
        "tolDa": _round6(window["tolDa"]),
        "toleranceSource": window["toleranceSource"],
        "windowLow": _round6(window["windowLow"]),
        "windowHigh": _round6(window["windowHigh"]),
        "scanMsLevel": int(level),
        "scanLevelSource": level_source,
        "combine": combine,
        "rtMin": rt_min,
        "rtMax": rt_max,
        "stride": int(stride),
        "topN": int(top_n),
    }
    result["rtAxisDigestRecipe"] = rt_axis_digest_recipe()
    return result
