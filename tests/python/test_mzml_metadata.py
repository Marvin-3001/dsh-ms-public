"""mzML 文件头元数据读取的回归测试。

两层：**合成的 XML**（形状照真实文件的元素顺序与属性写，值用中性占位）钉住解析规则；
一两个用例直接对 ``read_mzml_metadata`` 的边界（无头、坏 XML、不联网）下断言。
真实文件的端到端验收在 ``docs/dsh-ms-nist/`` 的方案文档 §9 里记，不进测试——
测试数据不含第三方样品。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401

from ms_reader import mzml_metadata
from ms_reader.mzml_metadata import read_mzml_metadata

#: 一份最小的 mzML 头：机型/序列号写在**被引用**的 param group 里（Thermo 的真实形状），
#: source 下同时有 ionization 与 inlet（inlet 不算电离）。
HEADER = """<?xml version="1.0" encoding="utf-8"?>
<indexedmzML xmlns="http://psi.hupo.org/ms/mzml">
 <mzML version="1.1.0">
  <cvList count="1"><cv id="MS" version="4.1.79"/></cvList>
  <fileDescription>
   <fileContent>
    <cvParam accession="MS:1000579" name="MS1 spectrum" value=""/>
    <cvParam accession="MS:1000127" name="centroid spectrum" value=""/>
   </fileContent>
   <sourceFileList count="2">
    <sourceFile id="SF1" name="sample.raw" location="file:///C:/data">
     <cvParam accession="MS:1000768" name="Thermo nativeID format" value=""/>
     <cvParam accession="MS:1000563" name="Thermo RAW format" value=""/>
     <cvParam accession="MS:1000569" name="SHA-1" value="0000"/>
    </sourceFile>
    <sourceFile id="SF2" name="extra.raw" location="file:///C:/data"/>
   </sourceFileList>
  </fileDescription>
  <referenceableParamGroupList count="1">
   <referenceableParamGroup id="G">
    <userParam name="instrument model" value="Model X"/>
    <cvParam accession="MS:1000529" name="instrument serial number" value="SN0000000"/>
   </referenceableParamGroup>
  </referenceableParamGroupList>
  <sampleList count="1">
   <sample id="S" name=""><cvParam accession="MS:1000002" name="sample name" value="sample"/></sample>
  </sampleList>
  <softwareList count="1">
   <software id="sw" version="1.0"><cvParam accession="MS:1000615" name="ProteoWizard software" value=""/></software>
  </softwareList>
  <instrumentConfigurationList count="1">
   <instrumentConfiguration id="IC1">
    <referenceableParamGroupRef ref="G"/>
    <componentList count="3">
     <source order="1">
      <cvParam accession="MS:1000073" name="electrospray ionization" value=""/>
      <cvParam accession="MS:1000057" name="electrospray inlet" value=""/>
     </source>
     <analyzer order="2"><cvParam accession="MS:1000081" name="quadrupole" value=""/></analyzer>
     <detector order="3"><cvParam accession="MS:1000624" name="inductive detector" value=""/></detector>
    </componentList>
    <softwareRef ref="sw"/>
   </instrumentConfiguration>
  </instrumentConfigurationList>
  <dataProcessingList count="1">
   <dataProcessing id="dp">
    <processingMethod order="0" softwareRef="sw">
     <cvParam accession="MS:1000544" name="Conversion to mzML" value=""/>
    </processingMethod>
   </dataProcessing>
  </dataProcessingList>
  <run id="r" startTimeStamp="2026-01-01T00:00:00Z" defaultSourceFileRef="SF1"/>
 </mzML>
