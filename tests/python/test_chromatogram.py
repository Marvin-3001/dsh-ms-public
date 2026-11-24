"""``chromatogramList`` 读取（目录 / 单条曲线）与"0 张谱"分支的回归测试。

这一组测试全部用**真实写出的小 mzML**：要测的形状是"文件里有哪些 XML 元素"
（没有 ``spectrumList``、只有 ``chromatogramList``），mock 读取层造不出这种文件。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import _bootstrap  # noqa: F401
from _fixtures import PASCAL, make_mzml

from ms_reader.chromatogram import (
    _intensity_unit_of,
    _transition_of,
    _type_of,
    catalog,
    curve,
    find,
    inline_entries,
)
from ms_reader.errors import MsError
from ms_reader.mzml_reader import (
    MzmlHandle,
    build_handle,
    chromatogram_count_from_bytes,
    scan_overview,
    select_scan,
    select_scan_level,
    summarize_mzml,
    tic_from_chromatogram,
    tic_from_spectra,
)
from ms_reader.service import MsService

_TIC = {
    "id": "TIC",
    "time": [1.0, 2.0, 3.0, 4.0],
    "intensity": [5.0, 500.0, 50.0, 5.0],
    "type_accession": "MS:1000235",
    "type_name": "total ion current chromatogram",
}

_SRM_A = {
    "id": "SRM SIC 87,46",
    "time": [1.0, 2.0, 3.0, 4.0],
    "intensity": [10.0, 100.0, 30.0, 5.0],
    "q1": 87.0,
    "q3": 46.0,
    "ce": 15.0,
}

_SRM_B = {
    "id": "SRM SIC 87,108",
    "time": [1.0, 2.0, 3.0],
    "intensity": [1.0, 20.0, 2.0],
    "q1": 87.0,
    "q3": 108.0,
    "ce": 15.0,
}

_PRESSURE = {
    "id": "Pump A: Pressure",
    "time": [0.5, 1.0, 1.5],
    "intensity": [900.0, 1000.0, 950.0],
    "type_accession": "MS:1003019",
    "type_name": "pressure chromatogram",
    "unit": PASCAL,
}

_CHROMATOGRAM_XML = """
<chromatogram id="SRM SIC 87,46" defaultArrayLength="2">
  <cvParam accession="MS:1001473" name="selected reaction monitoring chromatogram" value=""/>
  <precursor>
    <isolationWindow><cvParam accession="MS:1000827" name="isolation window target m/z" value="87.0"/></isolationWindow>
    <activation><cvParam accession="MS:1000045" name="collision energy" value="15.0"/></activation>
  </precursor>
  <product>
    <isolationWindow><cvParam accession="MS:1000827" name="isolation window target m/z" value="46.0"/></isolationWindow>
  </product>
  <binaryDataArrayList count="2">
    <binaryDataArray><cvParam accession="MS:1000515" name="intensity array" value="" unitName="number of detector counts"/></binaryDataArray>
  </binaryDataArrayList>
