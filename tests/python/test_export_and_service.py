"""CSV 落盘、路径约定，以及 service 层组合行为的回归测试。"""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import _bootstrap  # noqa: F401
from _fixtures import SCIC_AUTO_MS2, acqmethod_xml, make_fake_d, make_mzml

from ms_reader.eic import rt_axis_digest
from ms_reader.errors import MsError
from ms_reader.export import (
    INTENSITY_FORMAT,
    MZ_FORMAT,
    RETENTION_TIME_FORMAT,
    write_eic_csv,
    write_rows_csv,
    write_scans_csv,
    write_spectrum_csv,
    write_tic_csv,
)
from ms_reader.mzml_reader import MzmlHandle
from ms_reader.paths import default_output_dir, derived_dir, resolve_output_dir, safe_name
from ms_reader.proteowizard import (
    STATUS_FOUND_IN_INSTALL_DIR,
    STATUS_NOT_FOUND,
    MSConvertLocation,
)
from ms_reader.service import MsService, _finish_acquisition


def read_csv(path: str) -> tuple[list[str], list[list[str]]]:
    """读回一个 CSV，返回 (表头, 数据行)。"""

    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    return rows[0], rows[1:]


class FakeSpectrum:
    """只实现 mz / i / ms_level 的假谱图。"""

    def __init__(self, mz: float, intensity: float, ms_level: int = 1) -> None:
        self.mz = np.asarray([mz], dtype=float)
        self.i = np.asarray([intensity], dtype=float)
        self.ms_level = ms_level


class FakeChromatogram:
    """只实现 peaks() 的假色谱。"""

    def __init__(self, peaks: list[list[float]]) -> None:
        self._peaks = peaks

    def peaks(self) -> list[list[float]]:
        return self._peaks


class FakeReader:
    """按 ID 返回假谱图、按 ``"TIC"`` 返回假色谱的 Reader。

    这样测试就不会退化成真的去打开文件——真实文件打开失败时 pymzML 会漏句柄，
    在 Windows 上锁住文件，测试反而会因此失败。
    """

    def __init__(self, peaks: list[list[float]], spectra: list[FakeSpectrum]) -> None:
        self._peaks = peaks
        self._spectra = spectra

    def __getitem__(self, key: object) -> object:
        if key == "TIC":
            return FakeChromatogram(self._peaks)
        return self._spectra[int(key)]  # type: ignore[index]


class FakeCache:
    """总是返回同一个句柄的假缓存。"""

    def __init__(self, handle: MzmlHandle) -> None:
        self.handle = handle
        self.closed = False

    def get(self, _path: object) -> MzmlHandle:
        return self.handle

    def close_all(self) -> None:
        self.closed = True


def make_handle(mzml_path: Path, retention_times: tuple[float, ...], tic: tuple[float, ...]) -> MzmlHandle:
    """构造一个带假 TIC 色谱与假谱图的句柄。"""

    times = np.asarray(retention_times, dtype=float)
    spectra = [FakeSpectrum(100.0 + index, float(value)) for index, value in enumerate(tic)]
    return MzmlHandle(
        path=mzml_path,
        reader=FakeReader(
            [[float(rt), float(i)] for rt, i in zip(retention_times, tic)], spectra
        ),
        retention_times=times,
        spectrum_ids=np.arange(times.size, dtype=object),
        ms_levels=np.ones(times.size, dtype=int),
        source_mtime=0.0,
        source_size=1024,
    )


