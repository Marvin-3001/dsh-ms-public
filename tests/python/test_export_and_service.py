"""CSV 落盘、路径约定，以及 service 层组合行为的回归测试。"""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import _bootstrap  # noqa: F401
from _fixtures import make_fake_d

from ms_reader.errors import MsError
from ms_reader.export import write_scans_csv, write_spectrum_csv, write_tic_csv
from ms_reader.mzml_reader import MzmlHandle
from ms_reader.paths import default_output_dir, derived_dir, resolve_output_dir, safe_name
from ms_reader.service import MsService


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

        self.assertEqual(header, ["scanIndex", "retentionTimeMin", "msLevel", "peakCount", "tic"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][3], "0")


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
            first = root / "run-a" / "2000-01-01" / "sample.d"
            second = root / "run-b" / "2000-01-01" / "sample.d"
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
                return np.array([100.0]), np.array([1000.0]), 1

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
                return_value=(mz, intensity, 1),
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
                return_value=(mz, intensity, 1),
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
                return_value=(mz, intensity, 1),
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
                return np.array([100.0, 200.0]), np.array([1.0, 2.0]), 1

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
                return np.array([100.0]), np.array([1.0]), 1

            with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
                result = service.scans(mzml, output_dir=root / "out", max_records_inline=50)

            self.assertLessEqual(len(result["records"]), 50)
            self.assertGreater(result["recordsOmitted"], 0)
            self.assertEqual(
                len(result["records"]) + result["recordsOmitted"], result["sampledScans"]
            )
            _, rows = read_csv(result["csvPath"])
            self.assertEqual(len(rows), 60)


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
        return np.asarray(mz), np.asarray(intensity), 1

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


if __name__ == "__main__":
    unittest.main()
