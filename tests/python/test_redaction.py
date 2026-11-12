"""路径脱敏的回归测试。

边界分三层，各自钉住：**哪些字段脱**（数据描述）、**哪些不脱**（工作流句柄）、
**脱成什么**（保留文件名）。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401 - 把 python/ 放进 sys.path
from _fixtures import make_fake_d

from ms_reader.redaction import looks_like_path, redact_metadata, redact_path
from ms_reader.service import MsService

#: ``sample_info.xml`` 里带本机路径的几种真实写法（含一个数字键名的字段）。
SAMPLE_WITH_PATHS = """<?xml version="1.0"?>
<SampleInfo>
  <Field><Name>Sample Name</Name><Value>sample</Value></Field>
  <Field><Name>Method</Name><Value>C:\\data\\Methods\\method.m</Value></Field>
  <Field><Name>Data File</Name><Value>C:\\Users\\admin\\Desktop\\run.d</Value></Field>
  <Field><Name>41205749790</Name><Value>D:\\MassHunter\\GCMS\\15\\7000\\</Value></Field>
</SampleInfo>
"""


class PathDetectionTests(unittest.TestCase):
    def test_absolute_forms_are_recognised(self) -> None:
        for value in (
            r"D:\Projects\x.d",
            "C:/data/x.d",
            r"\\server\share\x.d",
            "/home/user/x.d",
            "file:///E:/data/x.d",
        ):
            self.assertTrue(looks_like_path(value), value)

    def test_plain_values_are_not_paths(self) -> None:
        for value in ("method.m", "TUNE.U", "5", "2000-01-01T00:00:00+08:00", "Dual AJS ESI"):
            self.assertFalse(looks_like_path(value), value)

    def test_redaction_keeps_the_file_name(self) -> None:
        self.assertEqual(redact_path("C:\\data\\Methods\\method.m"), "<redacted:method.m>")
        self.assertEqual(redact_path("C:/data/run.d"), "<redacted:run.d>")
        self.assertEqual(redact_path("\\\\server\\share\\x.d"), "<redacted:x.d>")
        self.assertEqual(redact_path("/home/user/x.d"), "<redacted:x.d>")
        self.assertEqual(redact_path("file:///E:/data/AcqData"), "<redacted:AcqData>")
        # 目录（尾部分隔符）也算：名字取最后一段。
        self.assertEqual(redact_path("D:\\MassHunter\\GCMS\\15\\7000\\"), "<redacted:7000>")


class MetadataRedactionTests(unittest.TestCase):
    def test_data_fields_are_redacted_and_workflow_paths_are_not(self) -> None:
        result = {
            "path": "E:\\data\\run.d",
            "outputDir": "E:\\data\\out",
            "sample": {"Method": "C:\\data\\methods\\method.m", "Sample Name": "sample"},
            "sampleFields": {
                "Data File": "C:\\Users\\admin\\Desktop\\run.d",
                "41205749790": "D:\\MassHunter\\GCMS\\15\\7000\\",
                "Sample Type": "Sample",
            },
            "acquisition": {
                "sourceFilesLocation": "file:///E:/data/run.d/AcqData",
                "sourceFiles": [
                    {"name": "A.raw", "location": "file:///E:/data/A.raw"},
                    {"name": "B.raw"},
                ],
            },
            "cachedMzml": {"path": "E:\\data\\out\\run.mzML"},
        }

        redact_metadata(result)

        self.assertEqual(result["sample"]["Method"], "<redacted:method.m>")
        self.assertEqual(result["sample"]["Sample Name"], "sample")
        self.assertEqual(result["sampleFields"]["Data File"], "<redacted:run.d>")
        self.assertEqual(result["sampleFields"]["41205749790"], "<redacted:7000>")
        self.assertEqual(result["sampleFields"]["Sample Type"], "Sample")
        self.assertEqual(
            result["acquisition"]["sourceFilesLocation"], "<redacted:AcqData>"
        )
        self.assertEqual(
            result["acquisition"]["sourceFiles"][0]["location"], "<redacted:A.raw>"
        )
        self.assertNotIn("location", result["acquisition"]["sourceFiles"][1])
        # 工作流句柄不动：下一步要靠它们。
        self.assertEqual(result["path"], "E:\\data\\run.d")
        self.assertEqual(result["outputDir"], "E:\\data\\out")
        self.assertEqual(result["cachedMzml"]["path"], "E:\\data\\out\\run.mzML")


class ProbeRedactionTests(unittest.TestCase):
    def _probe(self, root: Path, **kwargs: object) -> dict[str, object]:
        out = root / "out"
        return MsService().probe(root / "sample.d", output_dir=out, **kwargs)  # type: ignore[arg-type]

    def test_probe_redacts_paths_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, name="sample.d")
            (d_dir / "AcqData" / "sample_info.xml").write_text(
                SAMPLE_WITH_PATHS, encoding="utf-8"
            )

            result = self._probe(root, metadata_depth="full")

        self.assertEqual(result["sample"]["Method"], "<redacted:method.m>")
        self.assertEqual(result["sample"]["Data File"], "<redacted:run.d>")
        self.assertEqual(result["sampleFields"]["41205749790"], "<redacted:7000>")
        # 工作流路径仍是本机真实路径（模型下一步要用它）。
        self.assertTrue(str(result["path"]).endswith("sample.d"))
        self.assertNotIn("<redacted:", str(result["outputDir"]))

    def test_probe_can_be_asked_for_the_raw_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = make_fake_d(root, name="sample.d")
            (d_dir / "AcqData" / "sample_info.xml").write_text(
                SAMPLE_WITH_PATHS, encoding="utf-8"
            )

            result = self._probe(root, redact_paths=False)

        self.assertEqual(result["sample"]["Method"], "C:\\data\\Methods\\method.m")


class MethodSnapshotRedactionTests(unittest.TestCase):
    def test_the_snapshot_source_is_redacted(self) -> None:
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

            payload = json.loads(Path(result["methodJsonPath"]).read_text(encoding="utf-8"))
            self.assertTrue(payload["source"].startswith("<redacted:"))
            self.assertNotIn(str(root), payload["source"])


if __name__ == "__main__":
    unittest.main()
