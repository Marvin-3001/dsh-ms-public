"""``ms_scans`` 的 transition 身份字段（``basePeakMz`` / ``transitionId``）回归测试。

MRM/SRM 的"一张谱"只有一个点，Q3 只在峰表里。这组测试钉住四件事：什么时候给
``transitionId``、什么时候**不给**、CSV 的 12 列长什么样、以及 ``transitionCount``
为什么在 ``stride > 1`` 时必须缺席。

全部用真实写出的小 mzML（``_fixtures.make_mzml`` 的字典形式），因为要验的是"文件里
有什么"——mock 读取层造不出母离子与多峰谱。
"""

from __future__ import annotations

import csv
import shutil
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import numpy as np

import _bootstrap  # noqa: F401
from _fixtures import make_mzml

from ms_reader.export import write_scans_csv
from ms_reader.mzml_reader import _scan_conditions_of, build_handle, scan_overview
from ms_reader.service import MsService

#: 真实 mzML 的 ``<scan>`` 形状（Thermo）：filter string、注入时间、分辨率、扫描窗口。
SCAN_XML = (
    '<scanList count="1"><scan>'
    '<cvParam accession="MS:1000016" name="scan start time" value="1.0"/>'
    '<cvParam accession="MS:1000512" name="filter string" value="FTMS + p ESI Full ms"/>'
    '<cvParam accession="MS:1000927" name="ion injection time" value="3.5"/>'
    '<cvParam accession="MS:1000800" name="mass resolving power" value="120000"/>'
    '<scanWindowList count="1"><scanWindow>'
    '<cvParam accession="MS:1000501" name="scan window lower limit" value="50"/>'
    '<cvParam accession="MS:1000500" name="scan window upper limit" value="600"/>'
    "</scanWindow></scanWindowList>"
    "</scan></scanList>"
)

#: 一张单点 MS2：Q1=136、Q3=94、CE=12 —— 这就是 MRM 的形状。
SINGLE_POINT_MS2 = {
    "rt": 1.0,
    "ms_level": 2,
    "peaks": [(94.0, 500.0)],
    "precursor": {"mz": 136.0, "ce": 12.0},
}

#: 同一 precursor，但谱里有两个碎片：基峰是 108，**不该**有 transitionId。
TWO_PEAK_MS2 = {
    "rt": 2.0,
    "ms_level": 2,
    "peaks": [(94.0, 10.0), (108.0, 90.0)],
    "precursor": {"mz": 136.0, "ce": 12.0},
}

#: 空谱：调度到了、但没有信号（实测真实数据里 14.8% 是这样）。
EMPTY_MS2 = {
    "rt": 3.0,
    "ms_level": 2,
    "peaks": [],
    "precursor": {"mz": 136.0, "ce": 12.0},
}

#: 单峰 MS1：没有 precursor，也不该有 transitionId（SIM/全扫描不是 transition）。
SINGLE_PEAK_MS1 = {"rt": 4.0, "ms_level": 1, "peaks": [(150.0, 1000.0)]}

#: 单点 MS2 但文件没记碰撞能量：缺 CE 时 `136>94` 会与别的能量撞名，所以不给。
SINGLE_POINT_NO_CE = {
    "rt": 5.0,
    "ms_level": 2,
    "peaks": [(94.0, 500.0)],
    "precursor": {"mz": 136.0},
}


class ScansTransitionFieldsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="ms-scans-")
        self.root = Path(self._tmp)
        self.path = make_mzml(
            self.root / "mixed.mzML",
            spectra=[
                SINGLE_POINT_MS2,
                TWO_PEAK_MS2,
                EMPTY_MS2,
                SINGLE_PEAK_MS1,
                SINGLE_POINT_NO_CE,
            ],
        )
        stat = self.path.stat()
        self.handle = build_handle(self.path, stat.st_mtime, stat.st_size)
        # pymzML 对没有 index 的文件会 print 一行警告；夹具本来就不带 index。
        self._stdout = sys.stdout
        sys.stdout = sys.stderr

    def tearDown(self) -> None:
        sys.stdout = self._stdout
        try:
            self.handle.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _records(self, **kwargs: object) -> list[dict[str, object]]:
        return scan_overview(self.handle, **kwargs)["records"]  # type: ignore[return-value]

    # -- 逐条判据 -------------------------------------------------------

    def test_a_single_point_ms2_gets_base_peak_and_transition_identity(self) -> None:
        record = self._records()[0]

        self.assertEqual(record["msLevel"], 2)
        self.assertEqual(record["peakCount"], 1)
        self.assertAlmostEqual(record["basePeakMz"], 94.0)
        self.assertEqual(record["transitionId"], "136>94@12")

    def test_base_peak_is_the_most_intense_peak_even_without_a_transition(self) -> None:
        record = self._records()[1]

        self.assertEqual(record["peakCount"], 2)
        self.assertAlmostEqual(record["basePeakMz"], 108.0)   # 90 强于 10
        self.assertNotIn("transitionId", record)

    def test_an_empty_scan_reports_no_base_peak_and_no_transition(self) -> None:
        record = self._records()[2]

        self.assertEqual(record["peakCount"], 0)
        self.assertIsNone(record["basePeakMz"])
        self.assertNotIn("transitionId", record)

    def test_a_single_peak_ms1_is_not_a_transition(self) -> None:
        record = self._records()[3]

        self.assertEqual(record["msLevel"], 1)
        self.assertAlmostEqual(record["basePeakMz"], 150.0)
        self.assertNotIn("transitionId", record)

    def test_a_missing_collision_energy_suppresses_the_transition(self) -> None:
        record = self._records()[4]

        self.assertAlmostEqual(record["basePeakMz"], 94.0)
        self.assertNotIn("transitionId", record)

    def test_an_mz_filter_that_drops_the_peak_suppresses_the_transition(self) -> None:
        # 钉住"判据用未过滤峰数"：过滤把 94 排除后，这张谱在视图里是 0 峰，
        # 不能因为"过滤后恰好剩一个峰"就合成 transition（那是另一种假阳性）。
        record = self._records(mz_min=100.0)[0]

        self.assertEqual(record["peakCount"], 0)
        self.assertIsNone(record["basePeakMz"])
        self.assertNotIn("transitionId", record)

    def test_base_peak_follows_the_filtered_view(self) -> None:
        # 108 与 94 都在窗口里时，基峰仍是 108；窗口只留 94 时，基峰跟着变成 94。
        records = self._records(mz_min=90.0, mz_max=100.0)

        self.assertAlmostEqual(records[1]["basePeakMz"], 94.0)
        self.assertEqual(records[1]["peakCount"], 1)

    # -- 摘要级的计数 ---------------------------------------------------

    def test_the_summary_counts_distinct_transitions_only_when_not_sampled(self) -> None:
        full = scan_overview(self.handle)
        sampled = scan_overview(self.handle, stride=2)

        self.assertEqual(full["transitionCount"], 1)
        # 抽样时整键不出现：抽样去重会偏小，而"偏小的计数"看起来完全正常。
        self.assertNotIn("transitionCount", sampled)

    def test_a_file_without_transitions_omits_the_count(self) -> None:
        path = make_mzml(self.root / "ms1.mzML", spectra=[(1.0, 100.0, 10.0), (2.0, 120.0, 20.0)])
        stat = path.stat()
        handle = build_handle(path, stat.st_mtime, stat.st_size)
        try:
            self.assertNotIn("transitionCount", scan_overview(handle))
        finally:
            handle.close()


class ScansCsvColumnsTests(unittest.TestCase):
    def test_the_csv_carries_sixteen_columns_and_blanks_are_empty(self) -> None:
        records = [
            {
                "scanIndex": 0,
                "retentionTimeMin": 1.0,
                "msLevel": 2,
                "peakCount": 1,
                "tic": 500.0,
                "basePeakMz": 94.0,
                "transitionId": "136>94@12",
                "precursor": {
                    "mz": 136.0,
                    "collisionEnergy": 12.0,
                    "polarity": "positive",
                },
            },
            {
                "scanIndex": 1,
                "retentionTimeMin": 2.0,
                "msLevel": 1,
                "peakCount": 0,
                "tic": 0.0,
                "basePeakMz": None,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = write_scans_csv(Path(tmp) / "scans.csv", records)
            with Path(path).open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))

        self.assertEqual(len(rows[0]), 16)
        self.assertEqual(rows[0][10:12], ["basePeakMz", "transitionId"])
        self.assertEqual(rows[1][10], "94.00000")      # m/z 定点 5 位
        self.assertEqual(rows[1][11], "136>94@12")     # 标签原样
        # 空谱：两格都空，不是 0。
        self.assertEqual(rows[2][10:12], ["", ""])