</chromatogram>
"""


class _MzmlTestCase(unittest.TestCase):
    """把"写文件、开句柄、收尾"这三件事集中起来。"""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="ms-chrom-")
        self.root = Path(self._tmp)
        self._handles: list[MzmlHandle] = []
        # pymzML 对**没有 index** 的 mzML 会往 stdout 打一行警告。夹具本来就不带 index
        # （msconvert 的产物总是带），这行警告是预期的，但它会把测试输出淹掉。
        self._stdout = sys.stdout
        sys.stdout = sys.stderr

    def tearDown(self) -> None:
        sys.stdout = self._stdout
        for handle in self._handles:
            try:
                handle.close()
            except Exception:  # noqa: BLE001 - 收尾失败不该掩盖断言
                pass
        shutil.rmtree(self._tmp, ignore_errors=True)

    def open(self, path: Path) -> MzmlHandle:
        stat = path.stat()
        handle = build_handle(path, stat.st_mtime, stat.st_size)
        self._handles.append(handle)
        return handle

    def write(self, name: str = "sample.mzML", **kwargs: object) -> Path:
        return make_mzml(self.root / name, **kwargs)  # type: ignore[arg-type]


class CatalogTests(_MzmlTestCase):
    def test_reads_every_chromatogram_with_its_own_metadata(self) -> None:
        path = self.write(chromatograms=[_TIC, _SRM_A, _SRM_B, _PRESSURE])
        entries = catalog(self.open(path))

        self.assertEqual([entry.id for entry in entries], [
            "TIC", "SRM SIC 87,46", "SRM SIC 87,108", "Pump A: Pressure",
        ])
        self.assertEqual([entry.index for entry in entries], [0, 1, 2, 3])

        tic = entries[0]
        self.assertEqual(tic.type, "TIC")
        self.assertEqual(tic.type_accession, "MS:1000235")
        self.assertIsNone(tic.q1)
        self.assertEqual(tic.points, 4)
        self.assertAlmostEqual(tic.rt_start_min, 1.0)
        self.assertAlmostEqual(tic.rt_end_min, 4.0)
        self.assertAlmostEqual(tic.apex_retention_time_min, 2.0)
        self.assertAlmostEqual(tic.apex_intensity, 500.0)
        self.assertEqual(tic.intensity_unit, "number of detector counts")

        first = entries[1]
        self.assertEqual(first.type, "SRM")
        self.assertAlmostEqual(first.q1, 87.0)
        self.assertAlmostEqual(first.q3, 46.0)
        self.assertAlmostEqual(first.collision_energy, 15.0)
        self.assertEqual(first.polarity, None)
        self.assertEqual(first.points, 4)

        pressure = entries[3]
        # 非质谱通道：类型必须按 cvParam 的 name 回退，强度单位必须逐条读出来。
        self.assertEqual(pressure.type, "PRESSURE")
        self.assertEqual(pressure.intensity_unit, "pascal")
        self.assertIsNone(pressure.q1)

    def test_the_two_transitions_of_one_precursor_stay_distinct(self) -> None:
        # Q1/Q3 共用同一个 accession（MS:1000827）：整段取会把 Q3 当成 Q1。
        path = self.write(chromatograms=[_SRM_A, _SRM_B])
        entries = catalog(self.open(path))

        self.assertEqual(
            [(entry.q1, entry.q3) for entry in entries],
            [(87.0, 46.0), (87.0, 108.0)],
        )

    def test_the_catalogue_is_cached_on_the_handle(self) -> None:
        path = self.write(chromatograms=[_TIC, _SRM_A])
        handle = self.open(path)

        self.assertIs(catalog(handle), catalog(handle))

    def test_a_broken_entry_is_skipped_with_a_warning_not_a_crash(self) -> None:
        nameless = {"id": None, "time": [1.0, 2.0], "intensity": [1.0, 2.0]}
        mismatched = {"id": "bad lengths", "time": [1.0, 2.0, 3.0], "intensity": [1.0, 2.0]}
        path = self.write(chromatograms=[_TIC, nameless, mismatched])
        handle = self.open(path)

        entries = catalog(handle)

        self.assertEqual([entry.id for entry in entries], ["TIC"])
        skipped = [item for item in handle.warnings if "跳过了 1 条色谱" in item]
        self.assertEqual(len(skipped), 2)

    def test_inline_entries_are_bounded(self) -> None:
        path = self.write(chromatograms=[_TIC, _SRM_A, _SRM_B])
        entries = catalog(self.open(path))

        self.assertEqual(len(inline_entries(entries, 2)), 2)
        self.assertEqual(len(inline_entries(entries, 99)), 3)
        self.assertEqual(inline_entries(entries, 0), [])


class NamespaceTests(unittest.TestCase):
    """pymzML 在"按 id 取"时会把片段解析成没有 xmlns 的元素。

    它自己的 ``get_chromatogram_properties()`` 在这种情况下**静默返回 None**
    （实现里用的是 ``tag.endswith("}cvParam")``）。本插件的取值必须对带不带
    命名空间一视同仁，否则同一份数据会因为"是怎么取到的"给出两套答案。
    """

    def test_extraction_does_not_depend_on_the_default_namespace(self) -> None:
        namespaced = ET.fromstring(
            f'<root xmlns="http://psi.hupo.org/ms/mzml">{_CHROMATOGRAM_XML}</root>'
        )
        plain = ET.fromstring(f"<root>{_CHROMATOGRAM_XML}</root>")

        for root in (namespaced, plain):
            element = root[0]
            self.assertEqual(
                _transition_of(element),
                {"q1": 87.0, "q3": 46.0, "collisionEnergy": 15.0},
            )
            self.assertEqual(_type_of(element), ("SRM", "MS:1001473"))
            self.assertEqual(_intensity_unit_of(element), "number of detector counts")


class FindAndCurveTests(_MzmlTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.write(chromatograms=[_TIC, _SRM_A, _SRM_B])
        self.handle = self.open(self.path)

    def test_find_by_exact_id(self) -> None:
        entry = find(self.handle, chromatogram_id="SRM SIC 87,108")

        self.assertEqual(entry.id, "SRM SIC 87,108")
        self.assertAlmostEqual(entry.q3, 108.0)

    def test_find_by_index(self) -> None:
        entry = find(self.handle, index=0)

        self.assertEqual(entry.id, "TIC")

    def test_a_near_miss_is_reported_with_the_available_ids(self) -> None:
        # 不做模糊匹配：猜一个近似会把用户带到另一条曲线上。
        with self.assertRaises(MsError) as caught:
            find(self.handle, chromatogram_id="SRM SIC 87.0,46.0")

        self.assertEqual(caught.exception.code, "CHROMATOGRAM_NOT_FOUND")
        self.assertIn("SRM SIC 87,46", caught.exception.message)
        self.assertIn("action='list'", caught.exception.message)

    def test_no_selector_is_an_argument_error(self) -> None:
        with self.assertRaises(MsError) as caught:
            find(self.handle)

        self.assertEqual(caught.exception.code, "BAD_CHROMATOGRAM_SELECTOR")

    def test_find_without_any_chromatogram(self) -> None:
        empty = self.write("plain.mzML", spectra=[(1.0, 100.0, 10.0)])
        handle = self.open(empty)

        with self.assertRaises(MsError) as caught:
            find(handle, chromatogram_id="TIC")

        self.assertEqual(caught.exception.code, "CHROMATOGRAM_NOT_FOUND")
        self.assertIn("没有色谱图", caught.exception.message)

    def test_curve_returns_the_axes_and_is_cached(self) -> None:
        entry = find(self.handle, chromatogram_id="SRM SIC 87,46")

        times, intensities = curve(self.handle, entry)
        again = curve(self.handle, entry)

        self.assertEqual(times.tolist(), [1.0, 2.0, 3.0, 4.0])
        self.assertEqual(intensities.tolist(), [10.0, 100.0, 30.0, 5.0])
        self.assertIs(times, again[0])


class ZeroSpectraTests(_MzmlTestCase):
    """0 张谱：读层不能把它当错误，但谱类读取必须拒答。"""

    def setUp(self) -> None:
        super().setUp()
        self.path = self.write(chromatograms=[_TIC, _SRM_A, _SRM_B, _PRESSURE])
        self.handle = self.open(self.path)

    def test_the_handle_is_built_instead_of_raising(self) -> None:
        self.assertEqual(self.handle.scan_count, 0)
        self.assertEqual(self.handle.chromatogram_count, 4)
        self.assertTrue(any("纯色谱图" in item for item in self.handle.warnings))

    def test_probe_reports_both_counts_and_no_scan_statistics(self) -> None:
        summary = summarize_mzml(self.handle, deep=True)

        self.assertEqual(summary["spectrumCount"], 0)
        self.assertEqual(summary["chromatogramCount"], 4)
        self.assertEqual(summary["dataKind"], "chromatogram-only")
        self.assertIsNone(summary["rtStartMin"])
        self.assertIsNone(summary["rtEndMin"])
        self.assertIsNone(summary["medianScanIntervalMin"])
        # 没有谱就没有"峰数/apex"可报：这些键不该出现，而不是填 0。
        self.assertNotIn("apex", summary)
        self.assertNotIn("peakCountMedian", summary)

    def test_the_tic_still_comes_from_the_chromatogram(self) -> None:
        times, intensities = tic_from_chromatogram(self.handle)

        self.assertEqual(times.tolist(), [1.0, 2.0, 3.0, 4.0])
        self.assertAlmostEqual(float(intensities.max()), 500.0)

    def test_spectrum_side_reads_refuse_with_a_directed_message(self) -> None:
        calls = (
            lambda: scan_overview(self.handle),
            lambda: select_scan(self.handle, 2.0),
            lambda: select_scan_level(self.handle, None),
            lambda: select_scan_level(self.handle, 2),
            lambda: tic_from_spectra(self.handle),
        )
        for call in calls:
            with self.assertRaises(MsError) as caught:
                call()
            self.assertEqual(caught.exception.code, "NO_SPECTRA")
            # 方向必须对：说"用 ms_chromatogram"，而不是"请重新转换"。
            self.assertIn("ms_chromatogram", caught.exception.message)
            self.assertNotIn("请重新转换", caught.exception.message)

    def test_an_empty_product_is_reported_as_empty(self) -> None:
        # 真实转换"什么都没留下"时写出的是 <spectrumList count="0"/>（msconvert 总会写这个
        # 元素）。这一档必须走到"既没有谱也没有色谱图"，而不是被当成坏文件。
        empty = self.write("empty.mzML", with_empty_spectrum_list=True)
        stat = empty.stat()

        with self.assertRaises(MsError) as caught:
            build_handle(empty, stat.st_mtime, stat.st_size)

        self.assertEqual(caught.exception.code, "NO_SPECTRA")
        self.assertIn("既没有谱也没有色谱图", caught.exception.message)

    def test_a_file_with_neither_list_is_reported_as_unreadable(self) -> None:
        # 两个列表都没有时 pymzML 自己会在哨兵值上取 .tag 抛 AttributeError（实测），
        # 于是这里只能如实报"读不了"。msconvert 不会写出这种文件；写这条测试是为了
        # 钉住"读不了"**不等于**"没有数据"——两者的建议不同。
        broken = self.write("broken.mzML")
        stat = broken.stat()

        with self.assertRaises(MsError) as caught:
            build_handle(broken, stat.st_mtime, stat.st_size)

        self.assertEqual(caught.exception.code, "MZML_UNREADABLE")

    def test_the_chromatogram_count_survives_an_empty_spectrum_list(self) -> None:
        # 文件里写了 <spectrumList count="0"/> 时，pymzML 停在那里、报不出色谱图数；
        # 只能由插件自己数。这条走的正是那个回退分支。
        path = self.write(
            "explicit-empty.mzML",
            chromatograms=[_TIC, _SRM_A],
            with_empty_spectrum_list=True,
        )
        handle = self.open(path)

        self.assertEqual(handle.scan_count, 0)
        self.assertEqual(handle.chromatogram_count, 2)
        self.assertEqual([entry.id for entry in catalog(handle)], ["TIC", "SRM SIC 87,46"])

    def test_the_byte_scan_trusts_the_declared_count(self) -> None:
        path = self.write(
            "declared.mzML", chromatograms=[_TIC], chromatogram_list_count=7
        )

        self.assertEqual(chromatogram_count_from_bytes(path), 7)


class MixedFileTests(_MzmlTestCase):
    """有谱也有色谱图的文件（常见的全扫描 + 泵压/流速）。"""

    def test_spectra_and_chromatograms_coexist(self) -> None:
        path = self.write(
            spectra=[(1.0, 100.0, 10.0), (2.0, 100.0, 20.0)],
            chromatograms=[_TIC, _PRESSURE],
        )
        handle = self.open(path)

        self.assertEqual(handle.scan_count, 2)
        self.assertEqual([entry.id for entry in catalog(handle)], ["TIC", "Pump A: Pressure"])

        summary = summarize_mzml(handle, deep=True)
        self.assertEqual(summary["spectrumCount"], 2)
        self.assertEqual(summary["chromatogramCount"], 2)
        self.assertEqual(summary["dataKind"], "spectra")

    def test_an_unreadable_handle_still_reports_the_unknown_count(self) -> None:
        # 浅层 probe 不做字节扫描：chromatogramCount 必须是 None（= 没数），不是 0。
        path = self.write(
            spectra=[(1.0, 100.0, 10.0)], chromatograms=[_TIC]
        )
        handle = self.open(path)

        summary = summarize_mzml(handle, deep=False)

        self.assertIsNone(summary["chromatogramCount"])


class ServiceTests(_MzmlTestCase):
    """service 层：内联截断、落盘、sidecar。"""

    def setUp(self) -> None:
        super().setUp()
        self.path = self.write(chromatograms=[_TIC, _SRM_A, _SRM_B, _PRESSURE])
        self.output = self.root / "out"
        self.service = MsService()

    def tearDown(self) -> None:
        self.service.close()
        super().tearDown()

    def test_list_writes_the_complete_table_and_bounds_the_inline_part(self) -> None:
        result = self.service.chromatograms(self.path, output_dir=self.output, limit=2)

        self.assertEqual(result["action"], "list")
        self.assertEqual(result["chromatogramCount"], 4)
        self.assertEqual(result["spectrumCount"], 0)
        self.assertEqual(len(result["entries"]), 2)
        self.assertEqual(result["entriesOmitted"], 2)

        header, rows = self._rows(result["catalogCsvPath"])
        self.assertEqual(header[0], "index")
        self.assertIn("collisionEnergy", header)
        self.assertIn("intensityUnit", header)
        self.assertEqual(len(rows), 4)

    def test_get_writes_the_curve_and_a_self_describing_sidecar(self) -> None:
        result = self.service.chromatograms(
            self.path,
            output_dir=self.output,
            mode="get",
            chromatogram_id="SRM SIC 87,46",
        )

        self.assertEqual(result["id"], "SRM SIC 87,46")
        self.assertAlmostEqual(result["q1"], 87.0)
        self.assertAlmostEqual(result["collisionEnergy"], 15.0)
        self.assertEqual(result["points"], 4)
        self.assertEqual(len(result["topPoints"]), 4)

        header, rows = self._rows(result["csvPath"])
        self.assertEqual(header, ["retentionTimeMin", "intensity"])
        self.assertEqual(len(rows), 4)

        sidecar = json.loads(Path(result["csvQueryPath"]).read_text(encoding="utf-8"))
        self.assertEqual(sidecar["tool"], "ms_chromatogram")
        self.assertEqual(sidecar["chromatogram"]["id"], "SRM SIC 87,46")
        self.assertEqual(sidecar["columns"], ["retentionTimeMin", "intensity"])

    def test_a_bad_mode_is_rejected(self) -> None:
        with self.assertRaises(MsError) as caught:
            self.service.chromatograms(self.path, output_dir=self.output, mode="rows")

        self.assertEqual(caught.exception.code, "BAD_CHROMATOGRAM_MODE")

    def test_probe_through_the_service_sees_a_chromatogram_only_file(self) -> None:
        summary = self.service.probe(self.path)

        self.assertEqual(summary["dataKind"], "chromatogram-only")
        self.assertEqual(summary["chromatogramCount"], 4)

    def _rows(self, path: str) -> tuple[list[str], list[list[str]]]:
        import csv

        with Path(path).open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        return rows[0], rows[1:]


if __name__ == "__main__":
    unittest.main()
