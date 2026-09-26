"""msconvert 包装层的回归测试：过滤器校验、输出命名、静默失败防护。"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401
from _fixtures import make_fake_d

from ms_reader.converter import (
    build_filter_args,
    convert_d_to_mzml,
    convert_to_mzml,
    ensure_mzml,
    find_msconvert,
    mzml_output_path,
)
from ms_reader.errors import MsError


class BuildFilterArgsTests(unittest.TestCase):
    def test_default_filters_pick_vendor_peaks(self) -> None:
        args = build_filter_args()

        self.assertEqual(
            args,
            [
                "--filter",
                "peakPicking vendor msLevel=1-",
                "--filter",
                "zeroSamples removeExtra",
            ],
        )

    def test_ms_level_defaults_to_every_level_and_can_be_narrowed(self) -> None:
        # msconvert 的 msLevel 是 int_set，而 "1-" 是 ProteoWizard 自己用来表示
        # 「所有水平」的写法（mzShift 的默认值就写作 (1-)），不是「只做 MS1」。
        # 所以默认不限制任何水平，需要时再收窄。
        self.assertIn("peakPicking vendor msLevel=1-", build_filter_args())
        self.assertIn("peakPicking vendor msLevel=2", build_filter_args(ms_level="2"))
        self.assertIn("peakPicking vendor msLevel=2-", build_filter_args(ms_level="2-"))

    def test_threshold_requires_an_explicit_orientation(self) -> None:
        args = build_filter_args(
            threshold_mode="absolute",
            threshold_value=500,
            threshold_orientation="most-intense",
        )

        self.assertIn("threshold absolute 500 most-intense", args)

    def test_bad_orientation_is_rejected_before_msconvert_runs(self) -> None:
        # 实测：msconvert 收到无法识别的 orientation 会以退出码 0 静默不产出文件，
        # 所以这一项必须在调用前挡住。
        with self.assertRaises(MsError) as caught:
            build_filter_args(threshold_mode="absolute", threshold_value=1, threshold_orientation="biggest")

        self.assertEqual(caught.exception.code, "BAD_FILTER")
        self.assertIn("静默", caught.exception.message)

    def test_threshold_mode_without_value_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            build_filter_args(threshold_mode="absolute")

    def test_threshold_value_without_mode_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            build_filter_args(threshold_value=10)

    def test_unknown_peak_picking_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            build_filter_args(peak_picking="magic")


class FindMsconvertTests(unittest.TestCase):
    def test_explicit_missing_path_is_reported(self) -> None:
        with self.assertRaises(MsError) as caught:
            find_msconvert("Z:/definitely/not/msconvert.exe")

        self.assertEqual(caught.exception.code, "MSCONVERT_NOT_FOUND")

    def test_explicit_existing_path_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "msconvert.exe"
            fake.write_bytes(b"stub")

            self.assertEqual(find_msconvert(fake), fake.resolve())


class OutputNamingTests(unittest.TestCase):
    def test_name_includes_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "2000-01-01" / "sample.d"
            source.mkdir(parents=True)

            target = mzml_output_path(source, root / "out")

        self.assertEqual(target.name, "sample.mzML")

    def test_existing_foreign_mzml_does_not_get_overwritten(self) -> None:
        # 只有「上一级目录名 + 文件名」都相同时才会真的撞名，所以这里用两个
        # 同名父目录来构造冲突。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            out.mkdir()
            first = root / "run-a" / "2000-01-01" / "sample.d"
            second = root / "run-b" / "2000-01-01" / "sample.d"
            first.mkdir(parents=True)
            second.mkdir(parents=True)

            target_first = mzml_output_path(first, out)
            target_first.parent.mkdir(parents=True, exist_ok=True)
            target_first.write_bytes(b"mzml")
            sidecar = target_first.with_suffix(".mzML.source.json")
            sidecar.write_text(
                json.dumps({"source": {"path": str(first.resolve()), "mtime": first.stat().st_mtime}}),
                encoding="utf-8",
            )

            target_second = mzml_output_path(second, out)

        self.assertNotEqual(target_first, target_second)
        self.assertEqual(target_first.name, "sample.mzML")
        self.assertTrue(target_second.name.startswith("sample_"), target_second.name)

    def test_same_source_keeps_its_plain_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            out.mkdir()
            source = root / "2000-01-01" / "sample.d"
            source.mkdir(parents=True)

            target = mzml_output_path(source, out)
            target.write_bytes(b"mzml")
            sidecar = target.with_suffix(".mzML.source.json")
            sidecar.write_text(
                json.dumps({"source": {"path": str(source.resolve()), "mtime": source.stat().st_mtime}}),
                encoding="utf-8",
            )

            again = mzml_output_path(source, out)

        self.assertEqual(target, again)


class ConvertFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.d_dir = make_fake_d(self.root, scans=3)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_with(self, completed: subprocess.CompletedProcess) -> dict[str, object]:
        # overwrite=True：这些用例要验证的是转换本身的行为，而不是缓存复用。
        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", return_value=completed):
                return convert_d_to_mzml(self.d_dir, self.root / "out", overwrite=True)

    def test_silent_success_without_output_file_is_an_error(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout="done", stderr="")

        with self.assertRaises(MsError) as caught:
            self._run_with(completed)

        self.assertEqual(caught.exception.code, "CONVERT_NO_OUTPUT")
        self.assertIn("done", caught.exception.message)

    def test_nonzero_exit_is_reported_with_the_log_tail(self) -> None:
        out = self.root / "out"
        out.mkdir()
        target = mzml_output_path(self.d_dir, out)
        target.write_bytes(b"partial")
        completed = subprocess.CompletedProcess([], 1, stdout="", stderr="boom")

        with self.assertRaises(MsError) as caught:
            self._run_with(completed)

        self.assertEqual(caught.exception.code, "CONVERT_FAILED")
        self.assertIn("boom", caught.exception.message)

    def test_traversal_failure_is_rejected_before_conversion(self) -> None:
        with self.assertRaises(MsError) as caught:
            convert_d_to_mzml(self.root / "missing.d", self.root / "out")

        self.assertEqual(caught.exception.code, "PATH_NOT_FOUND")

    def test_a_file_input_is_rejected_with_a_pointer_to_mzml(self) -> None:
        plain = self.root / "sample.d"
        plain.write_text("x", encoding="utf-8")

        with self.assertRaises(MsError) as caught:
            convert_d_to_mzml(plain, self.root / "out")

        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")
        # 消息要说清「.d 是目录」这件事，并给出 mzML 这条路。
        self.assertIn("目录", caught.exception.message)
        self.assertIn("mzML", caught.exception.message)

    def test_ms_level_reaches_the_msconvert_command(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")

        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", return_value=completed) as run:
                with self.assertRaises(MsError):  # 没有产出文件，故必然报错
                    convert_d_to_mzml(self.d_dir, self.root / "out", overwrite=True, ms_level="2")

        self.assertIn("peakPicking vendor msLevel=2", run.call_args.args[0])


class ThermoConversionTests(unittest.TestCase):
    """Thermo ``.raw`` 的识别、命令行与厂商侧校验。

    用带 Thermo 文件头的合成文件驱动，所以不依赖真实厂商数据。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.raw = self.root / "sample.raw"
        self.raw.write_bytes(b"\x01\xa1" + "Finnigan".encode("utf-16-le") + b"\x00" * 128)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _fake_msconvert(command, **_kwargs):
        """假装转换成功并写出产物，让完整性校验有文件可看。"""

        out_dir = Path(command[command.index("-o") + 1])
        name = command[command.index("--outfile") + 1]
        (out_dir / name).write_bytes(b'<?xml version="1.0"?><indexedmzML/>')
        return subprocess.CompletedProcess(command, 0, stdout="done", stderr="")

    def _convert(self, *, actual_scans: int, expected: int = 42, **options):
        """跑一次转换，把厂商侧基准与 mzML 谱数都替换成可控值。"""

        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", side_effect=self._fake_msconvert):
                with patch(
                    "ms_reader.converter.read_spectrum_table",
                    return_value={"spectrumCount": expected, "byMsLevel": {"1": expected}},
                ) as table:
                    with patch("ms_reader.converter.count_spectra", return_value=actual_scans):
                        result = convert_to_mzml(
                            self.raw, self.root / "out", overwrite=True, **options
                        )
        return result, table

    def test_the_vendor_spectrum_table_is_the_baseline(self) -> None:
        result, table = self._convert(actual_scans=42)

        table.assert_called_once()
        self.assertEqual(result["sourceFormat"]["vendor"], "thermo")
        self.assertEqual(result["verification"]["baselineSource"], "msaccess spectrum_table")
        self.assertEqual(result["verification"]["byMsLevel"], {"1": 42})
        self.assertTrue(result["verification"]["matches"])
        self.assertEqual(result["warnings"], [])

    def test_a_truncated_thermo_conversion_is_an_error(self) -> None:
        with self.assertRaises(MsError) as caught:
            self._convert(actual_scans=41)

        self.assertEqual(caught.exception.code, "INCOMPLETE_CONVERSION")
        self.assertIn("厂商侧", caught.exception.message)

    def test_more_spectra_than_the_baseline_is_only_a_warning(self) -> None:
        # 计数口径不同（例如基线只数了某个水平）不该让转换直接失败。
        result, _ = self._convert(actual_scans=43)

        self.assertFalse(result["verification"]["matches"])
        self.assertTrue(any("多于厂商侧" in item for item in result["warnings"]))

    def test_sim_and_srm_flags_reach_the_command(self) -> None:
        result, _ = self._convert(
            actual_scans=42, sim_as_spectra=True, srm_as_spectra=True
        )

        self.assertIn("--simAsSpectra", result["command"])
        self.assertIn("--srmAsSpectra", result["command"])
        self.assertEqual(
            result["conversionFlags"], ["--simAsSpectra", "--srmAsSpectra"]
        )

    def test_the_spectra_flags_are_absent_by_default(self) -> None:
        result, _ = self._convert(actual_scans=42)

        self.assertNotIn("--simAsSpectra", result["command"])
        self.assertNotIn("--srmAsSpectra", result["command"])
        self.assertEqual(result["conversionFlags"], [])

    def test_a_bruker_directory_is_rejected_by_name(self) -> None:
        bruker = self.root / "bruker.d"
        bruker.mkdir()
        (bruker / "analysis.baf").write_bytes(b"x")

        with self.assertRaises(MsError) as caught:
            ensure_mzml(bruker, self.root / "out")

        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")
        self.assertIn("Bruker", caught.exception.message)
        self.assertIn("当前支持", caught.exception.message)


