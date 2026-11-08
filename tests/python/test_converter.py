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
    _expected_for_levels,
    _int_set_matcher,
    _sidecar_path,
    _write_sidecar,
    build_filter_args,
    convert_d_to_mzml,
    convert_to_mzml,
    ensure_mzml,
    find_msconvert,
    mzml_output_path,
    partial_mzml_path,
)
from ms_reader.errors import MsError
from ms_reader.pymzml_support import open_reader


def seed_converted_cache(source: Path, out: Path, **options) -> Path:
    """在 ``out`` 里造一份「就是本插件转出来的」缓存：mzML + 与其选项一致的 sidecar。

    用**真实的** ``_write_sidecar`` 写，所以与插件的产出同构——含 ``source.mtime``，
    因而被判定为"新鲜"。用于表达"缓存确实属于本样品"这一前提。
    """

    cached = mzml_output_path(source, out)
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"mzml")
    error = _write_sidecar(
        cached,
        source,
        {
            "filters": build_filter_args(**options),
            "conversionFlags": [],
            "msconvertPath": "msconvert",
            "sizeMb": 0.01,
            "verification": {"checked": True, "matches": True},
        },
    )
    assert error is None, error
    return cached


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

    def test_peak_picking_none_drops_the_filter_and_keeps_remove_extra(self) -> None:
        # profile 数据要留就得整条 peakPicking 都不加；zeroSamples removeExtra 仍在，
        # 它只去掉零强度的采样点，不改变"保留原始点"这条语义。
        args = build_filter_args(peak_picking="none")

        self.assertEqual(args, ["--filter", "zeroSamples removeExtra"])
        self.assertFalse(any("peakPicking" in item for item in args), args)

    def test_peak_picking_none_still_honours_the_other_filters(self) -> None:
        args = build_filter_args(
            peak_picking="none", keep_ms_levels="2", threshold_mode="absolute", threshold_value=500
        )

        self.assertIn("msLevel 2", args)
        self.assertIn("threshold absolute 500 most-intense", args)
        self.assertNotIn("peakPicking", "\n".join(args))

    def test_peak_picking_none_with_an_explicit_ms_level_is_refused(self) -> None:
        # msLevel 只决定哪些级数被质心化。质心化关掉后它毫无作用——一个被接受却
        # 毫无作用的参数正是"暗中生效"，所以拒绝而不是悄悄忽略。
        with self.assertRaises(MsError) as caught:
            build_filter_args(peak_picking="none", ms_level="2")

        self.assertEqual(caught.exception.code, "BAD_FILTER")
        self.assertIn("msLevel", caught.exception.message)

    def test_omitting_ms_level_still_means_every_level(self) -> None:
        # None（未给）与 "1-"（显式所有水平）在开启质心化时是同一件事：
        # ops 层不再填默认值，默认由这里解析。
        self.assertIn("peakPicking vendor msLevel=1-", build_filter_args(ms_level=None))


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
            source = root / "run1" / "sample.d"
            source.mkdir(parents=True)

            target = mzml_output_path(source, root / "out")

        self.assertEqual(target.name, "run1_sample.mzML")

    def test_existing_foreign_mzml_does_not_get_overwritten(self) -> None:
        # 只有「上一级目录名 + 文件名」都相同时才会真的撞名，所以这里用两个
        # 同名父目录来构造冲突。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            out.mkdir()
            first = root / "run-a" / "run1" / "sample.d"
            second = root / "run-b" / "run1" / "sample.d"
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
        self.assertEqual(target_first.name, "run1_sample.mzML")
        self.assertTrue(target_second.name.startswith("run1_sample_"), target_second.name)

    def test_same_source_keeps_its_plain_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            out.mkdir()
            source = root / "run1" / "sample.d"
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
        # msconvert 确实写出了文件（否则会先报 CONVERT_NO_OUTPUT），
        # 然后以非零退出码失败。让替身自己写文件，而不是事先放一个无主文件
        # ——后者现在会被改道到带哈希的路径（见 UnownedCacheTests）。
        def fake_run(command, **_kwargs):
            out_dir = Path(command[command.index("-o") + 1])
            name = command[command.index("--outfile") + 1]
            (out_dir / name).write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")

        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", side_effect=fake_run):
                with self.assertRaises(MsError) as caught:
                    convert_d_to_mzml(self.d_dir, self.root / "out", overwrite=True)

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
            seed_converted_cache(d_dir, out)

            outcome = convert_d_to_mzml(d_dir, out)

        self.assertEqual(outcome["status"], "reused")
        self.assertEqual(outcome["elapsedS"], 0.0)

    def test_an_extensionless_mzml_is_read_by_content_not_by_name(self) -> None:
        # P1-2：内容是 mzML 而名字不是，过去会被判成"认出来了但不支持"。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unnamed = root / "some_spectrum_data"
            unnamed.write_bytes(b'<?xml version="1.0"?><indexedmzML/>')

            outcome = ensure_mzml(unnamed, root / "out")

        self.assertEqual(outcome["status"], "input-is-mzml")
        self.assertEqual(outcome["mzmlPath"], str(unnamed.resolve()))

    def test_mzml_content_named_raw_is_treated_as_mzml(self) -> None:
        # 反面：Thermo 与 Waters 都用 .raw，所以扩展名不能作准。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            misleading = root / "sample.raw"
            misleading.write_bytes(b'<?xml version="1.0"?><indexedmzML/>')

            outcome = ensure_mzml(misleading, root / "out")

        self.assertEqual(outcome["status"], "input-is-mzml")

    def test_a_file_named_mzml_but_not_mzml_is_still_rejected_when_read(self) -> None:
        # 名为 .mzML 时有意**不**在这一步验内容（留给读取层，那里的诊断更准），
        # 所以 ensure_mzml 只做放行；真正读它时必须被 NOT_MZML 挡住。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "looks_like.mzML"
            fake.write_text("this is not xml at all", encoding="utf-8")

            outcome = ensure_mzml(fake, root / "out")
            self.assertEqual(outcome["status"], "input-is-mzml")

            with self.assertRaises(MsError) as caught:
                open_reader(fake)

        self.assertEqual(caught.exception.code, "NOT_MZML")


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

    def test_peak_picking_is_part_of_the_cache_signature(self) -> None:
        # 关掉质心化是一种**不同的转换**：过滤链变了，缓存身份就变了，必须重转。
        self._seed_cache()                      # 默认：peakPicking vendor msLevel=1-

        result = self._convert(peak_picking="none")

        self.assertEqual(result["status"], "converted")
        self.assertNotIn("peakPicking", "\n".join(result["filters"]))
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
        # sidecar 缺少这两个字段时：不确定就不复用（无法验证 ≠ 通过）。
        seeded = self._seed_cache()
        sidecar = Path(str(seeded["mzmlPath"]) + ".source.json")
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        payload.pop("filters")
        payload.pop("conversionFlags")
        sidecar.write_text(json.dumps(payload), encoding="utf-8")

        result = self._convert()

        self.assertEqual(result["status"], "converted")

    def test_keep_ms_levels_is_part_of_the_cache_signature(self) -> None:
        # 新参数进了 build_filter_args，就自动进 filters，也就自动进缓存签名 P0-1 的比对。
        self._seed_cache()

        result = self._convert(keep_ms_levels="2")

        self.assertEqual(result["status"], "converted")
        self.assertIn("msLevel 2", result["filters"])

    def test_bad_filter_is_rejected_even_when_a_cache_exists(self) -> None:
        # 顺带收益：过滤器取值非法时当场报错，而不是被"缓存命中"掩盖。
        self._seed_cache()

        with self.assertRaises(MsError) as caught:
            self._convert(peak_picking="magic")

        self.assertEqual(caught.exception.code, "BAD_FILTER")