class ExportTests(unittest.TestCase):
    def test_tic_csv_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "tic.csv"

            path = write_tic_csv(
                target, np.array([1.0, 2.0]), np.array([10.0, 20.5])
            )
            header, rows = read_csv(path)

        self.assertEqual(header, ["retentionTimeMin", "intensity"])
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(float(rows[1][1]), 20.5)

    def test_spectrum_csv_keeps_every_peak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_spectrum_csv(
                Path(tmp) / "s.csv", np.array([100.0, 200.0]), np.array([1.0, 2.0])
            )
            header, rows = read_csv(path)

        self.assertEqual(header, ["mz", "intensity"])
        self.assertEqual(len(rows), 2)

    def test_scans_csv_writes_the_expected_columns(self) -> None:
        records = [
            {"scanIndex": 0, "retentionTimeMin": 0.5, "msLevel": 1, "peakCount": 3, "tic": 9.0},
            {"scanIndex": 1, "retentionTimeMin": 0.6, "msLevel": 2, "peakCount": 0, "tic": 0.0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = write_scans_csv(Path(tmp) / "scans.csv", records)
            header, rows = read_csv(path)

        # 列**恒定**为 16：不做"纯 MS1 数据就用 5 列"的自适应，否则消费者无法只写一个解析器。
        self.assertEqual(
            header,
            [
                "scanIndex", "retentionTimeMin", "msLevel", "peakCount", "tic",
                "precursorMz", "precursorCharge", "precursorIntensity",
                "collisionEnergy", "polarity", "basePeakMz", "transitionId",
                "filterString", "ionInjectionTime", "resolvingPower", "scanWindow",
            ],
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][3], "0")
        # 没有母离子信息、没有过渡身份、也没有扫描条件 → 11 个空单元格。
        # 空表示"没有这项信息"，不是 0。
        self.assertEqual(rows[0][5:], [""] * 11)

    def test_scans_csv_writes_the_precursor_columns_when_present(self) -> None:
        records = [
            {
                "scanIndex": 8,
                "retentionTimeMin": 0.181317,
                "msLevel": 2,
                "peakCount": 298,
                "tic": 1857994.568824768,
                "precursor": {
                    "mz": 144.982498168945,
                    "intensity": 1.0257944e07,
                    "charge": 1,
                    "collisionEnergy": 2.0,
                    "polarity": "positive",
                    "isolationWindow": {"targetMz": 144.982498168945},
                },
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = write_scans_csv(Path(tmp) / "scans.csv", records)
            _header, rows = read_csv(path)

        self.assertEqual(rows[0][5], "144.98250")          # m/z 定点 5 位
        self.assertEqual(rows[0][6], "1")
        self.assertAlmostEqual(float(rows[0][7]), 1.0257944e07)
        self.assertEqual(rows[0][8], "2")                  # 能量用有效数字，不摆无意义的尾零
        self.assertEqual(rows[0][9], "positive")


class ExportPrecisionTests(unittest.TestCase):
    """落盘数值的精度口径：m/z 定点小数、强度有效数字、保留时间 6 位小数。

    实测依据（本机三份真实数据逐峰比对，见 docs/dsh-ms/dsh-ms-dev-notes.md）：
    ``%.6g`` 的 m/z 最坏相对误差 4.99 ppm，大 m/z 会被截断；而定点小数在
    ``normalize=True`` 时会把小的非零强度写成 0（``%.4f`` 实测归零 2.90%）。
    所以**按列**定格式，一个格式串套所有列是错的方向。
    """

    def test_a_large_mz_is_no_longer_truncated_by_significant_digits(self) -> None:
        # 这正是 %.6g 会截断的场景：2000.123456789 -> "2000.12"（误差 0.0035 Da）。
        value = 2000.123456789
        with tempfile.TemporaryDirectory() as tmp:
            path = write_spectrum_csv(
                Path(tmp) / "s.csv", np.array([value]), np.array([1.0])
            )
            _header, rows = read_csv(path)

        written = float(rows[0][0])
        self.assertLessEqual(abs(written - value), 5e-6)
        self.assertEqual(MZ_FORMAT, "%.5f")

    def test_a_tiny_normalized_intensity_is_not_written_as_zero(self) -> None:
        # normalize=True 时基峰为 100，最弱的峰可以低到 1e-5；定点小数会把它写成 0。
        value = 2.33858e-05
        with tempfile.TemporaryDirectory() as tmp:
            path = write_spectrum_csv(
                Path(tmp) / "s.csv", np.array([144.982498168945]), np.array([value])
            )
            _header, rows = read_csv(path)

        written = float(rows[0][1])
        self.assertNotEqual(written, 0.0)
        self.assertLess(abs(written - value) / value, 1e-4)
        self.assertEqual(INTENSITY_FORMAT, "%.10g")

    def test_retention_time_keeps_six_decimals(self) -> None:
        # 31.093412 min 在 %.6g 下会变成 "31.0934"（0.1 s 分辨率，比 scan_overview
        # 自己的 round(rt, 6) 还粗）。保留时间有自己的量纲，不套用 m/z 的格式。
        with tempfile.TemporaryDirectory() as tmp:
            path = write_tic_csv(
                Path(tmp) / "t.csv", np.array([31.093412]), np.array([1.0])
            )
            _header, rows = read_csv(path)

        self.assertEqual(rows[0][0], "31.093412")
        self.assertEqual(RETENTION_TIME_FORMAT, "%.6f")

    def test_scans_csv_keeps_the_tic_but_formats_each_column_on_its_own(self) -> None:
        records = [{"scanIndex": 0, "retentionTimeMin": 0.0454667, "msLevel": 1,
                    "peakCount": 3, "tic": 1.0257944e07}]
        with tempfile.TemporaryDirectory() as tmp:
            path = write_scans_csv(Path(tmp) / "scans.csv", records)
            _header, rows = read_csv(path)

        self.assertEqual(rows[0][1], "0.045467")
        self.assertAlmostEqual(float(rows[0][4]), 1.0257944e07)

    def test_a_row_wider_than_the_header_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MsError) as caught:
                write_rows_csv(Path(tmp) / "x.csv", ("a", "b"), [(1.0, 2.0, 3.0)])

        self.assertEqual(caught.exception.code, "BAD_ROW_WIDTH")

    def test_a_format_spec_that_does_not_match_the_header_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MsError) as caught:
                write_rows_csv(
                    Path(tmp) / "x.csv", ("a", "b"), [(1.0, 2.0)],
                    float_formats=("%.2f",),
                )

        self.assertEqual(caught.exception.code, "BAD_FORMAT_SPEC")

    def test_the_legacy_single_format_still_applies_to_every_float_column(self) -> None:
        # 旧名 float_format 保留：一个格式串套所有浮点列（write_rows_csv 是包公开面）。
        with tempfile.TemporaryDirectory() as tmp:
            path = write_rows_csv(
                Path(tmp) / "x.csv", ("a", "b"), [(1.23456, 2.34567)],
                float_format="%.3f",
            )
            _header, rows = read_csv(path)

        self.assertEqual(rows[0], ["1.235", "2.346"])


class PathTests(unittest.TestCase):
    def test_default_output_dir_is_this_plugin_directory_under_output(self) -> None:
        # 工作区里所有插件的产物共用一个 output/ 总根，各自占它下面的同名子目录；
        # 本插件是 output/dsh-ms。这一档只在"调用不属于任何会话"时生效。
        self.assertEqual(
            resolve_output_dir(None), (Path.cwd() / "output" / "dsh-ms").resolve()
        )
        self.assertEqual(default_output_dir(), (Path.cwd() / "output" / "dsh-ms").resolve())

    def test_explicit_output_dir_becomes_absolute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(resolve_output_dir(tmp), Path(tmp).resolve())

    def test_derived_dir_is_namespaced_by_source_path(self) -> None:
        # 目录名 = 可读前缀 + 源绝对路径的短摘要。**摘要不是装饰**：mzML 的命名只由
        # 「上一级目录名 + 文件名」决定，所以同一个源转两次到不同 outputDir 会得到
        # 完全同名的 mzML；派生目录若只按名字归并，两份数据的 CSV 就会互相覆盖。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "run-a" / "run1" / "sample.d"
            second = root / "run-b" / "run1" / "sample.d"
            first.mkdir(parents=True)
            second.mkdir(parents=True)

            target = derived_dir(root / "out", first)
            again = derived_dir(root / "out", first)
            other = derived_dir(root / "out", second)

            self.assertTrue(target.is_dir())
            self.assertRegex(target.name, r"^sample_[0-9a-f]{8}$")
            # 同一份源 → 同一条路径（入参的纯函数）
            self.assertEqual(target, again)
            # 同名但不同路径的两个源 → 两个目录
            self.assertNotEqual(target, other)

    def test_unsafe_characters_are_replaced(self) -> None:
        # 'a/b:c*?"<>|' 里的非法字符是 / : * ? " < > |，共 8 个，
        # 其中 / 与 : 夹在字母之间，所以结果是 a_b_c 再加 6 个下划线。
        self.assertEqual(safe_name('a/b:c*?"<>|'), "a_b_c" + "_" * 6)


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        # 合成的 .d 只有旁挂 XML，msaccess metadata 必然失败。这些用例只关心 probe
        # 自己的组装与缓存判断，因此把外部工具挡掉（等价于"这台机器没装 msaccess"）。
        patcher = patch(
            "ms_reader.service.read_msaccess_metadata",
            side_effect=MsError("MSCONVERT_NOT_FOUND", "test"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_probe_on_a_d_directory_reports_cached_mzml_and_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, scans=87)
            service = MsService()

            result = service.probe(d_dir, output_dir=root / "out")

        self.assertEqual(result["kind"], "agilent-d")
        self.assertEqual(result["scans"], 87)
        self.assertFalse(result["cachedMzml"]["exists"])
        self.assertTrue(str(result["cachedMzml"]["path"]).endswith(".mzML"))
        self.assertEqual(result["outputDir"], str((root / "out").resolve()))

    def test_probe_reports_an_existing_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, scans=87)
            out = root / "out"
            out.mkdir()
            from ms_reader.converter import _write_sidecar, mzml_output_path

            cached = mzml_output_path(d_dir, out)
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(b"x" * (3 * 1024 * 1024))
            # sidecar 是"这份 mzML 属于谁"的凭据：没有它，probe 会改道到带哈希的
            # 路径并报 exists=False（见下一个用例）。
            error = _write_sidecar(cached, d_dir, {"filters": [], "conversionFlags": []})
            self.assertIsNone(error)

            result = MsService().probe(d_dir, output_dir=out)

        self.assertTrue(result["cachedMzml"]["exists"])
        self.assertGreater(result["cachedMzml"]["sizeMb"], 0)

    def test_probe_does_not_claim_an_unowned_cache(self) -> None:
        # P1-3 的 3b 在 probe 上的表现：无主文件不算本样品的缓存，
        # 报告的路径是插件实际会写入的（带哈希的）那一个，原文件不动。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, scans=87)
            out = root / "out"
            out.mkdir()
            from ms_reader.converter import mzml_output_path

            unowned = mzml_output_path(d_dir, out)
            unowned.parent.mkdir(parents=True, exist_ok=True)
            unowned.write_bytes(b"x" * 1024)

            result = MsService().probe(d_dir, output_dir=out)
            untouched = unowned.read_bytes()

        self.assertFalse(result["cachedMzml"]["exists"])
        self.assertNotEqual(Path(result["cachedMzml"]["path"]), unowned)
        self.assertEqual(untouched, b"x" * 1024)

    def test_probe_on_a_missing_path_is_rejected(self) -> None:
        with self.assertRaises(MsError) as caught:
            MsService().probe("Z:/nope.d")

        self.assertEqual(caught.exception.code, "PATH_NOT_FOUND")

    def test_probe_reports_a_usable_conversion_without_warning(self) -> None:        # 本机的常态（标准安装目录命中、不在 PATH 上）：结果里说明来源，
        # 但不追加 warning——每次探针都喊一句会变成噪音。
        location = MSConvertLocation(
            STATUS_FOUND_IN_INSTALL_DIR,
            Path("C:/Tools/ProteoWizard 3.0.25229/msconvert.exe"),
            "install-dir",
            "3.0.25229",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, scans=87)
            with patch("ms_reader.service.locate_msconvert", return_value=location):
                result = MsService().probe(d_dir, output_dir=root / "out")

        self.assertTrue(result["conversion"]["available"])
        self.assertEqual(result["conversion"]["status"], STATUS_FOUND_IN_INSTALL_DIR)
        self.assertEqual(result["conversion"]["source"], "install-dir")
        self.assertFalse(result["conversion"]["onPath"])
        self.assertIn("不在 PATH 上", result["conversion"]["detail"])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["scans"], 87)

    def test_probe_warns_about_a_missing_msconvert_and_still_reports_metadata(self) -> None:
        # 缺 msconvert 时探针仍要能用：元数据照常返回，warning 说清"只有峰读不了"。
        location = MSConvertLocation(STATUS_NOT_FOUND, None, None, None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, scans=87)
            with patch("ms_reader.service.locate_msconvert", return_value=location):
                result = MsService().probe(d_dir, output_dir=root / "out")

        self.assertFalse(result["conversion"]["available"])
        self.assertEqual(result["conversion"]["status"], STATUS_NOT_FOUND)
        self.assertEqual(result["scans"], 87)
        self.assertTrue(
            any("没找到 msconvert" in warning for warning in result["warnings"]),
            result["warnings"],
        )

    def test_probe_rejects_an_unknown_metadata_depth(self) -> None:
        with self.assertRaises(MsError) as caught:
            MsService().probe("x.d", metadata_depth="everything")

        self.assertEqual(caught.exception.code, "BAD_METADATA_DEPTH")

    def _devices(self, root: Path) -> Path:
        d_dir = make_fake_d(root, scans=87)
        (d_dir / "AcqData" / "Devices.xml").write_text(
            '<?xml version="1.0"?><Devices>'
            "<Device DeviceID=\"1\"><Name>SingleQuadrupole</Name>"
            "<ModelNumber>M1000</ModelNumber><SerialNumber>SN0000000</SerialNumber>"
            "<FirmwareVersion>1.2.3</FirmwareVersion></Device>"
            "</Devices>",
            encoding="utf-8",
        )
        return d_dir

    def test_probe_summary_counts_devices_and_full_expands_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = self._devices(root)

            summary = MsService().probe(d_dir, output_dir=root / "out")
            full = MsService().probe(
                d_dir, output_dir=root / "out", metadata_depth="full"
            )

        # summary：设备清单不收，只报数量；来源改记到 devicesCount 上。
        self.assertNotIn("devices", summary["acquisition"])
        self.assertEqual(summary["acquisition"]["devicesCount"], 1)
        self.assertNotIn("sampleFields", summary)
        self.assertGreater(summary["sampleFieldCount"], 0)
        # full：设备清单与全部样品字段都展开。
        self.assertEqual(full["acquisition"]["devices"][0]["name"], "SingleQuadrupole")
        self.assertEqual(
            full["acquisition"]["instrumentSerial"], "SN0000000"
        )
        self.assertIn("Sample Name", full["sampleFields"])

    def test_probe_summary_keeps_only_the_method_headlines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = self._devices(root)

            summary = MsService().probe(d_dir, output_dir=root / "out")
            full = MsService().probe(
                d_dir, output_dir=root / "out", metadata_depth="full"
            )

        # summary：只有状态、目录、几项要点与文件数；整张梯度表与哈希不进摘要。
        self.assertEqual(summary["method"]["status"], "parsed")
        self.assertNotIn("lc", summary["method"])
        self.assertNotIn("provenance", summary["method"])
        self.assertEqual(summary["method"]["summary"]["flowMlPerMin"], 0.4)
        self.assertEqual(summary["method"]["summary"]["leftTempC"], 30.0)
        self.assertEqual(
            summary["method"]["summary"]["gradientInitial"], {"A": 85.0, "B": 15.0}
        )
        # 三个模块 XML + AcqMethod.xml。
        self.assertEqual(summary["method"]["files"], 4)
        self.assertEqual(summary["method"]["msStatus"], "parsed")
        # full：整块方法参数与每个方法文件的哈希都在。
        self.assertEqual(full["method"]["lc"]["pump"]["flowMlPerMin"], 0.4)
        self.assertIn("BinPump_1.xml", full["method"]["provenance"])

    def test_identical_source_file_locations_collapse_to_one_key(self) -> None:
        # 真实 .d 的 8 条 sourceFile 全指向同一个 AcqData/：逐条抄一遍既占预算、
        # 又把本机绝对路径重复八次。
        result = {
            "acquisition": {
                "sourceFiles": [
                    {"id": "A", "name": "Contents.xml", "location": "file:///C:/data/AcqData"},
                    {"id": "B", "name": "MSScan.bin", "location": "file:///C:/data/AcqData"},
                ]
            }
        }

        acquisition = _finish_acquisition(result, "full")["acquisition"]

        self.assertEqual(acquisition["sourceFilesLocation"], "file:///C:/data/AcqData")
        self.assertNotIn("location", acquisition["sourceFiles"][0])
        self.assertEqual(acquisition["sourceFiles"][1]["name"], "MSScan.bin")

    def test_differing_source_file_locations_are_not_collapsed(self) -> None:
        # 位置不一致说明它们真的在不同目录：合并会丢掉"哪个文件在哪"。
        result = {
            "acquisition": {
                "sourceFiles": [
                    {"name": "a", "location": "file:///A"},
                    {"name": "b", "location": "file:///B"},
                ]
            }
        }

        acquisition = _finish_acquisition(result, "full")["acquisition"]

        self.assertNotIn("sourceFilesLocation", acquisition)
        self.assertEqual(acquisition["sourceFiles"][1]["location"], "file:///B")

    def test_probe_summary_carries_polarity_and_collision_energy(self) -> None:
        # T1 的六个字段里，极性/碰撞能来自方法报告的扫描段——摘要也要能拿到。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = self._devices(root)
            summary = MsService().probe(d_dir, output_dir=root / "out")

        method_summary = summary["method"]["summary"]
        self.assertEqual(method_summary["polarity"], "Positive")
        self.assertEqual(method_summary["collisionEnergyV"], 0.0)

    def test_probe_summary_reports_the_msms_collision_energy_of_an_automs2_method(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, acqmethod_body=acqmethod_xml(SCIC_AUTO_MS2))
            summary = MsService().probe(d_dir, output_dir=root / "out")

        method_summary = summary["method"]["summary"]
        # AutoMS2 的扫描段没有 CE 那一行，碰撞能在 MS/MS 侧。
        self.assertEqual(method_summary["msmsCollisionEnergyV"], 10.0)
        self.assertNotIn("collisionEnergyV", method_summary)

    def test_the_summary_drops_a_value_the_segments_disagree_on(self) -> None:
        # 摘要只能给一个值；多个扫描段说法不一致时宁可不说，也不"取第一个"。
        from ms_reader.service import _method_view

        method = {
            "status": "parsed",
            "ms": {
                "experiments": [
                    {"polarity": "Positive", "collisionEnergyV": 0.0},
                    {"polarity": "Negative", "collisionEnergyV": 20.0},
                ]
            },
        }

        summary = _method_view(method, "summary").get("summary", {})

        self.assertNotIn("polarity", summary)
        self.assertNotIn("collisionEnergyV", summary)

    def test_probe_summary_carries_the_scan_range_and_rate(self) -> None:
        # 扫描范围决定"这份数据能看见什么"（20–150 与 50–1000 是两批数据），
        # 所以它必须在默认摘要里，而不是只在 full 里。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = self._devices(root)
            summary = MsService().probe(d_dir, output_dir=root / "out")

        method_summary = summary["method"]["summary"]
        self.assertEqual(method_summary["scanRangeMz"], [100.0, 1000.0])
        self.assertEqual(method_summary["scanRateHz"], 1.0)
        self.assertNotIn("scanRangeMzBySegment", method_summary)

    def test_the_summary_lists_every_segment_when_the_scan_ranges_disagree(self) -> None:
        # 摘要只能给一个值；两段扫的范围不同就逐段列出，不"取第一个"。
        from ms_reader.service import _method_view

        method = {
            "status": "parsed",
            "ms": {
                "experiments": [
                    {
                        "timeSegment": 1,
                        "scan": {"rangeMz": [20.0, 150.0], "scanRateHz": 1.0},
                    },
                    {
                        "timeSegment": 2,
                        "scan": {"rangeMz": [50.0, 1000.0], "scanRateHz": 2.0},
                    },
                ]
            },
        }

        summary = _method_view(method, "summary").get("summary", {})

        self.assertNotIn("scanRangeMz", summary)
        self.assertNotIn("scanRateHz", summary)
        self.assertEqual(
            summary["scanRangeMzBySegment"],
            [
                {"timeSegment": 1, "rangeMz": [20.0, 150.0], "scanRateHz": 1.0},
                {"timeSegment": 2, "rangeMz": [50.0, 1000.0], "scanRateHz": 2.0},
            ],
        )

    def test_the_summary_says_nothing_when_the_method_declares_no_scan_range(self) -> None:
        # 没有扫描段就是没有：不填 0，也不编一个范围。
        from ms_reader.service import _method_view

        summary = _method_view(
            {"status": "parsed", "ms": {"experiments": [{"timeSegment": 1}]}}, "summary"
        ).get("summary", {})

        self.assertNotIn("scanRangeMz", summary)
        self.assertNotIn("scanRateHz", summary)
        self.assertNotIn("scanRangeMzBySegment", summary)

    def test_probe_reports_the_mz_range_from_the_scan_windows(self) -> None:
        # mzML 的扫描范围只在每张谱的 scanWindow 里；这里的并集来自建索引那一遍，
        # 所以不抽样，多时间段也不会漏掉后一段。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = make_mzml(
                root / "windows.mzML",
                spectra=[
                    {"rt": 1.0, "peaks": [(100.0, 10.0)], "scan_window": (50.0, 600.0)},
                    {"rt": 2.0, "peaks": [(200.0, 20.0)], "scan_window": (100.0, 1000.0)},
                ],
            )
            service = MsService()
            try:
                summary = service.probe(path, output_dir=root / "out")
            finally:
                # Windows：句柄不关，临时目录里的 mzML 就删不掉。
                service.close()

        self.assertEqual(summary["mzRange"], [50.0, 1000.0])

    def test_a_zero_window_is_not_an_mz_range(self) -> None:
        # 实测安捷伦的 mzML 把首谱与空谱的窗口写成 0–0：那是"这里没有窗口"，
        # 照数值取 min 会把整份数据的范围一路压到 0，而那是个看起来很正常的数。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = make_mzml(
                root / "zero.mzML",
                spectra=[
                    {"rt": 1.0, "peaks": [], "scan_window": (0.0, 0.0)},
                    {"rt": 2.0, "peaks": [(200.0, 20.0)], "scan_window": (100.0, 1000.0)},
                ],
            )
            service = MsService()
            try:
                summary = service.probe(path, output_dir=root / "out")
            finally:
                service.close()

        self.assertEqual(summary["mzRange"], [100.0, 1000.0])

    def test_a_file_without_scan_windows_reports_no_mz_range(self) -> None:
        # 文件没写窗口就整键不出现——填 0 会被读成"扫的是 0–0"。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = make_mzml(root / "plain.mzML", spectra=[(1.0, 100.0, 10.0)])
            service = MsService()
            try:
                summary = service.probe(path, output_dir=root / "out")
            finally:
                service.close()

        self.assertNotIn("mzRange", summary)

    def test_full_acquisition_appends_the_method_files(self) -> None:
        # 方法文件不在 mzML/msaccess 的 sourceFiles 里：审计要能在源文件账上看到它们。
        from ms_reader.service import _finish_acquisition

        method = {
            "status": "parsed",
            "provenance": {
                "AcqMethod.xml": {},
                "BinPump_1.xml": {},
                "TCC_1.xml": {},
            },
        }
        result = {
            "method": method,
            "acquisition": {
                "sourceFiles": [{"id": "AcqMethod.xml", "name": "AcqMethod.xml"}],
            },
        }

        out = _finish_acquisition(result, "full")
        files = out["acquisition"]["sourceFiles"]

        # msaccess 已经列过的 AcqMethod.xml 不重复；其余按来源标出来。
        self.assertEqual([item["name"] for item in files].count("AcqMethod.xml"), 1)
        appended = [item for item in files if item.get("source") == "method-dir"]
        self.assertEqual(
            [item["name"] for item in appended], ["BinPump_1.xml", "TCC_1.xml"]
        )

    def test_the_summary_counts_method_files_separately(self) -> None:
        # 厂商声明的 sourceFiles 与插件从方法目录读到的文件来源不同，不能混成一个计数。
        from ms_reader.service import _finish_acquisition

        method = {
            "status": "parsed",
            "provenance": {"BinPump_1.xml": {}, "TCC_1.xml": {}},
        }

        out = _finish_acquisition(
            {"method": method, "acquisition": {"sourceFiles": []}}, "summary"
        )

        self.assertEqual(out["acquisition"]["methodFileCount"], 2)
        self.assertNotIn("sourceFiles", out["acquisition"])

    def test_convert_writes_a_method_snapshot_next_to_the_mzml(self) -> None:
        # mzML 不携带方法：只归档 mzML 会把梯度/柱温丢掉，快照与 mzML 同名落盘。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root)
            out = root / "out"
            out.mkdir()
            mzml = out / "sample.mzML"
            mzml.write_bytes(b"<mzML/>")

            def fake_convert(source: object, output_dir: object, **kwargs: object) -> dict:
                return {"status": "converted", "mzmlPath": str(mzml), "warnings": []}

            with patch("ms_reader.service.convert_to_mzml", fake_convert):
                result = MsService().convert(d_dir, output_dir=out)

            snapshot = Path(result["methodJsonPath"])
            self.assertEqual(snapshot.name, "sample.method.json")
            payload = json.loads(snapshot.read_text(encoding="utf-8"))
            self.assertEqual(payload["method"]["status"], "parsed")
            self.assertIn("BinPump_1.xml", payload["method"]["provenance"])
            self.assertIn("source", payload)

    def test_probe_levels_on_mzml_reports_per_level_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = make_mzml(
                root / "sample.mzML",
                spectra=[
                    {"rt": 1.0, "ms_level": 1, "peaks": [(100.0, 10.0)]},
                    {"rt": 2.0, "ms_level": 2, "peaks": [(94.0, 5.0)], "precursor": {"mz": 136.0}},
                    {"rt": 3.0, "ms_level": 2, "peaks": [(94.0, 6.0)], "precursor": {"mz": 136.0}},
                ],
            )
            service = MsService()
            try:
                result = service.probe(path, levels=True)
            finally:
                service.close()

        self.assertEqual(result["spectrumCounts"], {"ms1": 1, "ms2": 2, "total": 3})