class FilterOrderTests(unittest.TestCase):
    def test_cwt_picker_is_accepted(self) -> None:
        args = build_filter_args(peak_picking="cwt")

        self.assertIn("peakPicking cwt msLevel=1-", args)

    def test_peak_picking_stays_first_even_with_a_threshold(self) -> None:
        # 本机 msconvert 帮助：用 vendor 质心化时 peakPicking 必须是过滤器链的
        # 第一项，否则会静默退化成别的算法。
        args = build_filter_args(threshold_mode="absolute", threshold_value=500)
        filters = [
            args[index + 1]
            for index, token in enumerate(args)
            if token == "--filter"
        ]

        self.assertTrue(filters[0].startswith("peakPicking"), filters)
        self.assertTrue(filters[1].startswith("threshold"), filters)


class EnsureMzmlTests(unittest.TestCase):
    def test_existing_mzml_is_passed_through_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mzml = root / "already.mzML"
            mzml.write_bytes(b"data")

            outcome = ensure_mzml(mzml, root / "out")

        self.assertEqual(outcome["status"], "input-is-mzml")
        self.assertEqual(outcome["mzmlPath"], str(mzml.resolve()))

    def test_unrelated_extension_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            thing = root / "sample.raw"
            thing.write_bytes(b"x")

            with self.assertRaises(MsError) as caught:
                ensure_mzml(thing, root / "out")

        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")

    def test_cached_mzml_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, scans=5)
            out = root / "out"
            out.mkdir()
            cached = mzml_output_path(d_dir, out)
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(b"mzml")

            outcome = convert_d_to_mzml(d_dir, out)

        self.assertEqual(outcome["status"], "reused")
        self.assertEqual(outcome["elapsedS"], 0.0)