class IntSetTests(unittest.TestCase):
    """msconvert int_set 写法的解析：只用于"按级数核对"，认不出就退回 WARN。"""

    def test_the_documented_forms_are_understood(self) -> None:
        matcher = _int_set_matcher("2")
        self.assertTrue(matcher(2))
        self.assertFalse(matcher(1))

        self.assertTrue(_int_set_matcher("1,2")(1))
        self.assertTrue(_int_set_matcher("[1,3]")(3))
        self.assertFalse(_int_set_matcher("[1,3]")(4))
        # "2-" 是"2 及以上"
        self.assertTrue(_int_set_matcher("2-")(2))
        self.assertTrue(_int_set_matcher("2-")(9))
        self.assertFalse(_int_set_matcher("2-")(1))

    def test_an_unparsable_expression_yields_none(self) -> None:
        for bogus in ("ms2", "-3", "abc", ""):
            with self.subTest(bogus=bogus):
                self.assertIsNone(_int_set_matcher(bogus))

    def test_a_subset_is_summed_from_the_per_level_baseline(self) -> None:
        baseline = {"1": 11, "2": 45}

        self.assertEqual(_expected_for_levels(baseline, "2"), 45)
        self.assertEqual(_expected_for_levels(baseline, "1,2"), 56)
        self.assertEqual(_expected_for_levels(baseline, "2-"), 45)

    def test_no_baseline_or_an_unreadable_key_yields_none(self) -> None:
        self.assertIsNone(_expected_for_levels(None, "2"))
        self.assertIsNone(_expected_for_levels({}, "2"))
        self.assertIsNone(_expected_for_levels({"not-a-level": 3}, "2"))

    def test_a_level_the_baseline_lacks_is_zero_not_unknown(self) -> None:
        # 基准给了、只是里面没有你请求的级数：这是"知道会是 0"，不是"不知道"。
        # 实测本机一份 Thermo .raw 的基准是 {'1': 42}（全是 MS1）。
        self.assertEqual(_expected_for_levels({"1": 11, "2": 45}, "3"), 0)
        self.assertEqual(_expected_for_levels({"1": 42}, "2"), 0)