class TicServiceTests(unittest.TestCase):
    def test_tic_writes_a_csv_and_summarizes_the_apex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "fake.mzML"
            mzml.write_bytes(b"x")
            handle = make_handle(mzml, (1.0, 2.0, 3.0), (10.0, 99.0, 50.0))
            service = MsService(cache=FakeCache(handle))

            result = service.tic(mzml, output_dir=root / "out", top_n=2)

            self.assertEqual(result["pointCount"], 3)
            self.assertAlmostEqual(result["apexRetentionTimeMin"], 2.0)
            self.assertAlmostEqual(result["maxIntensity"], 99.0)
            header, rows = read_csv(result["csvPath"])
            self.assertEqual(header, ["retentionTimeMin", "intensity"])
            self.assertEqual(len(rows), 3)

    def test_tic_comparison_reports_both_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "fake.mzML"
            mzml.write_bytes(b"x")
            handle = make_handle(mzml, (1.0, 2.0), (10.0, 20.0))

            def fake_read(_handle, index):
                return np.array([100.0]), np.array([1000.0]), 1, None, None

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
                result = MsService(cache=FakeCache(handle)).tic(mzml, output_dir=root / "out")

        comparison = result["ticComparison"]
        self.assertIn("chromatogram", comparison)
        self.assertIn("spectra", comparison)
        # chromatogram 峰值 20，逐谱求和峰值 1000 → 比值 50。
        self.assertAlmostEqual(comparison["ratio"], 50.0)

    def test_bad_source_kind_is_rejected(self) -> None:
        with self.assertRaises(MsError) as caught:
            MsService().tic("x.mzML", source_kind="pressure")

        self.assertEqual(caught.exception.code, "BAD_TIC_SOURCE")


