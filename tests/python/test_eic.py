"""EIC（提取离子色谱）的回归测试：纯函数，不打开真实文件。

读谱用 ``patch("ms_reader.mzml_reader.read_spectrum_by_index")`` 挡住——``eic`` 走的是模块属性，
所以这**一个**补丁点能覆盖全部读谱调用（与既有测试同一做法）。
"""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import _bootstrap  # noqa: F401

from ms_reader.eic import (
    DEFAULT_PPM,
    MIN_POINTS,
    NARROW_WINDOW_FACTOR,
    UNIT_RESOLUTION_TOL_DA,
    default_label,
    extract_eic,
    resolve_window,
    rt_axis_digest,
    rt_axis_digest_recipe,
)
from ms_reader.errors import MsError
from ms_reader.mzml_reader import (
    MzmlHandle,
    describe_scan_levels,
    present_scan_levels,
    select_scan_level,
)


def make_handle(
    spectra: list[list[tuple[float, float]]],
    retention_times: tuple[float, ...] | None = None,
    ms_levels: tuple[int, ...] | None = None,
    *,
    unreadable: int = 0,
) -> MzmlHandle:
    """构造一个不依赖 pymzML 的句柄；每张谱给一组 ``(m/z, 强度)``。"""

    times = np.asarray(
        retention_times if retention_times is not None else tuple(range(len(spectra))),
        dtype=float,
    )
    levels = np.asarray(ms_levels or (1,) * times.size, dtype=int)
    return MzmlHandle(
        path=Path("fake.mzML"),
        reader=None,
        retention_times=times,
        spectrum_ids=np.arange(times.size, dtype=object),
        ms_levels=levels,
        source_mtime=0.0,
        source_size=0,
        unreadable_level_scans=unreadable,
    )


def patch_spectra(spectra: list[list[tuple[float, float]]]):
    """让 ``read_spectrum_by_index`` 按索引返回给定的峰表。"""

    def fake_read(_handle: MzmlHandle, index: int):
        peaks = spectra[int(index)]
        if not peaks:
            empty = np.asarray([], dtype=float)
            return empty, empty, 1, None, None
        mz = np.asarray([peak[0] for peak in peaks], dtype=float)
        intensity = np.asarray([peak[1] for peak in peaks], dtype=float)
        return mz, intensity, 1, None, None

    return patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read)


#: 四张 MS1 谱：窗口内 1 个峰 / 2 个峰 / 有峰但不在窗口内 / 空谱（未测）。
SPECTRA = [
    [(100.0, 10.0)],
    [(100.0, 20.0), (100.005, 5.0)],
    [(101.0, 7.0)],
    [],
]
TIMES = (0.0, 0.1, 0.2, 0.3)


