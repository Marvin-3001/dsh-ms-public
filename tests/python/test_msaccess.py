"""msaccess 输出解析的回归测试，以及一个可选的真实数据实测。

解析函数是纯函数，所以主要测试用**合成输出文本**驱动，
不需要起子进程也不需要厂商数据。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401

from ms_reader.errors import MsError
from ms_reader.msaccess import parse_run_summary, parse_spectrum_table

# 合成输出：Thermo Test Orbitrap，12.5 MB .raw，42 张 MS1 谱。
RUN_SUMMARY_THERMO = (
    "MS1s\tZooms\tCharges\tMS1 PtsMean\tMS1 PtsMin\tMS1 PtsQ1\tMS1 PtsQ2\tMS1 PtsQ3\t"
    "MS1 PtsMax\tMinRT\tRT@25%BPI\tRT@50%BPI\tRT@75%BPI\tMaxRT\tTimestamp\tVendor\tModel\t"
    "Serial#\tFilename\n"
    "42\t0\t0\t1234\t200\t300\t400\t500\t5678\t0\t10\t30\t60\t90\t"
    "2000-01-01T00:00:00Z\tThermo Fisher Scientific\tTest Orbitrap\tSN0000000\tsample.raw\n"
)

# 合成输出：安捷伦 7 谱数据。注意 RT 是**秒**：3..12 秒 = 0.05..0.2 分钟。
RUN_SUMMARY_AGILENT = (
    "MS1s\tZooms\tCharges\tMS1 PtsMean\tMS1 PtsMin\tMS1 PtsQ1\tMS1 PtsQ2\tMS1 PtsQ3\t"
    "MS1 PtsMax\tMinRT\tRT@25%BPI\tRT@50%BPI\tRT@75%BPI\tMaxRT\tTimestamp\tVendor\tModel\t"
    "Serial#\tFilename\n"
    "7\t0\t0\t400\t380\t390\t400\t410\t420\t3\t4\t5\t6\t12\t"
    "2000-01-01T00:00:00Z\tAgilent\tunknown\tSN0000001\tsample.d\n"
)

SPECTRUM_TABLE = (
    "# sample.raw\n"
    "index\tid\tevent\tanalyzer\tmsLevel\trt\tmzLow\tmzHigh\tbasePeakMZ\tbasePeakInt\tTIC\t"
    "charge\tprecursorMZ\tthermo_monoMZ\tfilterStringMZ\tionInjectionTime\n"
    "0\t0.1.1\t1\tUnknown\tms1\t0.07\t50\t500\t200.1000\t1000.00\t2000.00\t0\t"
    "0.0000\t0.0000\t0.0000\t5.0000\n"
    "1\t0.1.2\t1\tUnknown\tms1\t0.08\t50\t500\t200.1001\t1100.00\t2100.00\t0\t"
    "0.0000\t0.0000\t0.0000\t5.0000\n"
    "2\t0.2.1\t2\tFTMS\tms2\t0.09\t100\t500\t250.2000\t500.00\t1000.00\t2\t"
    "200.1000\t200.0995\t200.10\t10.0000\n"
)


class RunSummaryTests(unittest.TestCase):
    def test_parses_thermo_summary_and_converts_seconds_to_minutes(self) -> None:
        summary = parse_run_summary(RUN_SUMMARY_THERMO)

        self.assertEqual(summary["vendor"], "Thermo Fisher Scientific")
        self.assertEqual(summary["model"], "Test Orbitrap")
        self.assertEqual(summary["serialNumber"], "SN0000000")
        self.assertEqual(summary["acquiredTime"], "2000-01-01T00:00:00Z")
        self.assertEqual(summary["ms1Count"], 42)
        self.assertEqual(summary["ms1PointsMean"], 1234.0)
        # RT 原样保留为秒，同时给出分钟。
        self.assertEqual(summary["rtEndS"], 90.0)
        self.assertAlmostEqual(summary["rtEndMin"], 90.0 / 60.0)

    def test_agilent_summary_confirms_the_seconds_interpretation(self) -> None:
        # 这份合成数据的 RT 是 0.05–0.2 分钟；若 msaccess 给的是分钟，
        # 这里的换算就会得出 0.2 小时这种明显错误的结果。
        summary = parse_run_summary(RUN_SUMMARY_AGILENT)

        self.assertEqual(summary["ms1Count"], 7)
        self.assertEqual(summary["rtStartS"], 3.0)
        self.assertEqual(summary["rtEndS"], 12.0)
        self.assertAlmostEqual(summary["rtStartMin"], 0.05)
        self.assertAlmostEqual(summary["rtEndMin"], 0.2, places=3)

    def test_empty_output_is_rejected(self) -> None:
        with self.assertRaises(MsError) as caught:
            parse_run_summary("")

        self.assertEqual(caught.exception.code, "MSACCESS_BAD_OUTPUT")

    def test_header_only_output_is_rejected(self) -> None:
        with self.assertRaises(MsError):
            parse_run_summary("MS1s\tVendor\n")


class SpectrumTableTests(unittest.TestCase):
    def test_counts_every_spectrum_and_groups_by_ms_level(self) -> None:
        # 关键点：run_summary 只报 MS1 数，这张表对含 MS2 的数据也完整。
        table = parse_spectrum_table(SPECTRUM_TABLE)

        self.assertEqual(table["spectrumCount"], 3)
        self.assertEqual(table["byMsLevel"], {"1": 2, "2": 1})
        self.assertEqual(table["analyzers"], ["FTMS", "Unknown"])

    def test_comment_line_is_ignored(self) -> None:
        table = parse_spectrum_table(SPECTRUM_TABLE)

        # 3 行数据 / 2 行 MS1 —— 注释行没有被算成一条谱。
        self.assertEqual(table["byMsLevel"]["1"], 2)

    def test_rt_range_is_reported_in_both_units(self) -> None:
        table = parse_spectrum_table(SPECTRUM_TABLE)

        self.assertAlmostEqual(table["rtStartS"], 0.07)
        self.assertAlmostEqual(table["rtEndS"], 0.09)
        self.assertAlmostEqual(table["rtStartMin"], 0.07 / 60.0)

    def test_empty_output_is_rejected(self) -> None:
        with self.assertRaises(MsError) as caught:
            parse_spectrum_table("# only a comment\n")

        self.assertEqual(caught.exception.code, "MSACCESS_BAD_OUTPUT")

    def test_missing_optional_columns_do_not_crash(self) -> None:
        table = parse_spectrum_table("index\tid\n0\ta\n1\tb\n")

        self.assertEqual(table["spectrumCount"], 2)
        self.assertEqual(table["byMsLevel"], {})
        self.assertIsNone(table["rtStartS"])


class LiveThermoTests(unittest.TestCase):
    """对真实 Thermo .raw 跑一次 msaccess；数据不在时跳过。

    这是唯一能证明「msaccess 真的能读这份厂商数据」的测试，
    但它需要外部数据，所以按存在性跳过。
    """

    #: 放真实 .raw 的目录：会话工作区下的 ``test data/``，以及插件目录自己的 ``test data/``。
    DIRECTORIES = (
        Path(__file__).resolve().parents[3] / "test data",
        Path(__file__).resolve().parents[2] / "test data",
    )

    def _source(self) -> Path:
        """环境变量 ``DSH_MS_LIVE_RAW`` 优先；否则找第一个 ``.raw``，都没有就跳过。

        刻意不写死文件名：样品名属于采集者，不该进仓库。这里只要求"某个 ``.raw``"。
        """
        pinned = os.environ.get("DSH_MS_LIVE_RAW")
        if pinned:
            return Path(pinned).expanduser()
        for directory in self.DIRECTORIES:
            if not directory.is_dir():
                continue
            for candidate in sorted(directory.glob("*.raw")):
                if candidate.is_file():
                    return candidate
        self.skipTest(f"缺少真实 Thermo 数据：{self.DIRECTORIES[0]}/*.raw")

    def test_spectrum_table_reports_consistent_counts(self) -> None:
        from ms_reader.msaccess import read_spectrum_table

        table = read_spectrum_table(self._source())

        self.assertGreater(table["spectrumCount"], 0)
        self.assertTrue(table["byMsLevel"])
        self.assertIsNotNone(table["rtEndMin"])

    def test_run_summary_reports_the_instrument(self) -> None:
        from ms_reader.msaccess import read_run_summary

        summary = read_run_summary(self._source())

        self.assertTrue(summary["vendor"])
        self.assertTrue(summary["model"])
        self.assertIn("ms1Count", summary)


if __name__ == "__main__":
    unittest.main()
