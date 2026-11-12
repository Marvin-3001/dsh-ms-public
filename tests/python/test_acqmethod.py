"""``AcqMethod.xml``（方法报告）的回归测试：MS 参数与方法身份。

真实文件的扫描段参数藏在 ``MethodReport/SCICDevicesXml`` 里——一段**转义后的 XML**，
元素带默认命名空间。所以夹具也照这个形状写：``SCIC_MS1`` 是未转义的内嵌文档，
``acqmethod_xml()`` 把它转义进外壳。这样测的是与真实文件同一条解析路径。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401 - 把 python/ 放进 sys.path
from _fixtures import SCIC_AUTO_MS2, SCIC_MS1, acqmethod_xml, make_fake_d

from ms_reader.d_metadata import read_d_metadata
from ms_reader.method_metadata import read_method

_NO_COLLISION_ENERGY = SCIC_MS1.replace(
    "<SectionInfo><Name>Collision Energy</Name><ID>CollisionEnergy</ID><Value>0</Value>"
    "<ParentID>ScanSegment_1</ParentID><ParentName>Scan Segments</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>",
    "",
)


class AcqMethodTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _method(self, **kwargs: object) -> dict[str, object]:
        return read_method(make_fake_d(self.root, **kwargs) / "AcqData")[0]  # type: ignore[arg-type]

    def test_reads_the_ms_parameters_and_identity(self) -> None:
        method = self._method()

        self.assertEqual(method["msStatus"], "parsed")
        ms = method["ms"]
        self.assertEqual(ms["experimentType"], "MS")
        self.assertEqual(ms["ionizationMode"], "Dual AJS ESI")
        self.assertEqual(
            ms["centroidThresholds"],
            {"ms1Abs": 200.0, "ms1RelPercent": 0.01, "ms2Abs": 5.0, "ms2RelPercent": 0.01},
        )
        self.assertEqual(ms["source"]["gasTempC"], 320.0)
        self.assertEqual(ms["source"]["gasFlowLPerMin"], 8.0)
        self.assertEqual(ms["source"]["vcapV"], 4000.0)
        self.assertEqual(ms["source"]["nozzleV"], 1000.0)
        self.assertEqual(ms["source"]["fragmentorV"], 175.0)

        experiment = ms["experiments"][0]
        self.assertEqual(experiment["mode"], "MS1")
        self.assertEqual(experiment["timeSegment"], 1)
        self.assertEqual(experiment["polarity"], "Positive")
        self.assertEqual(experiment["collisionEnergyV"], 0.0)
        self.assertEqual(experiment["scan"]["rangeMz"], [100.0, 1000.0])
        self.assertEqual(experiment["scan"]["scanRateHz"], 1.0)
        self.assertNotIn("msms", experiment)

        identity = method["identity"]
        self.assertEqual(identity["name"], "test method.m")
        self.assertEqual(identity["version"], "5.0")
        self.assertEqual(identity["estimatedRunTimeMin"], 13.0)
        self.assertEqual(identity["operator"], "user")

        provenance = method["provenance"]
        self.assertIn("AcqMethod.xml", provenance)
        self.assertEqual(len(provenance["AcqMethod.xml"]["sha256"]), 64)

    def test_an_automs2_method_keeps_ms_and_msms_ranges(self) -> None:
        # AutoMS2 不是"平铺的 CE=0"：MS 与 MS/MS 各有范围与速率，CE 是固定值。
        method = self._method(acqmethod_body=acqmethod_xml(SCIC_AUTO_MS2))

        experiment = method["ms"]["experiments"][0]
        self.assertEqual(experiment["mode"], "AutoMS2")
        self.assertEqual(experiment["scan"]["rangeMz"], [100.0, 1000.0])
        self.assertEqual(experiment["scan"]["scanRateHz"], 1.0)
        msms = experiment["msms"]
        self.assertEqual(msms["rangeMz"], [20.0, 150.0])
        self.assertEqual(msms["scanRateHz"], 4.0)
        self.assertEqual(msms["isolationWidth"], "Narrow")
        self.assertEqual(msms["collisionEnergy"], {"mode": "fixed", "eV": 10.0})
        self.assertEqual(
            msms["precursor"],
            {
                "maxPerCycle": 3.0,
                "absThreshold": 1000.0,
                "relThresholdPercent": 0.01,
                "massErrorTolerancePpm": 20.0,
            },
        )

    def test_no_collision_energy_row_means_no_collision_energy_key(self) -> None:
        # 真实的 2D 方法里扫描段就没有 CE 这一行：不能凭空给 0。
        method = self._method(acqmethod_body=acqmethod_xml(_NO_COLLISION_ENERGY))

        self.assertNotIn("collisionEnergyV", method["ms"]["experiments"][0])

    def test_a_missing_acqmethod_is_missing_without_a_warning(self) -> None:
        # GC 的那一代本来就没有 AcqMethod.xml：状态要说清楚，但别喊。
        method, warnings = read_method(
            make_fake_d(self.root, with_acqmethod=False) / "AcqData"
        )

        self.assertEqual(method["msStatus"], "missing")
        self.assertFalse(any("AcqMethod" in item for item in warnings))

    def test_a_corrupt_acqmethod_is_unparsed_with_a_warning(self) -> None:
        method, warnings = read_method(
            make_fake_d(self.root, acqmethod_body="<broken") / "AcqData"
        )

        self.assertEqual(method["msStatus"], "unparsed")
        self.assertTrue(any("AcqMethod.xml" in item for item in warnings), warnings)

    def test_an_acqmethod_without_scan_sections_is_unsupported(self) -> None:
        method, warnings = read_method(
            make_fake_d(
                self.root, acqmethod_body=acqmethod_xml("<NewDataSet/>")
            )
            / "AcqData"
        )

        self.assertEqual(method["msStatus"], "unsupported")
        self.assertNotIn("ms", method)
        self.assertTrue(any("扫描" in item for item in warnings), warnings)

    def test_the_identity_does_not_carry_the_full_method_path(self) -> None:
        method = self._method()

        blob = json.dumps(method, ensure_ascii=False)
        self.assertNotIn("C:\\\\data\\\\methods", blob)
        self.assertEqual(method["identity"]["name"], "test method.m")

    def test_the_ms_block_reaches_read_d_metadata(self) -> None:
        metadata = read_d_metadata(make_fake_d(self.root))

        self.assertEqual(metadata["method"]["msStatus"], "parsed")
        self.assertEqual(metadata["method"]["ms"]["experimentType"], "MS")
        self.assertEqual(metadata["method"]["status"], "parsed")
        self.assertEqual(metadata["warnings"], [])


if __name__ == "__main__":
    unittest.main()