class SpectrumServiceTests(unittest.TestCase):
    def _service(self, root: Path, peak_count: int, scan_count: int = 2) -> tuple[MsService, Path]:
        mzml = root / "fake.mzML"
        mzml.write_bytes(b"x")
        handle = make_handle(
            mzml,
            tuple(1.0 + 0.01 * i for i in range(scan_count)),
            tuple(1.0 for _ in range(scan_count)),
        )
        return MsService(cache=FakeCache(handle)), mzml

    def test_large_spectrum_is_csv_only_with_an_omission_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root, 0)
            mz = np.arange(6000, dtype=float) + 100.0
            intensity = np.ones(6000)

            with patch(
                "ms_reader.mzml_reader.read_spectrum_by_index",
                return_value=(mz, intensity, 1, None, None),
            ):
                result = service.spectrum(
                    mzml, retention_time=1.0, output_dir=root / "out", top_n=5
                )

            self.assertEqual(result["peakCount"], 6000)
            self.assertNotIn("allPeaks", result)
            self.assertEqual(result["omittedPeaks"], 5995)
            self.assertEqual(len(result["topPeaks"]), 5)
            header, rows = read_csv(result["csvPath"])
            self.assertEqual(len(rows), 6000)
            self.assertEqual(header, ["mz", "intensity"])

    def test_small_spectrum_is_inlined_when_under_the_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root, 0)
            mz = np.array([100.0, 200.0, 300.0])
            intensity = np.array([1.0, 3.0, 2.0])

            with patch(
                "ms_reader.mzml_reader.read_spectrum_by_index",
                return_value=(mz, intensity, 1, None, None),
            ):
                result = service.spectrum(
                    mzml, retention_time=1.0, output_dir=root / "out", max_inline_peaks=10
                )

        self.assertIn("allPeaks", result)
        self.assertEqual(len(result["allPeaks"]), 3)
        self.assertNotIn("omittedPeaks", result)

    def test_spectrum_records_applied_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root, 0)
            mz = np.array([100.0, 200.0])
            intensity = np.array([1.0, 2.0])

            with patch(
                "ms_reader.mzml_reader.read_spectrum_by_index",
                return_value=(mz, intensity, 1, None, None),
            ):
                result = service.spectrum(
                    mzml,
                    retention_time=1.0,
                    output_dir=root / "out",
                    mz_min=150.0,
                    normalize=True,
                    mode="apex",
                    window_min=0.02,
                )

        self.assertEqual(result["filters"]["mzMin"], 150.0)
        self.assertTrue(result["filters"]["normalize"])
        self.assertTrue(result["normalized"])
        self.assertEqual(result["peakCount"], 1)
        self.assertEqual(result["merge"]["method"], "sum")