class ScansServiceTests(unittest.TestCase):
    def test_the_service_summary_survives_the_csv_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = make_mzml(root / "mrm.mzML", spectra=[SINGLE_POINT_MS2, TWO_PEAK_MS2])
            service = MsService()
            try:
                result = service.scans(path, output_dir=root / "out")
            finally:
                service.close()

            self.assertEqual(result["transitionCount"], 1)
            with Path(result["csvPath"]).open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(len(rows[0]), 16)
            transitions = {row[11] for row in rows[1:] if row[11]}
            self.assertEqual(transitions, {"136>94@12"})


class ScanConditionsTests(unittest.TestCase):
    """逐谱的扫描条件：从 ``<scan>`` 读、随 ``ms_scans`` 一起给出、CSV 里占末 4 列。"""

    def test_conditions_are_read_from_the_scan_element(self) -> None:
        spectrum = types.SimpleNamespace(element=ET.fromstring(SCAN_XML))

        conditions = _scan_conditions_of(spectrum)

        assert conditions is not None
        self.assertEqual(conditions["filterString"], "FTMS + p ESI Full ms")
        self.assertAlmostEqual(conditions["ionInjectionTime"], 3.5)
        self.assertAlmostEqual(conditions["resolvingPower"], 120000.0)
        self.assertEqual(conditions["scanWindow"], {"lowerLimit": 50.0, "upperLimit": 600.0})

    def test_a_spectrum_without_a_scan_element_has_no_conditions(self) -> None:
        spectrum = types.SimpleNamespace(element=ET.fromstring("<spectrum/>"))

        self.assertIsNone(_scan_conditions_of(spectrum))

    def test_the_csv_carries_the_scan_conditions_in_the_last_four_columns(self) -> None:
        records = [
            {
                "scanIndex": 0,
                "retentionTimeMin": 0.5,
                "msLevel": 1,
                "peakCount": 3,
                "tic": 9.0,
                "scan": {
                    "filterString": "FTMS + p ESI Full ms",
                    "ionInjectionTime": 3.5,
                    "resolvingPower": 120000.0,
                    "scanWindow": {"lowerLimit": 50.0, "upperLimit": 600.0},
                },
            },
            {"scanIndex": 1, "retentionTimeMin": 0.6, "msLevel": 1, "peakCount": 0, "tic": 0.0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = write_scans_csv(Path(tmp) / "scans.csv", records)
            with Path(path).open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))

        self.assertEqual(
            rows[0][-4:],
            ["filterString", "ionInjectionTime", "resolvingPower", "scanWindow"],
        )
        self.assertEqual(rows[1][-4], "FTMS + p ESI Full ms")
        self.assertEqual(rows[1][-3], "3.5")
        self.assertEqual(rows[1][-2], "120000")
        self.assertEqual(rows[1][-1], "50-600")
        # 没有记录扫描条件时：4 个空单元格，不是 0。
        self.assertEqual(rows[2][-4:], ["", "", "", ""])

    def test_scan_overview_keeps_the_conditions_per_scan(self) -> None:
        handle = make_handle_like((1.0, 2.0))

        def fake_read(_handle, index):
            return (
                np.asarray([100.0]),
                np.asarray([1.0]),
                1,
                None,
                {"filterString": f"scan-{index}"},
            )

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            overview = scan_overview(handle)

        self.assertEqual(
            [record["scan"]["filterString"] for record in overview["records"]],
            ["scan-0", "scan-1"],
        )


def make_handle_like(retention_times: tuple[float, ...]):
    """造一个只带索引的 handle（scan_overview 只用到 RT / 谱数与读取函数）。"""

    from ms_reader.mzml_reader import MzmlHandle

    return MzmlHandle(
        path=Path("fake.mzML"),
        reader=object(),
        retention_times=np.asarray(retention_times, dtype=float),
        spectrum_ids=np.asarray(list(range(len(retention_times))), dtype=object),
        ms_levels=np.asarray([1] * len(retention_times), dtype=int),
        source_mtime=0.0,
        source_size=0,
    )


if __name__ == "__main__":
    unittest.main()
