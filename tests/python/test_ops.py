"""``ms_bridge.ops`` 的参数搬运测试。

这一层只做"把工具参数翻成服务参数"这一件事，但它正是最容易**静默失效**的地方：
JS 侧的键名是驼峰（``keepMsLevels``），服务侧是下划线（``keep_ms_levels``），
拼错一个字母不会有任何报错，参数只会被**悄悄丢掉**。

实测过的同类缺陷不止一次：``threshold_orientation`` 缺一项时 msconvert 会以
退出码 0 静默不产出文件；缓存复用曾经忽略全部转换选项。所以这里逐个键都钉住。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import _bootstrap  # noqa: F401

from ms_bridge import ops


class ConvertOptionsTests(unittest.TestCase):
    """``_convert_options`` 的键映射与默认值。"""

    def test_the_spectrum_list_filter_reaches_the_service(self) -> None:
        options = ops._convert_options({"keepMsLevels": "2"})

        self.assertEqual(options["keep_ms_levels"], "2")

    def test_omitting_it_means_no_filter(self) -> None:
        # None（而不是 ""）才是"不筛级数"：空字符串会被 build_filter_args 拒掉。
        self.assertIsNone(ops._convert_options({})["keep_ms_levels"])

    def test_the_two_level_parameters_are_mapped_separately(self) -> None:
        # msLevel 决定哪些级数被质心化，keepMsLevels 决定留下哪些谱——不能串味。
        options = ops._convert_options({"msLevel": "1-", "keepMsLevels": "2"})

        self.assertEqual(options["ms_level"], "1-")
        self.assertEqual(options["keep_ms_levels"], "2")

    def test_defaults_are_stable(self) -> None:
        options = ops._convert_options({})

        self.assertEqual(options["peak_picking"], "vendor")
        # **不能**在这里填 "1-"：None 才表达"调用方没给"，转换层要靠它判断
        # peakPicking=none 时该不该拒绝 msLevel。默认的 "1-" 由 build_filter_args 解析。
        self.assertIsNone(options["ms_level"])
        self.assertEqual(options["threshold_orientation"], "most-intense")
        self.assertFalse(options["sim_as_spectra"])
        self.assertFalse(options["srm_as_spectra"])

    def test_a_wrong_type_is_rejected_rather_than_dropped(self) -> None:
        from ms_reader.errors import MsError

        with self.assertRaises(MsError) as caught:
            ops._convert_options({"keepMsLevels": 2})  # 数字而不是字符串

        self.assertEqual(caught.exception.code, "BAD_ARGUMENT_TYPE")


class OpConvertTests(unittest.TestCase):
    def test_op_convert_forwards_the_option_to_the_service(self) -> None:
        captured: dict[str, object] = {}

        class StubService:
            def convert(self, source, **kwargs):
                captured["source"] = source
                captured.update(kwargs)
                return {"status": "stub"}

        with patch.object(ops, "_SERVICE", StubService()):
            result = ops.op_convert({"source": "x.raw", "keepMsLevels": "2"})

        self.assertEqual(result["status"], "stub")
        self.assertEqual(captured["source"], "x.raw")
        self.assertEqual(captured["keep_ms_levels"], "2")

    def test_op_convert_still_requires_a_source(self) -> None:
        from ms_reader.errors import MsError

        with self.assertRaises(MsError) as caught:
            ops.op_convert({})

        self.assertEqual(caught.exception.code, "MISSING_ARGUMENT")


class OpChromatogramTests(unittest.TestCase):
    """``op_chromatogram`` 的键名映射与默认值。

    这里同样是最容易静默失效的地方：``chromatogramId`` → ``chromatogram_id`` 拼错一个
    字母不会报错，只会把选择条件丢掉，然后落到 ``BAD_CHROMATOGRAM_SELECTOR``——
    错误码指向调用方，而真正错的是这一层。
    """

    def _capture(self, args: dict) -> dict:
        captured: dict[str, object] = {}

        class StubService:
            def chromatograms(self, source, **kwargs):
                captured["source"] = source
                captured.update(kwargs)
                return {"action": "stub"}

        with patch.object(ops, "_SERVICE", StubService()):
            result = ops.op_chromatogram(args)
        self.assertEqual(result["action"], "stub")
        return captured

    def test_the_list_defaults_are_stable(self) -> None:
        captured = self._capture({"source": "x.mzML"})

        self.assertEqual(captured["source"], "x.mzML")
        self.assertEqual(captured["mode"], "list")
        self.assertEqual(captured["limit"], 20)
        self.assertEqual(captured["top_n"], 5)
        self.assertTrue(captured["write_csv"])
        self.assertIsNone(captured["chromatogram_id"])
        self.assertIsNone(captured["chromatogram_index"])

    def test_the_get_selector_reaches_the_service(self) -> None:
        captured = self._capture(
            {
                "source": "x.mzML",
                "action": "get",
                "chromatogramId": "SRM SIC 87,46",
                "chromatogramIndex": 3,
                "topN": 9,
                "writeCsv": False,
            }
        )

        self.assertEqual(captured["mode"], "get")
        self.assertEqual(captured["chromatogram_id"], "SRM SIC 87,46")
        self.assertEqual(captured["chromatogram_index"], 3)
        self.assertEqual(captured["top_n"], 9)
        self.assertFalse(captured["write_csv"])

    def test_a_wrong_index_type_is_rejected_rather_than_dropped(self) -> None:
        from ms_reader.errors import MsError

        with self.assertRaises(MsError) as caught:
            self._capture({"source": "x.mzML", "chromatogramIndex": "3"})

        self.assertEqual(caught.exception.code, "BAD_ARGUMENT_TYPE")


class OpPeaksTests(unittest.TestCase):
    """``op_peaks`` 的键名映射、默认值与读/转换两级级数的分离。"""

    def _capture(self, args: dict) -> dict:
        captured: dict[str, object] = {}

        class StubService:
            def peaks(self, source, **kwargs):
                captured["source"] = source
                captured.update(kwargs)
                return {"action": "stub"}

        with patch.object(ops, "_SERVICE", StubService()):
            result = ops.op_peaks(args)
        self.assertEqual(result["action"], "stub")
        return captured

    def test_the_overview_defaults_are_stable(self) -> None:
        captured = self._capture({"source": "x.mzML"})

        self.assertEqual(captured["mode"], "overview")
        self.assertEqual(captured["max_slices"], 24)
        self.assertEqual(captured["top_peaks"], 5)
        self.assertEqual(captured["overview_ppm"], 10.0)
        self.assertTrue(captured["write_csv"])
        self.assertFalse(captured["compress"])
        self.assertFalse(captured["allow_profile"])
        self.assertIsNone(captured["scan_ms_level"])
        # 转换层的 msLevel 不能被读层参数顶掉：两者在 ops 里是两条独立的键。
        self.assertIsNone(captured["ms_level"])

    def test_export_arguments_reach_the_service(self) -> None:
        captured = self._capture(
            {
                "source": "x.mzML",
                "action": "export",
                "readMsLevel": 2,
                "rtMin": 7,
                "rtMax": 12,
                "targetsMz": [100.5, 200.5],
                "targetsPpm": 15,
                "maxRowsPerFile": 100,
                "allowProfile": True,
                "topPeaks": 0,
            }
        )

        self.assertEqual(captured["mode"], "export")
        self.assertEqual(captured["scan_ms_level"], 2)
        self.assertEqual(captured["rt_min"], 7)
        self.assertEqual(captured["rt_max"], 12)
        self.assertEqual(captured["targets_mz"], [100.5, 200.5])
        self.assertEqual(captured["targets_ppm"], 15)
        self.assertEqual(captured["max_rows_per_file"], 100)
        self.assertTrue(captured["allow_profile"])
        # 0 是合法值（不返回切片峰），不能被 `or 默认值` 悄悄改成 5。
        self.assertEqual(captured["top_peaks"], 0)
        self.assertIsNone(captured["ms_level"])

    def test_op_peaks_requires_a_source(self) -> None:
        from ms_reader.errors import MsError

        with self.assertRaises(MsError) as caught:
            ops.op_peaks({})

        self.assertEqual(caught.exception.code, "MISSING_ARGUMENT")


class OpPingTests(unittest.TestCase):
    def test_ping_reports_msconvert_facts(self) -> None:
        # 握手时要能顺带说清"这台机器能不能转"：只报事实，不因为缺工具而失败。
        result = ops.op_ping({})

        self.assertTrue(result["ok"])
        self.assertIn("pymzmlVersion", result)
        self.assertEqual(
            set(result["msconvert"]),
            {"available", "status", "source", "onPath", "version"},
        )


if __name__ == "__main__":
    unittest.main()
