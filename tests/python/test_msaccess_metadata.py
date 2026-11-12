"""``msaccess -x metadata`` / ``run_summary`` 的解析测试。

文本是**按真实输出的层级与行形构造**的（键、缩进、重复的 ``cvParam``/``sourceFile``、
末尾那行没有冒号的 ``dataProcessingList``），值全部用中性占位——真实 dump 里带着本机
路径与序列号，不进仓库。
"""

from __future__ import annotations

import unittest

import _bootstrap  # noqa: F401

from ms_reader.errors import MsError
from ms_reader.msaccess import parse_metadata, parse_run_summary

METADATA = """fileDescription:
  fileContent:
    cvParam: MS1 spectrum
  sourceFileList: 
    sourceFile:
      id: SF1
      name: sample.raw
      location: file:///C:/data
      cvParam: Thermo nativeID format
      cvParam: Thermo RAW format
      cvParam: SHA-1
sampleList:
  sample:
    id: sample
    name: 
    cvParam: sample name, sample
instrumentConfigurationList:
  instrumentConfiguration:
    id: IC1
    referenceableParamGroupRef: CommonInstrumentParams
    componentList:
      source: 
        order: 1
        cvParam: electrospray ionization
        cvParam: electrospray inlet
      analyzer: 
        order: 2
        cvParam: quadrupole
      analyzer: 
        order: 3
        cvParam: orbitrap
      detector: 
        order: 4
        cvParam: inductive detector
    softwareRef: Xcalibur
softwareList:
  software:
    id: Xcalibur
    version: 5.0
    cvParam: Xcalibur
  software:
    id: pwiz
    version: 3.0
    cvParam: ProteoWizard software
dataProcessingList
"""

SUMMARY_HEADER = (
    "Filename\tTimestamp\tVendor\tModel\tSerial#\tMS1s\tZooms\tCharges\t"
    "MS1 PtsMean\tMS1 PtsMin\tMS1 PtsQ1\tMS1 PtsQ2\tMS1 PtsQ3\tMS1 PtsMax\t"
    "MinRT\tRT@25%BPI\tRT@50%BPI\tRT@75%BPI\tMaxRT\n"
)
SUMMARY_ROW = (
    "sample.raw\t2000-01-01T00:00:00Z\tVendor X\tModel X\tSN0000000\t100\t0\t0\t"
    "1000\t100\t800\t900\t950\t2000\t0\t120\t240\t360\t600\n"
)


class MetadataParseTests(unittest.TestCase):
    def test_reads_the_file_header_fields(self) -> None:
        parsed = parse_metadata(METADATA)

        self.assertEqual(parsed["ionization"], ["electrospray ionization"])
        # 两个 analyzer 都要在，顺序原样。
        self.assertEqual(parsed["analyzers"], ["quadrupole", "orbitrap"])
        self.assertEqual(parsed["detector"], "inductive detector")
        self.assertEqual(parsed["sampleName"], "sample")
        self.assertEqual(
            parsed["software"],
            [
                {"name": "Xcalibur", "version": "5.0"},
                {"name": "ProteoWizard software", "version": "3.0"},
            ],
        )
        # 只有 "MS1 spectrum" 时没有 centroid/profile 形态标志；但"文件自报的级数"
        # 是事实，要留下来——它让"有没有 MS2"在转换之前就能回答。
        self.assertEqual(parsed["fileContent"], {"msLevelsDeclared": [1]})
        self.assertEqual(parsed["sourceFiles"][0]["name"], "sample.raw")
        self.assertEqual(parsed["provenance"]["ionization"], "msaccess:metadata")

    def test_file_content_keeps_the_declared_ms_levels(self) -> None:
        parsed = parse_metadata(
            METADATA.replace(
                "    cvParam: MS1 spectrum",
                "    cvParam: MS1 spectrum\n    cvParam: MSn spectrum",
            )
        )

        # `MSn` 只说"≥2 级"，记成 2；具体几级由转换后的逐谱 msLevel 给出。
        self.assertEqual(parsed["fileContent"]["msLevelsDeclared"], [1, 2])

    def test_the_inlet_is_not_an_ionization_family(self) -> None:
        parsed = parse_metadata(METADATA)

        self.assertNotIn("electrospray inlet", parsed["ionization"])

    def test_a_microelectrospray_source_is_not_dropped(self) -> None:
        parsed = parse_metadata(
            METADATA.replace("cvParam: electrospray ionization", "cvParam: microelectrospray")
        )

        self.assertEqual(parsed["ionization"], ["microelectrospray"])

    def test_a_file_without_a_sample_records_no_sample(self) -> None:
        parsed = parse_metadata(METADATA.replace("    cvParam: sample name, sample\n", ""))

        self.assertNotIn("sampleName", parsed)

    def test_empty_output_is_an_error(self) -> None:
        with self.assertRaises(MsError) as caught:
            parse_metadata("")

        self.assertEqual(caught.exception.code, "MSACCESS_BAD_OUTPUT")


class RunSummaryColumnsTests(unittest.TestCase):
    def test_all_nineteen_columns_are_available(self) -> None:
        parsed = parse_run_summary(SUMMARY_HEADER + SUMMARY_ROW)

        self.assertEqual(parsed["chargeCount"], 0)
        self.assertEqual(parsed["ms1PointsMin"], 100.0)
        self.assertEqual(parsed["ms1PointsQ1"], 800.0)
        self.assertEqual(parsed["ms1PointsQ2"], 900.0)
        self.assertEqual(parsed["ms1PointsQ3"], 950.0)
        # RT 分位原样是秒；同时有分钟的那两个键只给起止。
        self.assertEqual(parsed["rtAt25PercentBpiS"], 120.0)
        self.assertEqual(parsed["rtAt50PercentBpiS"], 240.0)
        self.assertEqual(parsed["rtAt75PercentBpiS"], 360.0)
        self.assertEqual(parsed["rtStartMin"], 0.0)
        self.assertAlmostEqual(parsed["rtEndMin"], 10.0)


if __name__ == "__main__":
    unittest.main()