class ResolveWindowTests(unittest.TestCase):
    def test_default_is_ten_ppm_from_the_center(self) -> None:
        window = resolve_window(100.0)

        self.assertEqual(DEFAULT_PPM, 10.0)
        self.assertEqual(window["toleranceSource"], "default-ppm")
        self.assertAlmostEqual(window["halfWidth"], 100.0 * DEFAULT_PPM * 1e-6)
        self.assertAlmostEqual(window["windowLow"], 100.0 - 0.001)
        self.assertAlmostEqual(window["windowHigh"], 100.0 + 0.001)
        self.assertIsNone(window["tolDa"])

    def test_explicit_ppm_is_echoed_as_explicit(self) -> None:
        window = resolve_window(200.0, ppm=5.0)

        self.assertEqual(window["toleranceSource"], "explicit-ppm")
        self.assertAlmostEqual(window["halfWidth"], 200.0 * 5.0 * 1e-6)

    def test_tol_da_overrides_the_default_ppm(self) -> None:
        window = resolve_window(100.0, tol_da=0.5)

        self.assertEqual(window["toleranceSource"], "explicit-tolDa")
        self.assertIsNone(window["ppm"])
        self.assertAlmostEqual(window["halfWidth"], 0.5)

    def test_both_tolerances_are_refused_rather_than_guessed(self) -> None:
        with self.assertRaises(MsError) as caught:
            resolve_window(100.0, ppm=10.0, tol_da=0.01)

        self.assertEqual(caught.exception.code, "TOLERANCE_CONFLICT")

    def test_non_positive_tolerances_are_refused(self) -> None:
        for kwargs in ({"ppm": 0.0}, {"ppm": -1.0}, {"tol_da": 0.0}, {"tol_da": -0.5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(MsError) as caught:
                resolve_window(100.0, **kwargs)
            self.assertEqual(caught.exception.code, "BAD_TOLERANCE")

    def test_non_positive_or_non_finite_centers_are_refused(self) -> None:
        for mz in (0.0, -100.0, float("nan"), float("inf")):
            with self.subTest(mz=mz), self.assertRaises(MsError) as caught:
                resolve_window(mz)
            self.assertEqual(caught.exception.code, "BAD_MZ")


class ScanLevelTests(unittest.TestCase):
    def test_single_level_is_used_automatically(self) -> None:
        handle = make_handle(SPECTRA, TIMES)

        self.assertEqual(present_scan_levels(handle), [1])
        self.assertEqual(select_scan_level(handle, None), (1, "auto"))

    def test_multiple_levels_are_refused_with_the_per_level_census(self) -> None:
        handle = make_handle(SPECTRA, TIMES, (1, 2, 2, 2))

        self.assertEqual(present_scan_levels(handle), [1, 2])
        with self.assertRaises(MsError) as caught:
            select_scan_level(handle, None)

        self.assertEqual(caught.exception.code, "MSLEVEL_AMBIGUOUS")
        message = caught.exception.message
        self.assertIn("MS1: 1 张", message)
        self.assertIn("MS2: 3 张", message)
        self.assertIn("没有物理含义", message)

    def test_an_explicit_level_is_echoed_as_explicit(self) -> None:
        handle = make_handle(SPECTRA, TIMES, (1, 2, 2, 2))

        self.assertEqual(select_scan_level(handle, 2), (2, "explicit"))

    def test_zero_and_negatives_have_no_all_levels_meaning(self) -> None:
        handle = make_handle(SPECTRA, TIMES, (1, 2, 2, 2))

        for requested in (0, -1):
            with self.subTest(requested=requested), self.assertRaises(MsError) as caught:
                select_scan_level(handle, requested)
            self.assertEqual(caught.exception.code, "BAD_MS_LEVEL")

    def test_a_level_absent_from_the_file_is_refused(self) -> None:
        handle = make_handle(SPECTRA, TIMES)

        with self.assertRaises(MsError) as caught:
            select_scan_level(handle, 2)

        self.assertEqual(caught.exception.code, "MS_LEVEL_NOT_PRESENT")

    def test_describe_lists_count_and_rt_range_per_level(self) -> None:
        handle = make_handle(SPECTRA, TIMES, (1, 2, 2, 2))

        text = describe_scan_levels(handle)

        self.assertIn("MS1: 1 张 (RT 0.0000–0.0000 min)", text)
        self.assertIn("MS2: 3 张 (RT 0.1000–0.3000 min)", text)


class RtAxisDigestTests(unittest.TestCase):
    def test_matches_the_documented_recipe(self) -> None:
        times = [0.1, 0.2, 0.3000004]
        expected = hashlib.sha1(
            ("1|1|" + ";".join(f"{rt:.6f}" for rt in times)).encode("utf-8")
        ).hexdigest()[:8]

        self.assertEqual(rt_axis_digest(1, 1, times), expected)
        self.assertEqual(rt_axis_digest(1, 1, times), rt_axis_digest(1, 1, list(times)))

    def test_level_and_stride_change_the_digest(self) -> None:
        times = [0.1, 0.2]

        self.assertNotEqual(rt_axis_digest(1, 1, times), rt_axis_digest(2, 1, times))
        self.assertNotEqual(rt_axis_digest(1, 1, times), rt_axis_digest(1, 2, times))

    def test_recipe_is_emitted_for_the_sidecar(self) -> None:
        self.assertIn("retentionTimeMin", rt_axis_digest_recipe())


class DefaultLabelTests(unittest.TestCase):
    def test_trims_trailing_zeros(self) -> None:
        self.assertEqual(default_label(100.05), "mz100.05")
        self.assertEqual(default_label(40.0), "mz40")
        self.assertEqual(default_label(144.9825), "mz144.9825")


class ExtractEicTests(unittest.TestCase):
    def test_sum_adds_every_peak_inside_the_window(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=0.01, combine="sum")

        self.assertEqual(result["pointCount"], 4)
        self.assertEqual(result["intensity"].tolist(), [10.0, 25.0, 0.0, 0.0])
        self.assertEqual(result["windowPeakCount"].tolist(), [1, 2, 0, 0])
        self.assertEqual(result["scanPeakCount"].tolist(), [1, 2, 1, 0])

    def test_max_takes_the_tallest_peak_in_the_window(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=0.01, combine="max")

        self.assertEqual(result["intensity"].tolist(), [10.0, 20.0, 0.0, 0.0])

    def test_the_two_kinds_of_zero_stay_apart(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=0.01)

        self.assertEqual(result["pointsWithPeak"], 2)
        self.assertEqual(result["pointsWithoutPeak"], 1)  # 测了，但窗口内没有峰
        self.assertEqual(result["pointsEmptyScan"], 1)  # 这张谱根本没有数据点
        self.assertEqual(result["warnings"], ["有 1 张谱图没有数据点，其强度记为 0。"])

    def test_apex_is_absent_when_no_point_is_above_zero(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=500.0, tol_da=0.01)

        self.assertIsNone(result["apexRetentionTimeMin"])
        self.assertEqual(result["maxIntensity"], 0.0)
        self.assertEqual(result["totalIntensity"], 0.0)

    def test_an_empty_curve_says_how_far_the_nearest_peak_is(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=500.0, ppm=10.0)

        codes = [finding["code"] for finding in result["findings"]]
        self.assertIn("no_peaks_in_window", codes)
        self.assertIn("window_much_narrower_than_peak_spacing", codes)
        # 500 与最近峰 100 的距离折合 800000 ppm，远大于 10 ppm 的 2 倍。
        self.assertGreater(result["nearestPeakPpmMedian"], 10.0 * NARROW_WINDOW_FACTOR)
        detail = next(
            finding["detail"]
            for finding in result["findings"]
            if finding["code"] == "window_much_narrower_than_peak_spacing"
        )
        self.assertIn("tolDa", detail)

    def test_the_narrow_window_finding_waits_until_the_factor_is_met(self) -> None:
        # 峰在 100.02、中心 100.0：窗口要够宽（ppm ≥ 210 ⇒ 半宽 ≥ 0.021）才框得住；
        # 窄到 1 ppm（半宽 0.0001）时，最近的峰在 200 ppm 之外，超过 2 倍阈值才报。
        spectra = [[(100.02, 5.0)]]
        handle = make_handle(spectra, (0.0,))
        with patch_spectra(spectra):
            lenient = extract_eic(handle, mz=100.0, ppm=300.0)  # 窗口 ±0.03：框住了
            strict = extract_eic(handle, mz=100.0, ppm=1.0)  # 窗口 ±0.0001：没框住

        self.assertEqual(lenient["pointsWithPeak"], 1)
        self.assertNotIn(
            "window_much_narrower_than_peak_spacing",
            [finding["code"] for finding in lenient["findings"]],
        )
        self.assertEqual(strict["pointsWithPeak"], 0)
        codes = [finding["code"] for finding in strict["findings"]]
        self.assertIn("window_much_narrower_than_peak_spacing", codes)

    def test_nearest_peak_is_reported_only_when_a_window_is_empty(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=0.01)

        # 第 3 张谱有峰但不在窗口内 → 仍是"空窗口"，所以这个数应该给出。
        self.assertIsNotNone(result["nearestPeakPpmMedian"])
        self.assertAlmostEqual(result["nearestPeakPpmMedian"], (1.0 / 100.0) * 1e6)

    def test_a_mostly_empty_curve_still_gets_the_容差_diagnostic(self) -> None:
        # 实测推翻了"只在全部为空时才报"的假设：默认 10 ppm 在一份单位分辨 GC-EI 数据上
        # 96.7% 的有数据谱窗口为空，但个别扫描点恰好命中，曲线因此不是全 0。
        # 只按"全部为空"触发，这条诊断就会在最需要它的时候沉默。
        spectra = [
            [(100.0, 10.0)],  # 恰好命中
            [(100.5, 5.0)],
            [(100.6, 5.0)],
            [(100.7, 5.0)],
        ]
        handle = make_handle(spectra, (0.0, 0.1, 0.2, 0.3))
        with patch_spectra(spectra):
            result = extract_eic(handle, mz=100.0, ppm=1.0)

        self.assertEqual(result["pointsWithPeak"], 1)
        codes = [finding["code"] for finding in result["findings"]]
        self.assertNotIn("no_peaks_in_window", codes)  # 不是全空
        self.assertIn("window_much_narrower_than_peak_spacing", codes)
        detail = next(
            finding["detail"]
            for finding in result["findings"]
            if finding["code"] == "window_much_narrower_than_peak_spacing"
        )
        self.assertIn("3/4", detail)

    def test_a_wide_window_under_sum_is_flagged(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            summed = extract_eic(handle, mz=100.0, tol_da=0.01, combine="sum")
            tallest = extract_eic(handle, mz=100.0, tol_da=0.01, combine="max")

        self.assertIn(
            "tolerance_covers_neighbour_peaks",
            [finding["code"] for finding in summed["findings"]],
        )
        self.assertNotIn(
            "tolerance_covers_neighbour_peaks",
            [finding["code"] for finding in tallest["findings"]],
        )

    def test_a_nominal_mass_window_is_flagged(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=UNIT_RESOLUTION_TOL_DA)

        self.assertIn(
            "unit_resolution_tolerance",
            [finding["code"] for finding in result["findings"]],
        )

    def test_too_few_points_and_decimation_are_flagged(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            narrow = extract_eic(handle, mz=100.0, tol_da=0.01, rt_min=0.15)
            decimated = extract_eic(handle, mz=100.0, tol_da=0.01, stride=2)

        self.assertLess(narrow["pointCount"], MIN_POINTS)
        self.assertIn("few_points", [finding["code"] for finding in narrow["findings"]])
        self.assertEqual(decimated["pointCount"], 2)
        self.assertIn("stride_used", [finding["code"] for finding in decimated["findings"]])

    def test_unreadable_levels_are_marked_not_hidden(self) -> None:
        handle = make_handle(SPECTRA, TIMES, unreadable=3)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=0.01)

        self.assertFalse(result["scanLevelVerified"])
        self.assertEqual(result["scanLevelUnreadableScans"], 3)
        finding = next(
            finding
            for finding in result["findings"]
            if finding["code"] == "scan_level_unverified"
        )
        self.assertIn("3 张谱没有可用的 ms level 标注", finding["detail"])
        # 不拒答：曲线照样产出。
        self.assertEqual(result["pointCount"], 4)

    def test_explicit_level_keeps_only_that_level(self) -> None:
        spectra = [[(100.0, 10.0)], [(100.0, 20.0)]]
        handle = make_handle(spectra, (0.0, 1.0), (1, 2))
        with patch_spectra(spectra):
            result = extract_eic(handle, mz=100.0, tol_da=0.01, scan_ms_level=2)

        self.assertEqual(result["pointCount"], 1)
        self.assertEqual(result["intensity"].tolist(), [20.0])
        self.assertEqual(result["scansSkippedOtherLevels"], 1)
        self.assertEqual(result["query"]["scanLevelSource"], "explicit")

    def test_query_echoes_the_resolved_tolerance_and_rounded_window(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=144.9825, tol_da=0.01)

        query = result["query"]
        self.assertEqual(query["toleranceSource"], "explicit-tolDa")
        self.assertEqual(query["scanLevelSource"], "auto")
        self.assertEqual(query["windowLow"], 144.9725)
        self.assertEqual(query["windowHigh"], 144.9925)  # 不是 144.99249999999998
        self.assertEqual(query["label"], "mz144.9825")

    def test_top_points_are_bounded_and_time_sorted(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=0.01, top_n=2)

        points = result["topPoints"]
        self.assertEqual(len(points), 2)
        self.assertEqual([point[1] for point in points], sorted(point[1] for point in points))
        self.assertEqual(points[-1][1], 25.0)

    def test_the_digest_can_be_recomputed_from_the_six_decimal_rt_column(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            result = extract_eic(handle, mz=100.0, tol_da=0.01)

        # 脚本手里的只有 CSV：6 位小数的 RT 列 + sidecar 里的 scanMsLevel/stride。
        recomputed = rt_axis_digest(
            result["query"]["scanMsLevel"],
            result["query"]["stride"],
            [f"{float(rt):.6f}" for rt in result["retentionTimes"].tolist()],
        )
        self.assertEqual(recomputed, result["rtAxisDigest"])

    def test_arguments_that_cannot_produce_a_curve_are_refused(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        cases = [
            ({"stride": 0}, "BAD_STRIDE"),
            ({"combine": "mean"}, "BAD_COMBINE"),
            ({"rt_min": 0.2, "rt_max": 0.1}, "BAD_RT_RANGE"),
        ]
        for kwargs, code in cases:
            with self.subTest(kwargs=kwargs):
                with patch_spectra(SPECTRA), self.assertRaises(MsError) as caught:
                    extract_eic(handle, mz=100.0, tol_da=0.01, **kwargs)
                self.assertEqual(caught.exception.code, code)

    def test_an_rt_range_that_keeps_nothing_is_refused(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA), self.assertRaises(MsError) as caught:
            extract_eic(handle, mz=100.0, tol_da=0.01, rt_min=5.0)

        self.assertEqual(caught.exception.code, "RT_RANGE_EMPTY")

    def test_a_cached_curve_survives_the_caller_dropping_its_arrays(self) -> None:
        handle = make_handle(SPECTRA, TIMES)
        with patch_spectra(SPECTRA):
            first = extract_eic(handle, mz=100.0, tol_da=0.01)
            for key in ("retentionTimes", "intensity", "windowPeakCount", "scanPeakCount"):
                first.pop(key)
            second = extract_eic(handle, mz=100.0, tol_da=0.01)

        self.assertEqual(second["intensity"].tolist(), [10.0, 25.0, 0.0, 0.0])
        self.assertEqual(second["rtAxisDigest"], first["rtAxisDigest"])


if __name__ == "__main__":
    unittest.main()
