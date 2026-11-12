"""mzML 读取纯函数的回归测试（不打开真实文件）。"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import numpy as np

import _bootstrap  # noqa: F401

from ms_reader.errors import MsError
from ms_reader.mzml_reader import (
    MzmlHandle,
    _precursor_of,
    merge_spectra,
    nearest_index,
    prepare_spectrum,
    scan_overview,
    select_scan,
    spectrum_at,
    spectrum_summary,
    top_peaks,
    window_indices,
)


def make_handle(
    retention_times: tuple[float, ...] = (1.0, 2.0, 3.0),
    ms_levels: tuple[int, ...] | None = None,
) -> MzmlHandle:
    """构造一个不依赖 pymzML 的句柄。"""

    times = np.asarray(retention_times, dtype=float)
    levels = np.asarray(ms_levels or (1,) * times.size, dtype=int)
    return MzmlHandle(
        path=Path("fake.mzML"),
        reader=None,
        retention_times=times,
        spectrum_ids=np.arange(times.size, dtype=object),
        ms_levels=levels,
        source_mtime=0.0,
        source_size=0,
    )


class NearestIndexTests(unittest.TestCase):
    def test_picks_the_closest_scan(self) -> None:
        times = np.array([1.0, 3.0, 6.0])

        self.assertEqual(nearest_index(times, 4.4), 1)
        self.assertEqual(nearest_index(times, 4.6), 2)

    def test_clamps_at_both_edges(self) -> None:
        times = np.array([1.0, 3.0, 6.0])

        self.assertEqual(nearest_index(times, -5.0), 0)
        self.assertEqual(nearest_index(times, 99.0), 2)

    def test_tie_prefers_the_earlier_scan(self) -> None:
        self.assertEqual(nearest_index(np.array([1.0, 3.0]), 2.0), 0)

    def test_empty_index_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            nearest_index(np.asarray([], dtype=float), 1.0)


class WindowIndicesTests(unittest.TestCase):
    def test_returns_every_scan_inside_the_window(self) -> None:
        times = np.array([1.0, 1.05, 1.5, 2.0])

        self.assertEqual(window_indices(times, 1.04, 0.05).tolist(), [0, 1])

    def test_negative_window_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            window_indices(np.array([1.0]), 1.0, -0.1)


class MergeSpectraTests(unittest.TestCase):
    def test_sums_peaks_that_fall_within_tolerance(self) -> None:
        merged_mz, merged_intensity = merge_spectra(
            [np.array([100.0, 100.005, 200.0])],
            [np.array([10.0, 20.0, 5.0])],
            tolerance=0.01,
        )

        self.assertEqual(merged_intensity.size, 2)
        self.assertAlmostEqual(merged_intensity[0], 30.0)
        self.assertAlmostEqual(merged_mz[0], (100.0 * 10 + 100.005 * 20) / 30)
        self.assertAlmostEqual(merged_intensity[1], 5.0)

    def test_mean_mode_averages_instead_of_summing(self) -> None:
        merged_mz, merged_intensity = merge_spectra(
            [np.array([100.0, 100.005])],
            [np.array([10.0, 20.0])],
            tolerance=0.01,
            method="mean",
        )

        self.assertAlmostEqual(merged_intensity[0], 15.0)

    def test_peaks_farther_than_tolerance_stay_separate(self) -> None:
        merged_mz, _ = merge_spectra(
            [np.array([100.0, 100.02])],
            [np.array([10.0, 20.0])],
            tolerance=0.01,
        )

        self.assertEqual(merged_mz.size, 2)

    def test_empty_input_returns_empty_arrays(self) -> None:
        merged_mz, merged_intensity = merge_spectra(
            [np.asarray([])], [np.asarray([])], tolerance=0.01
        )

        self.assertEqual(merged_mz.size, 0)
        self.assertEqual(merged_intensity.size, 0)

    def test_unknown_method_and_bad_tolerance_are_rejected(self) -> None:
        with self.assertRaises(MsError):
            merge_spectra([np.array([1.0])], [np.array([1.0])], tolerance=0.01, method="max")
        with self.assertRaises(MsError):
            merge_spectra([np.array([1.0])], [np.array([1.0])], tolerance=0.0)


class PrepareSpectrumTests(unittest.TestCase):
    def test_filters_by_mz_range_and_normalizes_to_base_peak_100(self) -> None:
        mz = np.array([10.0, 50.0, 100.0, 200.0])
        intensity = np.array([1.0, 2.0, 4.0, 8.0])

        kept_mz, kept_intensity, normalized = prepare_spectrum(
            mz, intensity, mz_min=50.0, mz_max=100.0, normalize=True
        )

        self.assertEqual(kept_mz.tolist(), [50.0, 100.0])
        self.assertEqual(kept_intensity.tolist(), [50.0, 100.0])
        self.assertTrue(normalized)

    def test_min_intensity_drops_weak_peaks(self) -> None:
        kept_mz, kept_intensity, _ = prepare_spectrum(
            np.array([1.0, 2.0]), np.array([5.0, 50.0]), min_intensity=10.0
        )

        self.assertEqual(kept_mz.tolist(), [2.0])
        self.assertEqual(kept_intensity.tolist(), [50.0])

    def test_empty_input_returns_empty_without_raising(self) -> None:
        # 实测真实数据里确实存在 0 个峰的扫描点，所以这必须是「空结果」而非错误。
        kept_mz, kept_intensity, normalized = prepare_spectrum(
            np.asarray([]), np.asarray([]), mz_min=50.0, mz_max=250.0, normalize=True
        )

        self.assertEqual(kept_mz.size, 0)
        self.assertFalse(normalized)

    def test_inverted_range_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            prepare_spectrum(np.array([1.0]), np.array([1.0]), mz_min=10.0, mz_max=5.0)

    def test_non_finite_values_are_dropped(self) -> None:
        kept_mz, _, _ = prepare_spectrum(
            np.array([1.0, np.nan, 3.0]), np.array([1.0, 2.0, 3.0])
        )

        self.assertEqual(kept_mz.tolist(), [1.0, 3.0])


class TopPeaksTests(unittest.TestCase):
    def test_orders_by_intensity_then_mz(self) -> None:
        peaks = top_peaks(
            np.array([100.0, 90.0, 110.0]), np.array([5.0, 9.0, 9.0]), top_n=3
        )

        self.assertEqual([peak[0] for peak in peaks], [90.0, 110.0, 100.0])

    def test_returns_nothing_for_an_empty_spectrum(self) -> None:
        self.assertEqual(top_peaks(np.asarray([]), np.asarray([]), 5), [])

    def test_respects_top_n(self) -> None:
        peaks = top_peaks(np.array([1.0, 2.0, 3.0]), np.array([1.0, 2.0, 3.0]), top_n=2)

        self.assertEqual(len(peaks), 2)


class SelectScanTests(unittest.TestCase):
    def test_nearest_mode_returns_one_scan(self) -> None:
        handle = make_handle()

        indices, warnings = select_scan(handle, 2.1, mode="nearest")

        self.assertEqual(indices, [1])
        self.assertEqual(warnings, [])

    def test_out_of_range_target_warns_but_still_returns_the_edge(self) -> None:
        handle = make_handle()

        indices, warnings = select_scan(handle, 99.0, mode="nearest")

        self.assertEqual(indices, [2])
        self.assertTrue(any("超出数据范围" in item for item in warnings))

    def test_apex_mode_picks_the_most_intense_scan_in_the_window(self) -> None:
        handle = make_handle((1.0, 1.01, 1.02, 1.5))
        totals = {0: 10.0, 1: 99.0, 2: 50.0, 3: 5.0}

        def fake_read(_handle, index):
            return np.array([100.0]), np.array([totals[index]]), 1, None, None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            indices, _ = select_scan(handle, 1.005, mode="apex", window_min=0.05)

        self.assertEqual(indices, [1])

    def test_window_mode_returns_every_scan_in_the_window(self) -> None:
        handle = make_handle((1.0, 1.01, 1.02, 1.5))

        indices, _ = select_scan(handle, 1.01, mode="window", window_min=0.02)

        self.assertEqual(indices, [0, 1, 2])

    def test_empty_window_falls_back_to_nearest_with_a_warning(self) -> None:
        handle = make_handle((1.0, 5.0))

        indices, warnings = select_scan(handle, 3.0, mode="apex", window_min=0.01)

        self.assertEqual(len(indices), 1)
        self.assertTrue(any("退化" in item for item in warnings))

    def test_unknown_mode_is_rejected(self) -> None:
        with self.assertRaises(MsError) as caught:
            select_scan(make_handle(), 1.0, mode="closest")

        self.assertEqual(caught.exception.code, "BAD_SCAN_MODE")


class SpectrumAtTests(unittest.TestCase):
    def _spectrum(
        self, _handle: MzmlHandle, index: int
    ) -> tuple[np.ndarray, np.ndarray, int, None, None]:
        if index == 0:
            return np.asarray([]), np.asarray([]), 1, None, None
        return (
            np.array([120.0, 150.0, 200.0, 480.0]),
            np.array([10.0, 40.0, 5.0, 1.0]),
            1,
            None,
            None,
        )

    def test_summary_reports_base_peak_and_top_peaks(self) -> None:
        handle = make_handle((1.0, 2.0))
        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=self._spectrum):
            raw = spectrum_at(handle, 2.0, mode="nearest")
        summary = spectrum_summary(raw, top_n=2)

        self.assertEqual(summary["peakCount"], 4)
        self.assertAlmostEqual(summary["basePeakMz"], 150.0)
        self.assertAlmostEqual(summary["basePeakIntensity"], 40.0)
        self.assertEqual([peak[0] for peak in summary["topPeaks"]], [150.0, 120.0])
        self.assertAlmostEqual(summary["deltaRetentionTimeMin"], 0.0)
        self.assertEqual(summary["warnings"], [])

    def test_empty_scan_is_reported_as_empty_not_as_a_filter_problem(self) -> None:
        handle = make_handle((1.0, 2.0))
        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=self._spectrum):
            raw = spectrum_at(handle, 1.0, mode="nearest")
        summary = spectrum_summary(raw)

        self.assertEqual(summary["peakCount"], 0)
        self.assertTrue(any("空谱" in item for item in summary["warnings"]))

    def test_filtered_to_nothing_reports_the_real_mz_range(self) -> None:
        handle = make_handle((1.0, 2.0))
        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=self._spectrum):
            raw = spectrum_at(handle, 2.0, mode="nearest", mz_min=50.0, mz_max=250.0)
        summary = spectrum_summary(raw)

        self.assertEqual(summary["peakCount"], 3)
        self.assertAlmostEqual(summary["rawMzMax"], 480.0)

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=self._spectrum):
            filtered_out = spectrum_at(handle, 2.0, mode="nearest", mz_min=5000.0)
        filtered_summary = spectrum_summary(filtered_out)

        self.assertEqual(filtered_summary["peakCount"], 0)
        self.assertAlmostEqual(filtered_summary["rawMzMin"], 120.0)
        # 警告必须报出**未经过滤**的真实范围，调用方才能据此改窗口；这里断言两个端点，
        # 而不是像过去那样只接受任意一个数字。
        self.assertTrue(
            any("120.0000~480.0000" in item for item in filtered_summary["warnings"]),
            filtered_summary["warnings"],
        )

    def test_window_mode_merges_neighbouring_scans(self) -> None:
        handle = make_handle((1.0, 1.01, 1.02))

        def fake_read(_handle, index):
            return np.array([100.0]), np.array([float(index + 1)]), 1, None, None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            raw = spectrum_at(handle, 1.01, mode="window", window_min=0.02)
        summary = spectrum_summary(raw)

        self.assertEqual(summary["scansUsed"], 3)
        self.assertEqual(summary["peakCount"], 1)
        self.assertAlmostEqual(summary["totalIntensity"], 6.0)

    def test_normalization_scales_the_base_peak_to_100(self) -> None:
        handle = make_handle((1.0, 2.0))
        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=self._spectrum):
            raw = spectrum_at(handle, 2.0, mode="nearest", normalize=True)
        summary = spectrum_summary(raw)

        self.assertTrue(summary["normalized"])
        self.assertAlmostEqual(summary["basePeakIntensity"], 100.0)

    def test_bad_top_n_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            spectrum_at(make_handle(), 1.0, top_n=0)


class ScanOverviewTests(unittest.TestCase):
    def test_reports_peak_counts_and_apex(self) -> None:
        handle = make_handle((1.0, 2.0, 3.0), ms_levels=(1, 1, 1))

        def fake_read(_handle, index):
            sizes = [0, 2, 5]
            return np.arange(sizes[index], dtype=float), np.ones(sizes[index]), 1, None, None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            overview = scan_overview(handle)

        self.assertEqual(overview["sampledScans"], 3)
        self.assertEqual(overview["peakCountMax"], 5)
        self.assertAlmostEqual(overview["apexRetentionTimeMin"], 3.0)
        self.assertTrue(any("空谱" in item for item in overview["warnings"]))

    def test_stride_subsamples_the_scans(self) -> None:
        handle = make_handle(tuple(float(i) for i in range(10)))

        def fake_read(_handle, index):
            return np.array([100.0]), np.array([1.0]), 1, None, None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            overview = scan_overview(handle, stride=5)

        self.assertEqual(overview["sampledScans"], 2)
        self.assertEqual(
            [record["retentionTimeMin"] for record in overview["records"]], [0.0, 5.0]
        )

    def test_bad_stride_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            scan_overview(make_handle(), stride=0)


class PrecursorTests(unittest.TestCase):
    """逐谱元数据的抽取规则（不打开真实文件）。

    XML 取自本机一份真实 DDA mzML 的 MS2 precursor 元素（值原样保留），
    所以形状不是编出来的：isolationWindow 只有 target、没有上下偏移，
    activation 里有一个 ``value=""`` 的 beam-type CID，然后是 collision energy。
    """

    #: 真实形状：target = selectedIon = 144.982498168945，charge 1，强度 1.0257944e7，CE 0.0。
    DDA_PRECURSOR = (
        "<precursor>"
        '<isolationWindow><cvParam accession="MS:1000827" name="isolation window target m/z" '
        'value="144.982498168945"/></isolationWindow>'
        '<selectedIonList count="1"><selectedIon>'
        '<cvParam accession="MS:1000744" name="selected ion m/z" value="144.982498168945"/>'
        '<cvParam accession="MS:1000041" name="charge state" value="1"/>'
        '<cvParam accession="MS:1000042" name="peak intensity" value="1.0257944e07"/>'
        "</selectedIon></selectedIonList>"
        "<activation>"
        '<cvParam accession="MS:1000422" name="beam-type collision-induced dissociation" value=""/>'
        '<cvParam accession="MS:1000045" name="collision energy" value="0.0"/>'
        "</activation>"
        "</precursor>"
    )

    def _spectrum(self, selected, spectrum_xml: str = "<spectrum/>"):
        """按 pymzML 的形状造一张假谱：``selected_precursors`` 是 list[dict]。"""

        class Fake:
            def __init__(self) -> None:
                self.element = ET.fromstring(spectrum_xml)
                self._selected = [
                    {"mz": mz, "element": ET.fromstring(xml)} for mz, xml in selected
                ]

            @property
            def selected_precursors(self):
                return self._selected

        return Fake()

    def test_reads_the_precursor_of_a_real_dda_spectrum(self) -> None:
        precursor = _precursor_of(self._spectrum([(144.982498168945, self.DDA_PRECURSOR)]))

        assert precursor is not None
        self.assertAlmostEqual(precursor["mz"], 144.982498168945)
        self.assertAlmostEqual(precursor["intensity"], 1.0257944e07)
        self.assertEqual(precursor["charge"], 1)
        self.assertEqual(precursor["collisionEnergy"], 0.0)
        # 本文件没有上下偏移，所以只出现 target —— 缺的键不该被补成 0。
        self.assertEqual(precursor["isolationWindow"], {"targetMz": 144.982498168945})
        self.assertNotIn("selectedIonCount", precursor)

    def test_polarity_is_read_from_the_spectrum_element_by_presence(self) -> None:
        # 真文件里 "positive scan" 的 value 就是空串：它的**存在**才是断言，
        # 所以极性按 accession 是否出现判断，不套"空值即缺失"那条规则。
        spectrum_xml = (
            "<spectrum>"
            '<cvParam accession="MS:1000130" name="positive scan" value=""/>'
            "</spectrum>"
        )
        precursor = _precursor_of(
            self._spectrum([(144.98, self.DDA_PRECURSOR)], spectrum_xml=spectrum_xml)
        )

        assert precursor is not None
        self.assertEqual(precursor["polarity"], "positive")

    def test_an_ms1_spectrum_has_no_precursor_at_all(self) -> None:
        self.assertIsNone(_precursor_of(self._spectrum([])))

    def test_an_empty_cv_value_is_absent_not_true_and_not_zero(self) -> None:
        xml = (
            "<precursor>"
            '<selectedIonList count="1"><selectedIon>'
            '<cvParam accession="MS:1000744" value="500.0"/>'
            '<cvParam accession="MS:1000041" value=""/>'
            "</selectedIon></selectedIonList>"
            '<activation><cvParam accession="MS:1000045" value=""/></activation>'
            "</precursor>"
        )
        precursor = _precursor_of(self._spectrum([(500.0, xml)]))

        assert precursor is not None
        self.assertAlmostEqual(precursor["mz"], 500.0)
        # `value=""` 是"没给值"。pymzML 的 spectrum[...] 会把它读成 True，
        # 于是"没记录电荷"变成"电荷是 1" —— 这里必须是个不出现的键。
        self.assertNotIn("charge", precursor)
        self.assertNotIn("collisionEnergy", precursor)

    def test_multiple_selected_ions_take_the_first_and_report_the_count(self) -> None:
        second = self.DDA_PRECURSOR.replace("144.982498168945", "288.0")
        precursor = _precursor_of(
            self._spectrum([(144.982498168945, self.DDA_PRECURSOR), (288.0, second)])
        )

        assert precursor is not None
        self.assertAlmostEqual(precursor["mz"], 144.982498168945)
        self.assertEqual(precursor["selectedIonCount"], 2)

    def test_the_product_isolation_window_of_an_srm_scan_is_never_used(self) -> None:
        # SRM/PRM 的 product 用**同一批 accession**（MS:1000827）。若改成整谱检索，
        # 这里会取到 200.0 —— 产物离子的窗口，而不是母离子。
        precursor_xml = (
            "<precursor>"
            '<isolationWindow><cvParam accession="MS:1000827" value="500.0"/></isolationWindow>'
            "</precursor>"
        )
        spectrum_xml = (
            "<spectrum><productList><product>"
            '<isolationWindow><cvParam accession="MS:1000827" value="200.0"/></isolationWindow>'
            "</product></productList></spectrum>"
        )
        precursor = _precursor_of(
            self._spectrum([(500.0, precursor_xml)], spectrum_xml=spectrum_xml)
        )

        assert precursor is not None
        self.assertAlmostEqual(precursor["mz"], 500.0)
        self.assertEqual(precursor["isolationWindow"], {"targetMz": 500.0})

    def test_a_merged_window_with_differing_precursors_reports_none_with_a_warning(self) -> None:
        handle = make_handle((1.0, 1.01, 1.02))
        precursors = [
            {"mz": 100.0},
            {"mz": 200.0},
            {"mz": 100.0},
        ]

        def fake_read(_handle, index):
            return np.array([100.0]), np.array([1.0]), 1, precursors[index], None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            raw = spectrum_at(handle, 1.01, mode="window", window_min=0.02)

        self.assertNotIn("precursor", raw)
        self.assertTrue(any("母离子信息不一致" in item for item in raw["warnings"]))

    def test_a_merged_window_with_agreeing_precursors_reports_it(self) -> None:
        handle = make_handle((1.0, 1.01, 1.02))
        same = {"mz": 144.982498168945, "charge": 1}

        def fake_read(_handle, index):
            return np.array([100.0]), np.array([1.0]), 1, dict(same), None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            raw = spectrum_at(handle, 1.01, mode="window", window_min=0.02)

        self.assertEqual(raw["precursor"], same)

    def test_single_scan_keeps_its_precursor(self) -> None:
        handle = make_handle((1.0, 2.0))
        precursor = {"mz": 144.982498168945, "charge": 1, "polarity": "positive"}

        with patch(
            "ms_reader.mzml_reader.read_spectrum_by_index",
            return_value=(np.array([120.0]), np.array([10.0]), 2, precursor, None),
        ):
            raw = spectrum_at(handle, 2.0, mode="nearest")

        self.assertEqual(spectrum_summary(raw)["precursor"], precursor)

    def test_scan_overview_carries_the_precursor_only_where_there_is_one(self) -> None:
        handle = make_handle((1.0, 2.0))
        precursor = {"mz": 144.982498168945, "charge": 1}

        def fake_read(_handle, index):
            return np.array([100.0]), np.array([1.0]), 2, (precursor if index == 0 else None), None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            overview = scan_overview(handle)

        records = overview["records"]
        self.assertEqual(records[0]["precursor"], precursor)
        self.assertNotIn("precursor", records[1])


if __name__ == "__main__":
    unittest.main()