class ScansServiceTests(unittest.TestCase):
    def test_records_are_subsampled_but_the_csv_keeps_them_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "fake.mzML"
            mzml.write_bytes(b"x")
            handle = make_handle(mzml, tuple(1.0 + 0.01 * i for i in range(50)), (1.0,) * 50)
            service = MsService(cache=FakeCache(handle))

            def fake_read(_handle, index):
                return np.array([100.0, 200.0]), np.array([1.0, 2.0]), 1, None, None

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
                result = service.scans(
                    mzml, output_dir=root / "out", max_records_inline=10
                )

            self.assertEqual(result["sampledScans"], 50)
            self.assertLessEqual(len(result["records"]), 10)
            self.assertGreater(result["recordsOmitted"], 0)
            _, rows = read_csv(result["csvPath"])
            self.assertEqual(len(rows), 50)

    def test_inline_cap_holds_when_the_count_is_not_a_multiple_of_it(self) -> None:
        # 回归：60 条记录配 50 条上限时，若步长用整除会得到 1，一条都裁不掉。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "fake.mzML"
            mzml.write_bytes(b"x")
            handle = make_handle(mzml, tuple(1.0 + 0.01 * i for i in range(60)), (1.0,) * 60)
            service = MsService(cache=FakeCache(handle))

            def fake_read(_handle, index):
                return np.array([100.0]), np.array([1.0]), 1, None, None

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
                result = service.scans(mzml, output_dir=root / "out", max_records_inline=50)

            self.assertLessEqual(len(result["records"]), 50)
            self.assertGreater(result["recordsOmitted"], 0)
            self.assertEqual(
                len(result["records"]) + result["recordsOmitted"], result["sampledScans"]
            )
            _, rows = read_csv(result["csvPath"])
            self.assertEqual(len(rows), 60)

    def test_conversion_warnings_reach_the_scans_result(self) -> None:
        # C7-a：同一个转换结果换个工具读，不该少几条警告——`ms_tic` /
        # `ms_spectrum` / `ms_eic` 都会把转换的 warnings 并进返回，`ms_scans` 原先漏了。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "fake.mzML"
            mzml.write_bytes(b"x")
            handle = make_handle(mzml, (1.0, 1.1), (1.0, 2.0))
            service = MsService(cache=FakeCache(handle))
            conversion = {"status": "converted", "warnings": ["[合成] 转换告警"]}

            with patch.object(
                MsService, "_resolve_mzml", return_value=(mzml, conversion)
            ):
                with patch(
                    "ms_reader.mzml_reader.read_spectrum_by_index",
                    side_effect=lambda _handle, _index: (
                        np.array([100.0]),
                        np.array([1.0]),
                        1,
                        None,
                        None,
                    ),
                ):
                    result = service.scans(mzml, output_dir=root / "out")

            self.assertIn("[合成] 转换告警", result["warnings"])

    def test_a_conversion_warning_already_on_the_handle_is_not_repeated(self) -> None:
        # 两处出现同一句话时只留一条：重复会让调用方以为遇到了两次问题。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "fake.mzML"
            mzml.write_bytes(b"x")
            handle = make_handle(mzml, (1.0,), (1.0,))
            handle.warnings.append("同一句话")
            service = MsService(cache=FakeCache(handle))
            conversion = {"status": "converted", "warnings": ["同一句话"]}

            with patch.object(
                MsService, "_resolve_mzml", return_value=(mzml, conversion)
            ):
                with patch(
                    "ms_reader.mzml_reader.read_spectrum_by_index",
                    side_effect=lambda _handle, _index: (
                        np.array([100.0]),
                        np.array([1.0]),
                        1,
                        None,
                        None,
                    ),
                ):
                    result = service.scans(mzml, output_dir=root / "out")

            self.assertEqual(result["warnings"].count("同一句话"), 1)

    def test_a_passthrough_input_adds_no_conversion_warning(self) -> None:
        # 负例：输入本身就是 mzML（`input-is-mzml`，转换结果里没有 warnings 键），
        # 这条改动不该让它多出任何东西。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "fake.mzML"
            mzml.write_bytes(b"x")
            handle = make_handle(mzml, (1.0,), (1.0,))
            service = MsService(cache=FakeCache(handle))

            with patch(
                "ms_reader.mzml_reader.read_spectrum_by_index",
                side_effect=lambda _handle, _index: (
                    np.array([100.0]),
                    np.array([1.0]),
                    1,
                    None,
                    None,
                ),
            ):
                result = service.scans(mzml, output_dir=root / "out")

            self.assertEqual(result["warnings"], [])