</indexedmzML>
"""


class MzmlMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _read(self, body: str = HEADER) -> dict[str, object]:
        path = self.root / "sample.mzML"
        path.write_text(body, encoding="utf-8")
        return read_mzml_metadata(path)

    def test_reads_the_header_fields(self) -> None:
        result = self._read()
        acquisition = result["acquisition"]

        self.assertEqual(acquisition["instrumentModel"], "Model X")
        self.assertEqual(acquisition["instrumentSerial"], "SN0000000")
        # inlet 不是电离方式：只有 electrospray ionization。
        self.assertEqual(acquisition["ionization"], ["electrospray ionization"])
        self.assertEqual(acquisition["analyzers"], ["quadrupole"])
        self.assertEqual(acquisition["detector"], "inductive detector")
        self.assertEqual(acquisition["sample"], {"name": "sample"})
        self.assertEqual(
            acquisition["software"],
            [{"name": "ProteoWizard software", "version": "1.0"}],
        )
        self.assertEqual(acquisition["acquiredAt"], "2026-01-01T00:00:00Z")
        self.assertEqual(
            acquisition["fileContent"],
            {"centroid": True, "msLevelsDeclared": [1]},
        )
        # 两个 sourceFile 都要在；"源文件"取 run 声明的那一个，而不是列表第一个以外的猜。
        self.assertEqual(len(acquisition["sourceFiles"]), 2)
        self.assertEqual(acquisition["defaultSourceFile"], "sample.raw")
        self.assertEqual(acquisition["sourceFileFormat"], "Thermo RAW format")
        self.assertEqual(acquisition["dataProcessing"], ["Conversion to mzML"])
        self.assertEqual(result["warnings"], [])
        # 每个字段都要能说出它来自哪个元素。
        provenance = acquisition["provenance"]
        self.assertEqual(provenance["instrumentSerial"], "mzml:referenceableParamGroup")
        self.assertEqual(provenance["ionization"], "mzml:instrumentConfiguration")

    def test_a_microelectrospray_source_is_an_ionization_family(self) -> None:
        # 真实 QTOF 文件的 source 写的是 `microelectrospray`：它不含 "ioniz"/"ionis"，
        # 只按那两个词匹配会把整个电离方式漏掉。
        body = HEADER.replace("electrospray ionization", "microelectrospray")

        acquisition = self._read(body)["acquisition"]

        self.assertEqual(acquisition["ionization"], ["microelectrospray"])

    def test_file_content_declares_the_ms_levels_it_mentions(self) -> None:
        # 文件自报的级数：`MSn spectrum` 只说"≥2 级"，记成 2。这条让"有没有 MS2"
        # 在转换之前就能回答；具体几级仍以逐谱 `msLevels` 为准。
        body = HEADER.replace(
            '<cvParam accession="MS:1000127" name="centroid spectrum" value=""/>',
            '<cvParam accession="MS:1000580" name="MSn spectrum" value=""/>'
            '<cvParam accession="MS:1000127" name="centroid spectrum" value=""/>',
        )

        acquisition = self._read(body)["acquisition"]

        self.assertEqual(acquisition["fileContent"]["msLevelsDeclared"], [1, 2])

    def test_a_header_without_instrument_configuration_reports_what_is_there(self) -> None:
        body = HEADER.replace(
            "  <instrumentConfigurationList count=\"1\">", "  <instrumentConfigurationList count=\"0\">"
        )
        # 把整段 IC 去掉，只留一个空列表。
        start = body.index('  <instrumentConfigurationList count="0">')
        end = body.index("</instrumentConfigurationList>") + len("</instrumentConfigurationList>")
        body = body[:start] + body[end:]

        result = self._read(body)
        acquisition = result["acquisition"]

        # 缺的键不出现——null 会被读成"测出来是空"。
        self.assertNotIn("instrumentModel", acquisition)
        self.assertNotIn("ionization", acquisition)
        self.assertNotIn("analyzers", acquisition)
        # 其余字段照常读到。
        self.assertEqual(acquisition["acquiredAt"], "2026-01-01T00:00:00Z")
        # 键不出现还不够：要说明是**文件没写 IC**，而不是"没读"。
        self.assertTrue(
            any("没有 instrumentConfiguration" in item and "文件没写" in item for item in result["warnings"]),
            result["warnings"],
        )

    def test_an_instrument_configuration_without_a_model_says_so(self) -> None:
        # IC 在、但里面没有一条是机型：键不出现是对的，但必须交代"读不出"的原因。
        body = HEADER.replace(
            '<referenceableParamGroupRef ref="G"/>',
            '<cvParam accession="MS:1000000" name="some parameter" value=""/>',
        )

        with patch.object(mzml_metadata, "_model_accessions", return_value=(set(), None)):
            result = self._read(body)

        self.assertNotIn("instrumentModel", result["acquisition"])
        self.assertTrue(
            any(
                "instrumentConfiguration 在文件里" in item
                and "没有可识别的机型参数" in item
                for item in result["warnings"]
            ),
            result["warnings"],
        )

    def test_a_missing_ontology_does_not_claim_the_file_is_empty(self) -> None:
        # 本体缓存缺失时只能按名称匹配；这时**不能**同时说"文件里没写这些元素"。
        body = HEADER.replace(
            '<referenceableParamGroupRef ref="G"/>',
            '<cvParam accession="MS:1003095" name="Model Y" value=""/>',
        )

        with patch.object(mzml_metadata, "_cached_obo", return_value=None):
            result = self._read(body)

        self.assertNotIn("instrumentModel", result["acquisition"])
        joined = " | ".join(result["warnings"])
        self.assertIn("本体", joined)
        self.assertIn("按名称匹配没有命中", joined)
        # 反面：这句话与"文件没写"互斥，不能同时出现。
        self.assertNotIn("文件本身没写", joined)
        self.assertNotIn("文件没写这些元素", joined)

    def test_header_elements_that_are_all_unrecognised_are_not_called_absent(self) -> None:
        # 元素都在、但一项都认不出来：这是"读不出"，不是"文件没写"。
        body = (
            '<?xml version="1.0"?><indexedmzML xmlns="http://psi.hupo.org/ms/mzml"><mzML version="1.1.0">'
            "<fileDescription><fileContent>"
            '<cvParam accession="MS:1000000" name="some other content" value=""/>'
            "</fileContent></fileDescription>"
            '<softwareList count="1"><software/></softwareList>'
            '<run id="r"/></mzML></indexedmzML>'
        )

        result = self._read(body)

        self.assertEqual(result["acquisition"], {})
        joined = " | ".join(result["warnings"])
        self.assertIn("确实有", joined)
        self.assertIn("不是文件没写", joined)
        self.assertNotIn("文件本身没写", joined)

    def test_a_header_with_no_metadata_at_all_warns_that_it_is_the_file(self) -> None:
        body = (
            '<?xml version="1.0"?><indexedmzML xmlns="http://psi.hupo.org/ms/mzml">'
            '<mzML version="1.1.0"><run id="r"/></mzML></indexedmzML>'
        )

        result = self._read(body)

        self.assertEqual(result["acquisition"], {})
        self.assertTrue(
            any("文件本身没写" in item for item in result["warnings"]),
            result["warnings"],
        )

    def test_a_broken_document_is_reported_not_raised(self) -> None:
        result = self._read("<indexedmzML><mzML>")

        self.assertEqual(result["acquisition"], {})
        self.assertTrue(any("无法解析" in item for item in result["warnings"]))

    def test_the_ontology_is_never_downloaded(self) -> None:
        # 缓存里没有的版本 → 解析结果为 None（调用方据此退回名称匹配），
        # 而且这里必须**不构造** OboTranslator（它会在缓存缺失时联网）。
        with patch.object(mzml_metadata, "_cached_obo", return_value=None), patch(
            "pymzml.obo.OboTranslator.from_cache"
        ) as from_cache:
            resolved = mzml_metadata._resolved_obo_version("9.9.999")

        self.assertIsNone(resolved)
        from_cache.assert_not_called()

    def test_a_cached_version_is_reused(self) -> None:
        with patch.object(
            mzml_metadata,
            "_cached_obo",
            side_effect=lambda version: Path("/cache") if version == "4.1.79" else None,
        ):
            self.assertEqual(mzml_metadata._resolved_obo_version("9.9.999"), "4.1.79")


if __name__ == "__main__":
    unittest.main()
