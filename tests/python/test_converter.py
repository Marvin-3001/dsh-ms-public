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

        self.assertEqual(caught.exception.code, "NOT_A_D_DIRECTORY")
        self.assertIn("mzML", caught.exception.message)

    def test_ms_level_reaches_the_msconvert_command(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")

        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", return_value=completed) as run:
                with self.assertRaises(MsError):  # 没有产出文件，故必然报错
                    convert_d_to_mzml(self.d_dir, self.root / "out", overwrite=True, ms_level="2")

        self.assertIn("peakPicking vendor msLevel=2", run.call_args.args[0])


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


if __name__ == "__main__":
    unittest.main()
