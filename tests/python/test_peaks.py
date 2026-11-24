"""全峰概览与选区导出的回归测试。

用 ``_fixtures.make_mzml`` 真写小 mzML（含逐谱 centroid/profile 声明），
再走 ``MsService.peaks`` 的完整路径：级数选择、质心判定、流式遍历、
CSV/`.partial`、sidecar、gzip 与分卷。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
from _fixtures import make_mzml

from ms_reader.errors import MsError
from ms_reader.service import MsService

#: 三张 MS1 谱：100.0 在三张里都在，用来验背景「只报告、不扣除」。
SPECTRA = [
    {"rt": 0.1, "centroid": True, "peaks": [(100.0, 1000.0), (200.0, 500.0)]},
    {"rt": 1.2, "centroid": True, "peaks": [(100.0, 2000.0), (150.0, 300.0)]},
    {"rt": 2.3, "centroid": True, "peaks": [(100.0, 4000.0), (300.0, 700.0)]},
]


class PeaksTests(unittest.TestCase):
    """一个 base class 管临时目录与服务生命周期。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.out = self.root / "out"
        self.service = MsService()

    def tearDown(self) -> None:
        self.service.close()
        self._tmp.cleanup()

    def write(self, spectra=SPECTRA, name: str = "sample.mzML", **kwargs) -> Path:
        return make_mzml(self.root / name, spectra=spectra, **kwargs)

    # -- overview ---------------------------------------------------------

    def test_overview_summarizes_slices_and_background(self) -> None:
        path = self.write()
        result = self.service.peaks(
            path, mode="overview", output_dir=self.out, slice_min=1.0
        )

        self.assertEqual(result["scanCount"], 3)
        self.assertEqual(result["readMsLevel"], 1)
        self.assertEqual(result["scanLevelSource"], "auto")
        self.assertEqual(result["centroid"]["state"], "centroid")
        self.assertEqual(result["sliceCount"], 3)
        self.assertEqual([item["rtMin"] for item in result["slices"]], [[0.1, 1.0], [1.0, 2.0], [2.0, 2.3]])
        self.assertEqual(result["slices"][0]["scans"], 1)
        self.assertEqual(result["slices"][0]["peaks"], 2)
        self.assertEqual(result["slices"][0]["top"][0]["mz"], 100.0)
        # 100.0 出现在 3/3 张谱里：只报告，不扣除，也不阻拦它出现在切片 top 里。
        self.assertEqual(result["background"]["top"][0]["mz"], 100.0)
        self.assertEqual(result["background"]["top"][0]["scansPresent"], 3)
        self.assertEqual(result["peaks"]["total"], 6)
        # 3 张 × 2 峰的小数据不能被误判成「采集端顶格」。
        self.assertFalse(result["peaks"]["capSuspected"])
        self.assertTrue(Path(str(result["overviewPath"])).is_file())

    def test_overview_omits_slices_when_levels_are_ambiguous(self) -> None:
        path = self.write(
            [
                {"rt": 0.1, "peaks": [(100.0, 1000.0)]},
                {
                    "rt": 1.2,
                    "ms_level": 2,
                    "precursor": {"mz": 100.0},
                    "peaks": [(50.0, 10.0)],
                },
            ]
        )
        result = self.service.peaks(path, mode="overview", output_dir=self.out)

        self.assertIsNone(result["readMsLevel"])
        self.assertEqual(result["scanLevelSource"], "ambiguous")
        self.assertIsNone(result["slices"])
        self.assertEqual(result["slicesOmitted"], "MULTIPLE_MS_LEVELS")
        self.assertEqual([item["level"] for item in result["levels"]], [1, 2])
        with self.assertRaises(MsError) as caught:
            self.service.peaks(path, mode="export", output_dir=self.out)
        self.assertEqual(caught.exception.code, "MSLEVEL_AMBIGUOUS")

    def test_overview_refuses_profile_unless_allowed(self) -> None:
        path = self.write(
            [
                {"rt": 0.1, "centroid": False, "peaks": [(100.0, 1000.0)]},
                {"rt": 1.2, "centroid": False, "peaks": [(100.0, 2000.0)]},
            ],
            name="profile.mzML",
        )
        with self.assertRaises(MsError) as caught:
            self.service.peaks(path, mode="overview", output_dir=self.out)
        self.assertEqual(caught.exception.code, "PROFILE_INPUT")

        allowed = self.service.peaks(
            path, mode="overview", output_dir=self.out, allow_profile=True
        )
        self.assertEqual(allowed["centroid"]["state"], "profile")
        self.assertTrue(allowed["rowsAreProfilePoints"])
        self.assertTrue(
            any("采样点" in warning for warning in allowed["warnings"]),
            allowed["warnings"],
        )

    def test_overview_unknown_centroid_is_accepted_with_a_warning(self) -> None:
        # 不写 centroid/profile 的谱（很多厂商 mzML 就是这样）不能被当成 profile 拒掉。
        path = self.write(
            [
                {"rt": 0.1, "peaks": [(100.0, 1000.0)]},
                {"rt": 1.2, "peaks": [(100.0, 2000.0)]},
            ],
            name="unknown.mzML",
        )
        result = self.service.peaks(path, mode="overview", output_dir=self.out)
        self.assertEqual(result["centroid"]["state"], "unknown")
        self.assertTrue(
            any("无法确认" in warning for warning in result["warnings"]),
            result["warnings"],
        )

    def test_overview_refuses_a_slice_budget_that_does_not_fit(self) -> None:
        path = self.write()
        with self.assertRaises(MsError) as caught:
            self.service.peaks(
                path, mode="overview", output_dir=self.out, slice_min=0.1, max_slices=2
            )
        self.assertEqual(caught.exception.code, "SLICE_BUDGET_EXCEEDED")

    # -- export -----------------------------------------------------------

    def test_export_writes_five_columns_in_scan_order(self) -> None:
        path = self.write()
        result = self.service.peaks(path, mode="export", output_dir=self.out)

        self.assertEqual(result["rowCount"], 6)
        self.assertEqual(result["coverage"]["peaksTotal"], 6)
        csv_path = Path(str(result["csvPath"]))
        lines = csv_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            lines[0], "scanIndex,retentionTimeMin,msLevel,mz,intensity"
        )
        self.assertEqual(len(lines), 7)
        self.assertTrue(lines[1].startswith("0,0.100000,1,100.00000,1000"))
        self.assertTrue(lines[-1].startswith("2,2.300000,1,300.00000,700"))
        # 每行 5 列、m/z 固定 5 位小数。
        self.assertEqual(len(lines[1].split(",")), 5)
        self.assertRegex(lines[1].split(",")[3], r"^\d+\.\d{5}$")

        sidecar = Path(str(result["queryPath"]))
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(payload["columns"][0], "scanIndex")
        self.assertEqual(payload["partsTotal"], 1)
        self.assertEqual(payload["coverage"]["peaksWritten"], 6)

    def test_export_rt_window_reports_peaks_total_null(self) -> None:
        path = self.write()
        result = self.service.peaks(
            path, mode="export", output_dir=self.out, rt_min=0.5, rt_max=2.0
        )

        self.assertEqual(result["rowCount"], 2)
        self.assertIsNone(result["coverage"]["peaksTotal"])
        self.assertEqual(result["coverage"]["rtRangeWritten"], [1.2, 1.2])
        self.assertTrue(
            any("peaksTotal=null" in warning for warning in result["warnings"]),
            result["warnings"],
        )

    def test_export_relative_threshold_drops_weak_peaks(self) -> None:
        path = self.write()
        result = self.service.peaks(
            path, mode="export", output_dir=self.out, min_relative_percent=50
        )
        # 每张谱各自取 50% 基峰：scan0 的 500、scan1 的 300、scan2 的 700 都被切掉。
        self.assertEqual(result["rowCount"], 4)

    def test_export_targets_keep_only_the_requested_ion(self) -> None:
        path = self.write()
        result = self.service.peaks(
            path,
            mode="export",
            output_dir=self.out,
            targets_mz=[100.0],
            targets_ppm=10.0,
        )
        self.assertEqual(result["rowCount"], 3)
        self.assertTrue(Path(str(result["csvPath"])).is_file())

    def test_export_gzip_and_split(self) -> None:
        path = self.write()
        compressed = self.service.peaks(
            path, mode="export", output_dir=self.out, compress=True
        )
        self.assertTrue(str(compressed["csvPath"]).endswith(".csv.gz"))
        with gzip.open(str(compressed["csvPath"]), "rt", encoding="utf-8") as handle:
            self.assertEqual(len(handle.read().splitlines()), 7)

        split = self.service.peaks(
            path, mode="export", output_dir=self.out, max_rows_per_file=2
        )
        self.assertEqual(split["partCount"], 3)
        self.assertEqual([part["rows"] for part in split["parts"]], [2, 2, 2])
        for part in split["parts"]:
            payload = json.loads(Path(str(part["queryPath"])).read_text(encoding="utf-8"))
            self.assertEqual(payload["partsTotal"], 3)

    def test_export_empty_region_still_writes_the_header(self) -> None:
        path = self.write()
        result = self.service.peaks(
            path, mode="export", output_dir=self.out, mz_min=5000, mz_max=6000
        )
        self.assertEqual(result["rowCount"], 0)
        lines = Path(str(result["csvPath"])).read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["scanIndex,retentionTimeMin,msLevel,mz,intensity"])
        self.assertTrue(
            any("no_peaks_in_region" in warning for warning in result["warnings"]),
            result["warnings"],
        )

    def test_export_is_byte_identical_across_runs(self) -> None:
        path = self.write()
        first = self.service.peaks(path, mode="export", output_dir=self.out)
        first_hash = hashlib.sha256(
            Path(str(first["csvPath"])).read_bytes()
        ).hexdigest()
        second = self.service.peaks(path, mode="export", output_dir=self.out)
        second_hash = hashlib.sha256(
            Path(str(second["csvPath"])).read_bytes()
        ).hexdigest()

        self.assertEqual(first["csvPath"], second["csvPath"])
        self.assertEqual(first_hash, second_hash)

    def test_export_write_false_counts_without_a_file(self) -> None:
        path = self.write()
        result = self.service.peaks(
            path, mode="export", output_dir=self.out, write_csv=False
        )
        self.assertEqual(result["rowCount"], 6)
        self.assertEqual(result["peaksWritten"], 0)
        self.assertFalse(result["writeCsv"])
        self.assertNotIn("csvPath", result)

    def test_chromatogram_only_file_is_refused(self) -> None:
        path = make_mzml(
            self.root / "chrom.mzML",
            chromatograms=[
                {"id": "TIC", "time": [0.0, 1.0], "intensity": [10.0, 20.0]}
            ],
        )
        with self.assertRaises(MsError) as caught:
            self.service.peaks(path, mode="overview", output_dir=self.out)
        self.assertEqual(caught.exception.code, "NO_SPECTRA")

    def test_results_are_json_serializable(self) -> None:
        # worker 的响应是一行 JSON：任何 numpy 标量漏进返回值都会让整次调用失败。
        path = self.write()
        overview = self.service.peaks(path, mode="overview", output_dir=self.out)
        exported = self.service.peaks(path, mode="export", output_dir=self.out)
        json.dumps(overview)
        json.dumps(exported)

    def test_conversion_block_is_kept_for_vendor_input_and_dropped_for_mzml(self) -> None:
        self.assertIsNone(MsService._conversion_block({"status": "input-is-mzml"}))
        block = MsService._conversion_block(
            {
                "status": "converted",
                "mzmlPath": "x.mzML",
                "elapsedS": 1.2,
                "verification": {"matches": True, "actualScans": 56},
                "warnings": ["not in the tool block"],
            }
        )
        assert block is not None
        self.assertEqual(
            set(block), {"status", "mzmlPath", "elapsedS", "verification"}
        )

    def test_scan_ms_level_must_be_a_positive_integer(self) -> None:
        path = self.write()
        with self.assertRaises(MsError) as caught:
            self.service.peaks(
                path, mode="overview", output_dir=self.out, scan_ms_level=0
            )
        self.assertEqual(caught.exception.code, "BAD_MS_LEVEL")
        with self.assertRaises(MsError) as caught_bool:
            self.service.peaks(
                path, mode="overview", output_dir=self.out, scan_ms_level=True
            )
        self.assertEqual(caught_bool.exception.code, "BAD_MS_LEVEL")


if __name__ == "__main__":
    unittest.main()