class KeepMsLevelsTests(unittest.TestCase):
    """1b：真正"只保留某些级数"的谱表过滤器，以及它对完整性校验的影响。

    实测对照（同一份真实 ``.d``，本机 msconvert）：

    * 默认 ``peakPicking vendor msLevel=1-`` → 56 张，逐级 ``{1: 11, 2: 45}``；
    * ``peakPicking vendor msLevel=2`` → **仍是 56 张**，``{1: 11, 2: 45}``，
      体积 0.67 MB → 23.57 MB（MS1 未被质心化）；
    * ``peakPicking vendor msLevel=1-`` + ``--filter "msLevel 2"`` → **45 张**，``{2: 45}``。

    所以"只保留 MS2"必须走谱表过滤器；而谱数变少会让"与厂商侧总数比对"失效，
    这正是本类后四个用例覆盖的降级规则。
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

    def _convert(self, *, actual_scans: int, expected: int = 56, by_ms_level=None, **options):
        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", side_effect=self._fake_msconvert):
                with patch(
                    "ms_reader.converter.read_spectrum_table",
                    return_value={"spectrumCount": expected, "byMsLevel": by_ms_level},
                ):
                    with patch("ms_reader.converter.count_spectra", return_value=actual_scans):
                        return convert_to_mzml(self.raw, self.out, overwrite=True, **options)

    def test_the_spectrum_list_filter_comes_after_peak_picking(self) -> None:
        result = self._convert(actual_scans=45, keep_ms_levels="2")

        filters = [item for item in result["filters"] if item != "--filter"]
        self.assertTrue(filters[0].startswith("peakPicking"), filters)
        # msconvert 要求 vendor 质心化位于过滤器链首位，所以谱表过滤器必须在它之后。
        self.assertLess(
            filters.index("peakPicking vendor msLevel=1-"), filters.index("msLevel 2")
        )

    def test_without_a_per_level_baseline_it_is_unverified_not_truncated(self) -> None:
        # 安捷伦只报总数（byMsLevel=None）。谱数变少是**要求**的结果，
        # 既不能报成"转换被截断"，也不能说成"通过"。
        result = self._convert(actual_scans=45, expected=56, keep_ms_levels="2")

        self.assertEqual(result["status"], "converted")
        self.assertFalse(result["verification"]["checked"])
        self.assertIsNone(result["verification"]["matches"])
        self.assertTrue(
            any("未做完整性核对" in item for item in result["warnings"]),
            result["warnings"],
        )

    def test_a_per_level_baseline_is_used_when_the_vendor_provides_one(self) -> None:
        result = self._convert(
            actual_scans=45, expected=56, by_ms_level={"1": 11, "2": 45}, keep_ms_levels="2"
        )

        self.assertEqual(result["verification"]["expectedScans"], 45)
        self.assertEqual(result["verification"]["expectedScansAllLevels"], 56)
        self.assertTrue(result["verification"]["checked"])
        self.assertTrue(result["verification"]["matches"])

    def test_a_real_shortfall_is_still_an_error(self) -> None:
        # 降级只针对"没有逐级基准"；有基准时少了谱仍然要报截断。
        with self.assertRaises(MsError) as caught:
            self._convert(
                actual_scans=40, expected=56, by_ms_level={"1": 11, "2": 45}, keep_ms_levels="2"
            )

        self.assertEqual(caught.exception.code, "INCOMPLETE_CONVERSION")

    def test_a_level_the_source_lacks_is_rejected_as_an_empty_product(self) -> None:
        # 实测场景：本机一份 Thermo .raw 的逐级基准是 {'1': 42}（全是 MS1）。
        # 传 keepMsLevels=2 会得到一个**没有任何谱**的 mzML——数字上 0 == 0 对得上。
        # R2 之前它是一条警告；之后是**错误**（0 谱 0 色谱图的产物没有任何用途），
        # 但报的仍然是这条**精确**诊断，不会退化成通用文案。
        with self.assertRaises(MsError) as caught:
            self._convert(
                actual_scans=0, expected=42, by_ms_level={"1": 42}, keep_ms_levels="2"
            )

        self.assertEqual(caught.exception.code, "NO_DATA_PRODUCED")
        self.assertIn("没有任何谱", caught.exception.message)
        self.assertIn("msLevel=2", caught.exception.message)

    def test_a_bad_int_set_is_rejected_before_msconvert_runs(self) -> None:
        for bogus in ("ms2", "", "  ", "abc"):
            with self.subTest(bogus=bogus):
                with self.assertRaises(MsError) as caught:
                    build_filter_args(keep_ms_levels=bogus)
                self.assertEqual(caught.exception.code, "BAD_FILTER")

    def test_omitting_the_parameter_keeps_every_level(self) -> None:
        args = build_filter_args()

        self.assertNotIn("msLevel 2", args)
        self.assertEqual(args[1], "peakPicking vendor msLevel=1-")


class FailedConversionLeavesNoFinalNameTests(unittest.TestCase):
    """P3-4 / P0-5：失败的转换**不能**在最终名上留下半截 mzML。

    为什么这件事值得单独钉住：最终名一旦被半截文件占住，它不会有 sidecar，于是此后**每一次**
    转换都会因为"目标路径上有一份认不出归属的 mzML"而改道到带哈希的名字（既不复用也不覆盖），
    而那份残留物会一直留在产物目录里。转换期间写 ``<name>.partial.mzML``、全部校验通过之后
    才 ``os.replace`` 到最终名，就是为了让"最终名存在 ⇒ 它是一份校验通过的产物"这条前提成立。

    替身按 ``--outfile`` 给的名字写文件，所以这些用例同时验证了"msconvert 被指向临时名"。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.raw = self.root / "sample.raw"
        self.raw.write_bytes(b"\x01\xa1" + "Finnigan".encode("utf-16-le") + b"\x00" * 128)
        self.out = self.root / "out"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _convert(self, *, actual_scans: int, expected: int = 42, run=None, **options):
        """跑一次转换：厂商侧基准与 mzML 谱数都可控，msconvert 由调用方给替身。"""

        runner = run or self._writes_a_truncated_file
        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", side_effect=runner):
                with patch(
                    "ms_reader.converter.read_spectrum_table",
                    return_value={"spectrumCount": expected, "byMsLevel": {"1": expected}},
                ):
                    with patch("ms_reader.converter.count_spectra", return_value=actual_scans):
                        return convert_to_mzml(self.raw, self.out, **options)

    @staticmethod
    def _writes_a_truncated_file(command, **_kwargs):
        """退出码 0，但产物是被截断的——校验那一关会把它判成 INCOMPLETE_CONVERSION。"""

        out_dir = Path(command[command.index("-o") + 1])
        name = command[command.index("--outfile") + 1]
        (out_dir / name).write_bytes(b'<?xml version="1.0"?><indexedmzML/><!-- cut off')
        return subprocess.CompletedProcess(command, 0, stdout="done", stderr="")

    def test_a_truncated_conversion_leaves_no_file_at_the_final_name(self) -> None:
        with self.assertRaises(MsError) as caught:
            self._convert(actual_scans=3)

        self.assertEqual(caught.exception.code, "INCOMPLETE_CONVERSION")
        final = mzml_output_path(self.raw, self.out)
        self.assertFalse(final.exists(), f"最终名上留下了东西：{final}")
        self.assertFalse(partial_mzml_path(final).exists(), "临时文件应当被清掉")
        self.assertFalse(_sidecar_path(final).exists())

    def test_msconvert_is_pointed_at_the_partial_name(self) -> None:
        """转换期间写临时名：这就是"最终名不会被半截文件占住"的机理。"""

        names: list[str] = []

        def recording_fake(command, **kwargs):
            names.append(command[command.index("--outfile") + 1])
            return self._writes_a_truncated_file(command, **kwargs)

        with self.assertRaises(MsError):
            self._convert(actual_scans=3, run=recording_fake)

        self.assertEqual(len(names), 1)
        self.assertEqual(names[0], partial_mzml_path(mzml_output_path(self.raw, self.out)).name)

    def test_a_nonzero_exit_cleans_the_partial_up(self) -> None:
        def failing(command, **_kwargs):
            out_dir = Path(command[command.index("-o") + 1])
            name = command[command.index("--outfile") + 1]
            (out_dir / name).write_bytes(b"half a file")
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")

        with self.assertRaises(MsError) as caught:
            self._convert(actual_scans=42, run=failing)

        self.assertEqual(caught.exception.code, "CONVERT_FAILED")
        final = mzml_output_path(self.raw, self.out)
        self.assertFalse(final.exists())
        self.assertFalse(partial_mzml_path(final).exists())

    def test_silent_success_without_a_file_leaves_nothing_behind(self) -> None:
        def writes_nothing(command, **_kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="done", stderr="")

        with self.assertRaises(MsError) as caught:
            self._convert(actual_scans=42, run=writes_nothing)

        self.assertEqual(caught.exception.code, "CONVERT_NO_OUTPUT")
        final = mzml_output_path(self.raw, self.out)
        self.assertFalse(final.exists())
        self.assertFalse(partial_mzml_path(final).exists())

    def test_a_retry_after_a_failure_uses_the_plain_name_again(self) -> None:
        """这条是 P0-5 真正要修的东西：失败之后不再被自己的残留物挤到哈希名上。"""

        with self.assertRaises(MsError):
            self._convert(actual_scans=3)

        result = self._convert(actual_scans=42)

        final = mzml_output_path(self.raw, self.out)
        self.assertEqual(result["status"], "converted")
        self.assertEqual(Path(str(result["mzmlPath"])), final)
        self.assertTrue(final.is_file())
        self.assertFalse(partial_mzml_path(final).exists())
        self.assertTrue(_sidecar_path(final).is_file())
        self.assertFalse(
            any("改道" in str(item) for item in result["warnings"]),
            f"重试不应再改道：{result['warnings']}",
        )

    def test_a_successful_conversion_still_lands_on_the_final_name(self) -> None:
        result = self._convert(actual_scans=42)

        final = mzml_output_path(self.raw, self.out)
        self.assertEqual(result["status"], "converted")
        self.assertTrue(final.is_file())
        self.assertFalse(partial_mzml_path(final).exists())
        self.assertNotEqual(
            partial_mzml_path(final).name, final.name,
            "临时名与最终名必须不同，否则 os.replace 没有意义",
        )