class DerivedCsvIdentityTests(unittest.TestCase):
    """派生 CSV 的身份：不同查询不能覆盖同一个文件（P0-2）。"""

    def _service(
        self, root: Path, *, name: str = "fake.mzML", sub: str = ""
    ) -> tuple[MsService, Path]:
        mzml = (root / sub / name) if sub else (root / name)
        mzml.parent.mkdir(parents=True, exist_ok=True)
        mzml.write_bytes(b"x")
        handle = make_handle(mzml, (1.0, 1.01, 1.02), (10.0, 99.0, 50.0))
        return MsService(cache=FakeCache(handle)), mzml

    @staticmethod
    def _peaks(mz: tuple[float, ...], intensity: tuple[float, ...]):
        return np.asarray(mz), np.asarray(intensity), 1, None, None

    def test_two_modes_at_one_rt_write_two_files(self) -> None:
        # 实测过的原始缺陷：apex / nearest / 筛空 三次调用返回同一个 csvPath，
        # 于是"上一次汇报出去的路径"会读到另一次查询的结果。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root)
            peaks = self._peaks((100.0, 200.0), (1.0, 2.0))

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", return_value=peaks):
                apex = service.spectrum(
                    mzml, retention_time=1.0, mode="apex", output_dir=root / "out"
                )
                nearest = service.spectrum(
                    mzml, retention_time=1.0, mode="nearest", output_dir=root / "out"
                )

            self.assertNotEqual(apex["csvPath"], nearest["csvPath"])
            self.assertTrue(Path(apex["csvPath"]).is_file())
            self.assertTrue(Path(nearest["csvPath"]).is_file())

    def test_the_same_query_twice_keeps_one_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root)
            peaks = self._peaks((100.0,), (1.0,))

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", return_value=peaks):
                first = service.spectrum(mzml, retention_time=1.0, output_dir=root / "out")
                second = service.spectrum(mzml, retention_time=1.0, output_dir=root / "out")

            self.assertEqual(first["csvPath"], second["csvPath"])
            self.assertEqual(
                len(list(Path(first["csvPath"]).parent.glob("spectrum_*.csv"))), 1
            )

    def test_an_integer_and_a_float_bound_share_one_csv(self) -> None:
        # JSON 把 100 解析成 int、100.0 解析成 float；两者是同一个查询。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root)
            peaks = self._peaks((100.0, 200.0), (1.0, 2.0))

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", return_value=peaks):
                as_int = service.spectrum(
                    mzml, retention_time=1.0, mz_min=100, output_dir=root / "out"
                )
                as_float = service.spectrum(
                    mzml, retention_time=1.0, mz_min=100.0, output_dir=root / "out"
                )

            self.assertEqual(as_int["csvPath"], as_float["csvPath"])

    def test_same_basename_in_two_dirs_gets_two_csv_dirs(self) -> None:
        # 实测过的原始缺陷：两份不同的 mzML 同名 → 共用派生目录 →
        # 一份质心化的 scans.csv 被另一份 profile 版覆盖。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service_a, mzml_a = self._service(root, sub="a")
            service_b, mzml_b = self._service(root, sub="b")
            peaks = self._peaks((100.0,), (1.0,))

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", return_value=peaks):
                first = service_a.spectrum(
                    mzml_a, retention_time=1.0, output_dir=root / "out"
                )
                second = service_b.spectrum(
                    mzml_b, retention_time=1.0, output_dir=root / "out"
                )

            self.assertEqual(mzml_a.name, mzml_b.name)
            self.assertNotEqual(
                Path(first["csvPath"]).parent, Path(second["csvPath"]).parent
            )


    def test_two_tic_windows_write_two_files(self) -> None:
        # 同一类缺陷在 TIC 上也存在：原命名是固定的 tic_{来源}.csv，m/z 窗口不在里面，
        # 于是不同窗口的两条 TIC 曲线互相覆盖。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root)
            peaks = self._peaks((100.0,), (1000.0,))

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", return_value=peaks):
                full = service.tic(mzml, output_dir=root / "out", source_kind="spectra")
                windowed = service.tic(
                    mzml,
                    output_dir=root / "out",
                    source_kind="spectra",
                    mz_min=1000.0,
                    mz_max=2000.0,
                )

            self.assertNotEqual(full["csvPath"], windowed["csvPath"])
            self.assertTrue(Path(full["csvPath"]).is_file())
            self.assertTrue(Path(windowed["csvPath"]).is_file())

    def test_two_strides_write_two_files(self) -> None:
        # 扫描表同理：原命名是固定的 scans.csv，stride 不在里面。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml = self._service(root)
            peaks = self._peaks((100.0,), (1.0,))

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", return_value=peaks):
                every = service.scans(mzml, output_dir=root / "out", stride=1)
                half = service.scans(mzml, output_dir=root / "out", stride=2)

            self.assertNotEqual(every["csvPath"], half["csvPath"])
            _, every_rows = read_csv(every["csvPath"])
            _, half_rows = read_csv(half["csvPath"])
            self.assertEqual(len(every_rows), 3)
            self.assertEqual(len(half_rows), 2)