class ReuseOptionTests(unittest.TestCase):
    """缓存复用的判据：转换选项必须与缓存一致（P0-1）。

    实测过的原始缺陷：sidecar 里明明记着 ``filters`` / ``conversionFlags``，
    复用分支却从不读它们——``peakPicking=cwt`` 与 ``msLevel=2 + 阈值`` 两组请求
    都返回了 vendor 质心化的旧缓存，且 ``filters: []``、``warnings: []``，
    看不出参数没有生效。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.raw = self.root / "sample.raw"
        self.raw.write_bytes(b"\x01\xa1" + "Finnigan".encode("utf-16-le") + b"\x00" * 128)
        self.out = self.root / "out"
        self.out.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _fake_msconvert(command, **_kwargs):
        out_dir = Path(command[command.index("-o") + 1])
        name = command[command.index("--outfile") + 1]
        (out_dir / name).write_bytes(b'<?xml version="1.0"?><indexedmzML/>')
        return subprocess.CompletedProcess(command, 0, stdout="done", stderr="")

    def _convert(self, *, overwrite: bool = False, **options):
        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", side_effect=self._fake_msconvert):
                with patch(
                    "ms_reader.converter.read_spectrum_table",
                    return_value={"spectrumCount": 42, "byMsLevel": {"1": 42}},
                ):
                    with patch("ms_reader.converter.count_spectra", return_value=42):
                        return convert_to_mzml(self.raw, self.out, overwrite=overwrite, **options)

    def _seed_cache(self, **options):
        """先按给定选项真转一次，留下 mzML + sidecar。"""

        seeded = self._convert(overwrite=True, **options)
        self.assertEqual(seeded["status"], "converted")
        return seeded

    def test_a_changed_filter_does_not_reuse_the_cache(self) -> None:
        self._seed_cache()                      # 默认：peakPicking vendor msLevel=1-

        result = self._convert(peak_picking="cwt")

        self.assertEqual(result["status"], "converted")
        self.assertIn("peakPicking cwt msLevel=1-", result["filters"])
        self.assertTrue(
            any("不一致" in item for item in result["warnings"]), result["warnings"]
        )

    def test_identical_options_still_reuse_the_cache(self) -> None:
        seeded = self._seed_cache()

        result = self._convert()

        self.assertEqual(result["status"], "reused")
        # 复用的返回体要能自证：回传记录的真实过滤器，而不是硬编码的空列表。
        self.assertEqual(result["filters"], seeded["filters"])
        self.assertIn("peakPicking vendor msLevel=1-", result["filters"])

    def test_the_thermo_spectra_flags_are_part_of_the_signature(self) -> None:
        self._seed_cache()

        result = self._convert(sim_as_spectra=True)

        self.assertEqual(result["status"], "converted")
        self.assertIn("--simAsSpectra", result["conversionFlags"])

    def test_a_threshold_change_does_not_reuse_the_cache(self) -> None:
        self._seed_cache()

        result = self._convert(
            threshold_mode="absolute", threshold_value=500, threshold_orientation="most-intense"
        )

        self.assertEqual(result["status"], "converted")
        self.assertIn("threshold absolute 500 most-intense", result["filters"])

    def test_a_sidecar_without_recorded_options_is_not_reused(self) -> None:
        # 更早版本写的 sidecar 没有这两个字段：不确定就不复用（无法验证 ≠ 通过）。
        seeded = self._seed_cache()
        sidecar = Path(str(seeded["mzmlPath"]) + ".source.json")
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        payload.pop("filters")
        payload.pop("conversionFlags")
        sidecar.write_text(json.dumps(payload), encoding="utf-8")

        result = self._convert()

        self.assertEqual(result["status"], "converted")

    def test_bad_filter_is_rejected_even_when_a_cache_exists(self) -> None:
        # 顺带收益：过滤器取值非法时当场报错，而不是被"缓存命中"掩盖。
        self._seed_cache()

        with self.assertRaises(MsError) as caught:
            self._convert(peak_picking="magic")

        self.assertEqual(caught.exception.code, "BAD_FILTER")


if __name__ == "__main__":
    unittest.main()
