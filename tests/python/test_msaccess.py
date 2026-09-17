"""msaccess 输出解析的回归测试，以及一个可选的真实数据实测。

解析函数是纯函数，所以主要测试用**合成输出文本**驱动，
不需要起子进程也不需要厂商数据。
"""

from __future__ import annotations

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
    "42\t0\t0\t1234\t1680\t9949\t12154\t19959\t5678\t0\t477\t724\t1013\t90\t"
    "2000-01-01T00:00:00Z\tThermo Fisher Scientific\tTest Orbitrap\tSN0000000\t01.raw\n"
)

# 合成输出：安捷伦 7 谱数据。注意 RT 是**秒**：3..12 秒 = 0.05..0.2 分钟。
RUN_SUMMARY_AGILENT = (
    "MS1s\tZooms\tCharges\tMS1 PtsMean\tMS1 PtsMin\tMS1 PtsQ1\tMS1 PtsQ2\tMS1 PtsQ3\t"
    "MS1 PtsMax\tMinRT\tRT@25%BPI\tRT@50%BPI\tRT@75%BPI\tMaxRT\tTimestamp\tVendor\tModel\t"
    "Serial#\tFilename\n"
    "87\t0\t0\t180698\t180227\t180452\t180541\t180820\t181559\t3\t8\t11\t15\t89\t"
    "2000-01-01T00:00:00Z\tAgilent\tunknown\tSG1933E201\tsample.d\n"
)

SPECTRUM_TABLE = (
    "# 01.raw\n"
    "index\tid\tevent\tanalyzer\tmsLevel\trt\tmzLow\tmzHigh\tbasePeakMZ\tbasePeakInt\tTIC\t"
    "charge\tprecursorMZ\tthermo_monoMZ\tfilterStringMZ\tionInjectionTime\n"
    "0\t0.1.1\t1\tUnknown\tms1\t0.07\t50\t606\t185.1148\t49111244.00\t225859536.00\t0\t"
    "0.0000\t0.0000\t0.0000\t3.4516\n"
    "1\t0.1.2\t1\tUnknown\tms1\t0.08\t50\t606\t185.1147\t48000000.00\t220000000.00\t0\t"
    "0.0000\t0.0000\t0.0000\t3.4516\n"
    "2\t0.2.1\t2\tFTMS\tms2\t0.09\t100\t500\t250.1000\t1000.00\t2000.00\t2\t"
    "185.1148\t185.1145\t185.11\t10.0000\n"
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
        # 这份数据已知 RT 是 0.046–1.489 分钟；若 msaccess 给的是分钟，
        # 这里的换算就会得出 1.48 小时这种明显错误的结果。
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

    CANDIDATES = (
        Path(__file__).resolve().parents[3] / "test data" / "01.raw",
        Path(__file__).resolve().parents[2] / "test data" / "01.raw",
    )

    def _source(self) -> Path:
        for candidate in self.CANDIDATES:
            if candidate.is_file():
                return candidate
        self.skipTest(f"缺少真实 Thermo 数据：{self.CANDIDATES[0]}")

    def test_spectrum_table_matches_the_known_baseline(self) -> None:
        from ms_reader.msaccess import read_spectrum_table

        table = read_spectrum_table(self._source())

        self.assertEqual(table["spectrumCount"], 42)
        self.assertEqual(table["byMsLevel"], {"1": 42})
        # run_summary 的 MaxRT 是取整的秒（90 s = 1.5 min），
        # spectrum_table 是逐谱精确值（1440.52 s = 1.5 min），
        # 所以这里只比到 0.1 分钟：两个来源本就差一个取整。
        self.assertAlmostEqual(float(table["rtEndMin"]), 24.0, delta=0.1)

    def test_run_summary_reports_the_instrument(self) -> None:
        from ms_reader.msaccess import read_run_summary

        summary = read_run_summary(self._source())

        self.assertEqual(summary["vendor"], "Thermo Fisher Scientific")
        self.assertEqual(summary["model"], "Test Orbitrap")
        self.assertEqual(summary["ms1Count"], 42)


if __name__ == "__main__":
    unittest.main()