class UnownedCacheTests(unittest.TestCase):
    """P1-3（3a/3b/3d）：目标路径上的 mzML 没有可用 sidecar 时，不复用、也不覆盖。

    实测（``本地验证记录``）：同一采集方法的两次运行谱数相同
    （本机 56 == 56），于是"谱数相等就复用"会把 A 样品的 mzML 当成 B 样品的
    缓存交出去；缓存文件坏到读不出谱数时（``matches=None``）同样会被交出去。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.out = self.root / "out"
        self.out.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _fake_msconvert(command, **_kwargs):
        out_dir = Path(command[command.index("-o") + 1])
        name = command[command.index("--outfile") + 1]
        (out_dir / name).write_bytes(b"fresh")
        return subprocess.CompletedProcess(command, 0, stdout="done", stderr="")

    def _convert(self, source: Path, **options):
        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", side_effect=self._fake_msconvert):
                return convert_to_mzml(source, self.out, **options)

    def test_an_unowned_cache_is_not_reused(self) -> None:
        d_dir = make_fake_d(self.root, scans=5)
        cached = mzml_output_path(d_dir, self.out)
        cached.write_bytes(b"AAA-someone-elses")

        result = self._convert(d_dir)

        self.assertEqual(result["status"], "converted")
        self.assertTrue(
            any("sidecar" in item for item in result["warnings"]), result["warnings"]
        )

    def test_the_unowned_file_is_neither_used_nor_overwritten(self) -> None:
        d_dir = make_fake_d(self.root, scans=5)
        cached = mzml_output_path(d_dir, self.out)
        cached.write_bytes(b"AAA-someone-elses")

        result = self._convert(d_dir)

        self.assertNotEqual(Path(str(result["mzmlPath"])), cached)
        self.assertEqual(cached.read_bytes(), b"AAA-someone-elses")
        self.assertTrue(Path(str(result["mzmlPath"])).is_file())

    def test_a_corrupt_sidecar_also_counts_as_unowned(self) -> None:
        d_dir = make_fake_d(self.root, scans=5)
        cached = mzml_output_path(d_dir, self.out)
        cached.write_bytes(b"AAA-someone-elses")
        _sidecar_path(cached).write_text("{ this is not json", encoding="utf-8")

        result = self._convert(d_dir)

        self.assertEqual(result["status"], "converted")
        self.assertEqual(cached.read_bytes(), b"AAA-someone-elses")

    def test_an_owned_fresh_cache_is_still_reused(self) -> None:
        d_dir = make_fake_d(self.root, scans=5)
        seed_converted_cache(d_dir, self.out)

        result = convert_to_mzml(d_dir, self.out)

        self.assertEqual(result["status"], "reused")

    def test_a_failed_sidecar_write_is_reported(self) -> None:
        # 3d：sidecar 是复用判定的身份凭据，写失败不能再静默。
        d_dir = make_fake_d(self.root, scans=5)

        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch("ms_reader.converter.subprocess.run", side_effect=self._fake_msconvert):
                with patch(
                    "ms_reader.converter._write_sidecar", return_value="disk full"
                ):
                    result = convert_to_mzml(d_dir, self.out)

        self.assertTrue(
            any("sidecar 写入失败" in item for item in result["warnings"]),
            result["warnings"],
        )
        self.assertIn("disk full", " ".join(str(item) for item in result["warnings"]))


class MsconvertWarningTests(unittest.TestCase):
    """msconvert 自己打印的 warning 必须到得了调用方。

    实测（C7 坑一）：过滤器顺序错时 msconvert 会打印
    ``[SpectrumList_PeakPicker] Warning: vendor peakPicking requested, but peakPicking is not
    the first filter.``，但**退出码仍是 0、文件照写**——所以"退出码 + 文件存在"两条判据
    都发现不了，只有这条 warning 是信号。插件原先只把它留在 ``logTail``（最后 15 行的
    截断视图，且不落盘），``warnings`` 里一个字都没有。
    """

    #: 实测的原文（本机 msconvert 3.0.25229）。
    PEAK_WARNING = (
        "[SpectrumList_PeakPicker] Warning: vendor peakPicking requested, but peakPicking "
        "is not the first filter. Since the vendor DLLs can only operate directly on raw "
        "data, this filter will likely not have any effect."
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.d_dir = make_fake_d(self.root, scans=3)
        self.out = self.root / "out"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fake_msconvert(self, *, stdout: str = "", stderr: str = ""):
        def fake_run(command, **_kwargs):
            out_dir = Path(command[command.index("-o") + 1])
            name = command[command.index("--outfile") + 1]
            (out_dir / name).write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr=stderr)

        return fake_run

    def _convert(self, *, stdout: str = "", stderr: str = "", overwrite: bool = True):
        with patch("ms_reader.converter.find_msconvert", return_value=Path("msconvert")):
            with patch(
                "ms_reader.converter.subprocess.run",
                side_effect=self._fake_msconvert(stdout=stdout, stderr=stderr),
            ):
                return convert_to_mzml(
                    self.d_dir, self.out, overwrite=overwrite
                )

    def _warnings(self, result) -> list[str]:
        return [str(item) for item in result.get("warnings") or []]

    def test_a_warning_on_stderr_reaches_the_result(self) -> None:
        result = self._convert(stderr=f"{self.PEAK_WARNING}\n")

        self.assertIn(self.PEAK_WARNING, self._warnings(result))

    def test_a_warning_on_stdout_is_collected_too(self) -> None:
        # 实测这一条走 stderr，但 msconvert 的日志并不保证只从一条流出来，
        # 所以两条流都要扫——按流挑着读，迟早会漏掉一条真正重要的。
        result = self._convert(stdout=f"{self.PEAK_WARNING}\n")

        self.assertIn(self.PEAK_WARNING, self._warnings(result))

    def test_a_repeated_warning_line_is_reported_once(self) -> None:
        result = self._convert(stderr=f"{self.PEAK_WARNING}\n{self.PEAK_WARNING}\n")

        self.assertEqual(self._warnings(result).count(self.PEAK_WARNING), 1)

    def test_many_warnings_are_capped_and_counted(self) -> None:
        lines = "\n".join(f"Warning: synthetic {index}" for index in range(1, 13))

        result = self._convert(stderr=lines + "\n")

        warnings = self._warnings(result)
        reported = [item for item in warnings if item.startswith("Warning: synthetic")]
        self.assertEqual(len(reported), 10, warnings)
        self.assertTrue(any("另有 2 条" in item for item in warnings), warnings)

    def test_a_clean_run_gains_no_warning(self) -> None:
        result = self._convert()

        self.assertEqual(
            [item for item in self._warnings(result) if "Warning" in item], []
        )
        # logTail 的既有契约不变：它仍然是日志尾部的一份副本。
        self.assertIn("logTail", result)

    def test_the_warning_is_recorded_and_replayed_when_the_cache_is_reused(self) -> None:
        first = self._convert(stderr=f"{self.PEAK_WARNING}\n")
        self.assertIn(self.PEAK_WARNING, self._warnings(first))

        sidecar = _sidecar_path(Path(str(first["mzmlPath"])))
        recorded = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertIn(self.PEAK_WARNING, recorded.get("msconvertWarnings") or [])

        # 同一份数据、同样的选项、不 overwrite ⇒ 复用。警告不能因为走了缓存就消失，
        # 否则「同一份数据重跑是否得到同一结论」在这里不成立。
        second = self._convert(stderr="", overwrite=False)  # 复用路径不会再起 msconvert
        self.assertEqual(second["status"], "reused")
        self.assertIn(self.PEAK_WARNING, self._warnings(second))

    def test_an_old_sidecar_without_the_field_still_reuses(self) -> None:
        first = self._convert(stderr=f"{self.PEAK_WARNING}\n")
        sidecar = _sidecar_path(Path(str(first["mzmlPath"])))
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        payload.pop("msconvertWarnings", None)  # 改前写下的 sidecar 没有这个键
        sidecar.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        second = self._convert(overwrite=False)

        self.assertEqual(second["status"], "reused")
        self.assertEqual(self._warnings(second), [])


class FilterChainInvariantTests(unittest.TestCase):
    """过滤器链的顺序是**不变量**，不是构造上的巧合。

    msconvert 要求 vendor 质心化居于首位；顺序一旦被改坏，产物会静默退化成 profile
    数据（实测每谱点数 298 → 37 644）。插件内造不出反例，所以这里把顺序钉死。
    """

    @staticmethod
    def _filters(args: list[str]) -> list[str]:
        return [
            args[index + 1] for index, token in enumerate(args) if token == "--filter"
        ]

    def test_peak_picking_is_first_and_zero_samples_last_for_every_combination(self):
        for picker in ("vendor", "cwt", "true"):
            for keep in (None, "2"):
                for threshold in (None, ("absolute", 500.0)):
                    with self.subTest(picker=picker, keep=keep, threshold=threshold):
                        args = build_filter_args(
                            peak_picking=picker,
                            keep_ms_levels=keep,
                            threshold_mode=threshold[0] if threshold else None,
                            threshold_value=threshold[1] if threshold else None,
                        )
                        filters = self._filters(args)

                        self.assertTrue(
                            filters[0].startswith(f"peakPicking {picker}"), filters
                        )
                        self.assertEqual(filters[-1], "zeroSamples removeExtra", filters)

    def test_centroiding_off_means_no_peak_picking_filter_at_all(self) -> None:
        args = build_filter_args(
            peak_picking="none",
            keep_ms_levels="2",
            threshold_mode="absolute",
            threshold_value=500,
        )

        filters = self._filters(args)

        self.assertFalse(
            [item for item in filters if item.startswith("peakPicking")], filters
        )
        self.assertEqual(filters[0], "msLevel 2", filters)
        self.assertEqual(filters[-1], "zeroSamples removeExtra", filters)


if __name__ == "__main__":
    unittest.main()