class EicCsvTests(unittest.TestCase):
    def test_header_is_the_fixed_nine_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_eic_csv(
                Path(tmp) / "eic.csv",
                [("mz100.05", 100.05, 1, 100.04899, 100.05101, 1.1, 45678.0, 2, 12)],
            )
            header, rows = read_csv(path)

        self.assertEqual(
            header,
            [
                "label",
                "mzCenter",
                "msLevel",
                "windowLow",
                "windowHigh",
                "retentionTimeMin",
                "intensity",
                "windowPeakCount",
                "scanPeakCount",
            ],
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # 逐列格式：m/z 定点 5 位、强度有效数字、RT 6 位、计数与级数是整数。
        self.assertEqual(row[0], "mz100.05")
        self.assertEqual(row[1], "100.05000")
        self.assertEqual(row[3], "100.04899")
        self.assertEqual(row[5], "1.100000")
        self.assertEqual(row[6], "45678")
        self.assertEqual(row[7], "2")
        self.assertEqual(row[8], "12")

    def test_the_two_kinds_of_zero_survive_the_round_trip(self) -> None:
        # 0 在两条列上含义不同，落盘后必须仍能分辨：未测（scanPeakCount=0）
        # 与"测了但窗口内没有峰"（windowPeakCount=0 且 scanPeakCount>0）。
        with tempfile.TemporaryDirectory() as tmp:
            path = write_eic_csv(
                Path(tmp) / "eic.csv",
                [
                    ("mz100.05", 100.05, 1, 100.04899, 100.05101, 1.0, 0.0, 0, 0),
                    ("mz100.05", 100.05, 1, 100.04899, 100.05101, 1.1, 0.0, 0, 5),
                ],
            )
            _, rows = read_csv(path)

        self.assertEqual((rows[0][7], rows[0][8]), ("0", "0"))  # 未测
        self.assertEqual((rows[1][7], rows[1][8]), ("0", "5"))  # 测了，窗口内没有峰


class EicServiceTests(unittest.TestCase):
    #: 四张 MS1 谱：窗口内 1 个峰 / 2 个峰 / 有峰但不在窗口内 / 空谱。
    SPECTRA = [
        [(100.0, 10.0)],
        [(100.0, 20.0), (100.005, 5.0)],
        [(101.0, 7.0)],
        [],
    ]

    def _service(self, root: Path, spectra: list | None = None, levels: tuple[int, ...] | None = None):
        rows = self.SPECTRA if spectra is None else spectra
        mzml = root / "fake.mzML"
        mzml.write_bytes(b"x")
        handle = make_handle(
            mzml,
            tuple(0.1 * index for index in range(len(rows))),
            tuple(1.0 for _ in rows),
        )
        if levels is not None:
            handle.ms_levels = np.asarray(levels, dtype=int)
        return MsService(cache=FakeCache(handle)), mzml, handle

    def _patch(self, spectra: list | None = None):
        rows = self.SPECTRA if spectra is None else spectra

        def fake_read(_handle, index):
            peaks = rows[int(index)]
            if not peaks:
                empty = np.asarray([], dtype=float)
                return empty, empty, 1, None, None
            return (
                np.asarray([peak[0] for peak in peaks], dtype=float),
                np.asarray([peak[1] for peak in peaks], dtype=float),
                1,
                None,
                None,
            )

        return patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read)

    def test_writes_a_self_describing_csv_and_a_query_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml, handle = self._service(root)

            with self._patch():
                result = service.eic(
                    mzml, mz=100.0, tol_da=0.01, label="ion a", output_dir=root / "out"
                )

            header, rows = read_csv(str(result["csvPath"]))
            self.assertEqual(header[0], "label")
            self.assertEqual(rows[0][0], "ion a")
            self.assertEqual(len(rows), 4)

            # 文件名 = 可读前缀 + 查询签名（签名仍在，所以不会撞名）。
            self.assertRegex(Path(str(result["csvPath"])).name, r"^eic_ion a_[0-9a-f]{8}\.csv$")

            sidecar = json.loads(Path(str(result["csvQueryPath"])).read_text(encoding="utf-8"))
            self.assertEqual(sidecar["tool"], "ms_eic")
            self.assertEqual(sidecar["query"]["label"], "ion a")
            self.assertEqual(sidecar["query"]["toleranceSource"], "explicit-tolDa")
            self.assertEqual(sidecar["rtAxisDigest"], result["rtAxisDigest"])
            self.assertIn("rtAxisDigestRecipe", sidecar)
            self.assertEqual(sidecar["mzml"]["path"], str(mzml.resolve()))
            # 记的是**建索引时**记录的指纹（句柄上的 mtime/size），不是此刻再 stat 一次：
            # sidecar 要描述的是"它读的那一份"，文件在索引之后被改写时两者会不同。
            self.assertEqual(sidecar["mzml"]["sizeBytes"], handle.source_size)

            # 曲线数组不进回传：只有摘要与路径。
            for key in ("retentionTimes", "intensity", "windowPeakCount", "scanPeakCount"):
                self.assertNotIn(key, result)

            # 拿 CSV 的第一列就能复算轴摘要——这是"两条曲线能不能逐点比较"的可独立核对的判据。
            self.assertEqual(
                rt_axis_digest(
                    sidecar["query"]["readMsLevel"],
                    sidecar["query"]["stride"],
                    [row[5] for row in rows],
                ),
                sidecar["rtAxisDigest"],
            )

    def test_the_label_takes_part_in_the_signature(self) -> None:
        # 只改 label 也必须换文件：label 写进 CSV 第 1 列，属于"决定内容"的参数。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml, _handle = self._service(root)

            with self._patch():
                first = service.eic(mzml, mz=100.0, tol_da=0.01, label="a", output_dir=root / "out")
                second = service.eic(mzml, mz=100.0, tol_da=0.01, label="b", output_dir=root / "out")
                again = service.eic(mzml, mz=100.0, tol_da=0.01, label="a", output_dir=root / "out")

            self.assertNotEqual(first["csvPath"], second["csvPath"])
            self.assertEqual(first["csvPath"], again["csvPath"])  # 同查询幂等
            self.assertTrue(Path(str(first["csvPath"])).is_file())

    def test_without_csv_nothing_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml, _handle = self._service(root)

            with self._patch():
                result = service.eic(
                    mzml, mz=100.0, tol_da=0.01, output_dir=root / "out", write_csv=False
                )

            self.assertNotIn("csvPath", result)
            self.assertNotIn("csvQueryPath", result)
            self.assertEqual(result["pointCount"], 4)

    def test_a_mixed_level_file_is_refused_through_the_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml, _handle = self._service(root, levels=(1, 2, 2, 2))

            with self._patch(), self.assertRaises(MsError) as caught:
                service.eic(mzml, mz=100.0, tol_da=0.01, output_dir=root / "out")

            self.assertEqual(caught.exception.code, "MSLEVEL_AMBIGUOUS")

    def test_handle_warnings_are_carried_into_the_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service, mzml, handle = self._service(root)
            handle.warnings.append("句柄自己的告警")

            with self._patch():
                result = service.eic(mzml, mz=100.0, tol_da=0.01, output_dir=root / "out")

            self.assertIn("句柄自己的告警", result["warnings"])


if __name__ == "__main__":
    unittest.main()
