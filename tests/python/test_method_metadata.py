"""``.d`` 方法参数（LC 泵 / 柱温箱 / 自动进样器）的回归测试。

形状照真实文件：方法文件在 ``AcqData/<方法名>.m/`` 下，每个模块 XML 都带一段转义后的
``ConfigurationXml``（真文件里那里写着序列号与内网 IP）。所以这里除了读值，还要钉住
"不把那段整块回传"这条边界。
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401 - 把 python/ 放进 sys.path
from _fixtures import make_fake_d

from ms_reader.d_metadata import read_d_metadata
from ms_reader.method_metadata import METHOD_STATUSES, read_method

#: 真实文件里这段是转义后的设备配置，同时带序列号与内网 IP。
_SENSITIVE = ("10.0.0.1", "10.0.0.2", "SerialNumber")


class MethodMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _acq(self, **kwargs: object) -> Path:
        return make_fake_d(self.root, **kwargs) / "AcqData"  # type: ignore[arg-type]

    def _method_dir(self, acq: Path) -> Path:
        return acq / "test method.m"

    def test_reads_the_pump_gradient_and_flow(self) -> None:
        method, warnings = read_method(self._acq())

        self.assertEqual(method["status"], "parsed")
        self.assertEqual(method["directory"], "test method.m")
        pump = method["lc"]["pump"]
        self.assertEqual(pump["flowMlPerMin"], 0.4)
        self.assertEqual(pump["gradientStatus"], "parsed")
        self.assertEqual(
            [entry["timeMin"] for entry in pump["gradient"]["timetable"]],
            [1.0, 9.0],
        )
        self.assertEqual(
            pump["gradient"]["timetable"][0],
            {"timeMin": 1.0, "A": 85.0, "B": 15.0, "C": 0.0, "D": 0.0},
        )
        # 初始组成来自 Percentage，不是时间表第一条（第一条常在 1 min）。
        self.assertEqual(pump["gradient"]["initial"], {"A": 85.0, "B": 15.0})
        self.assertEqual(pump["solvents"], {"A": "H2O", "B": "MeOH"})
        self.assertEqual(pump["stopTimeMin"], 13.0)
        self.assertEqual(pump["postTimeMode"], "Off")
        self.assertEqual(pump["pressureLimit"], {"low": 0.0, "high": 600.0})
        self.assertEqual(pump["pressureUnit"], "bar")
        self.assertEqual(pump["maxFlowRamp"], 100.0)
        self.assertEqual(warnings, [])
        self.assertIn(method["status"], METHOD_STATUSES)

    def test_an_empty_timetable_is_reported_as_absent_not_empty(self) -> None:
        acq = self._acq()
        pump_file = self._method_dir(acq) / "BinPump_1.xml"
        body = pump_file.read_text(encoding="utf-8")
        body = re.sub(r"<Timetable>.*?</Timetable>", "<Timetable />", body, flags=re.S)
        pump_file.write_text(body, encoding="utf-8")

        method, _ = read_method(acq)

        pump = method["lc"]["pump"]
        self.assertEqual(pump["gradientStatus"], "absent")
        # "没有梯度表"不等于"梯度为空"：不给一个空的 gradient。
        self.assertNotIn("gradient", pump)

    def test_reads_the_column_and_the_autosampler(self) -> None:
        method, _ = read_method(self._acq())

        column = method["lc"]["column"]
        self.assertEqual(column["leftTempC"], 30.0)
        self.assertEqual(column["rightTempC"], 30.0)
        self.assertEqual(column["controlMode"], "TemperatureSet")
        self.assertEqual(column["equilibrationMin"], 0.0)

        sampler = method["lc"]["autosampler"]
        self.assertEqual(sampler["injectionVolumeUl"], 2.0)
        self.assertEqual(sampler["injectionMode"], "NeedleWash")
        self.assertEqual(sampler["washTime"], 3.0)
        self.assertEqual(sampler["needleWashLocation"], "FlushPort")
        self.assertEqual(sampler["drawSpeed"], 200.0)
        self.assertEqual(sampler["ejectSpeed"], 400.0)
        # 定量环/注射器体积只在 ConfigurationXml 里：按白名单取两个数，其余丢弃。
        self.assertEqual(sampler["syringeVolumeUl"], 100.0)
        self.assertEqual(sampler["loopVolumeUl"], 100.0)

    def test_the_sensitive_device_config_is_not_copied_into_the_result(self) -> None:
        method, _ = read_method(self._acq())

        blob = json.dumps(method, ensure_ascii=False)
        for marker in _SENSITIVE:
            self.assertNotIn(marker, blob)

    def test_a_missing_method_directory_is_reported(self) -> None:
        acq = self._acq(with_method=False)

        method, warnings = read_method(acq)

        # LC 那半缺失，但 AcqMethod.xml 还在：两半分开记账。
        self.assertEqual(method["status"], "missing")
        self.assertEqual(method["msStatus"], "parsed")
        self.assertTrue(any("没有方法目录" in item for item in warnings), warnings)

    def test_a_directory_without_module_xml_is_unsupported(self) -> None:
        # GC 的方法目录就是这种：有 ``method.m/``，但里面是 acqmeth.txt 之类的另一套。
        acq = self._acq(with_method=False)
        directory = acq / "method.m"
        directory.mkdir()
        (directory / "acqmeth.txt").write_text("instrument params", encoding="utf-8")

        method, warnings = read_method(acq)

        self.assertEqual(method["status"], "unsupported")
        self.assertEqual(method["directory"], "method.m")
        self.assertNotIn("lc", method)
        self.assertTrue(any("模块 XML" in item for item in warnings), warnings)

    def test_a_partial_method_says_which_part_is_missing(self) -> None:
        acq = self._acq()
        method_dir = self._method_dir(acq)
        (method_dir / "TCC_1.xml").unlink()
        (method_dir / "ALS_1.xml").unlink()

        method, warnings = read_method(acq)

        self.assertEqual(method["status"], "partial")
        self.assertIn("pump", method["lc"])
        self.assertNotIn("column", method["lc"])
        self.assertNotIn("autosampler", method["lc"])
        self.assertTrue(any("column" in item and "autosampler" in item for item in warnings), warnings)

    def test_an_unreadable_module_is_unparsed_not_unsupported(self) -> None:
        acq = self._acq()
        for name in ("BinPump_1.xml", "TCC_1.xml", "ALS_1.xml"):
            (self._method_dir(acq) / name).write_text("<broken", encoding="utf-8")

        method, warnings = read_method(acq)

        self.assertEqual(method["status"], "unparsed")
        self.assertTrue(any("解析失败" in item for item in warnings), warnings)

    def test_the_file_hashes_change_when_a_method_file_changes(self) -> None:
        acq = self._acq()
        first, _ = read_method(acq)
        before = first["provenance"]["ALS_1.xml"]["sha256"]

        path = self._method_dir(acq) / "ALS_1.xml"
        body = path.read_text(encoding="utf-8").replace(
            "<WashTime>3</WashTime>", "<WashTime>4</WashTime>"
        )
        path.write_text(body, encoding="utf-8")

        second, _ = read_method(acq)

        self.assertNotEqual(second["provenance"]["ALS_1.xml"]["sha256"], before)
        self.assertEqual(second["lc"]["autosampler"]["washTime"], 4.0)
        # 只留身份需要的两项：mtime 不是方法的修改时间（那个在方法报告里），白占预算。
        self.assertEqual(
            set(second["provenance"]["ALS_1.xml"]), {"sizeBytes", "sha256"}
        )

    def test_timetable_steps_that_are_not_composition_are_counted_not_listed(self) -> None:
        # 只改流速的台阶不是梯度点：不塞进 timetable，但也不静默丢掉。
        acq = self._acq()
        pump_file = self._method_dir(acq) / "BinPump_1.xml"
        body = pump_file.read_text(encoding="utf-8").replace(
            "</Timetable>",
            "  <TimetableEntry><Time>5</Time><Flow>0.5</Flow></TimetableEntry>\n  </Timetable>",
        )
        pump_file.write_text(body, encoding="utf-8")

        method, _ = read_method(acq)

        pump = method["lc"]["pump"]
        self.assertEqual(pump["otherTimetableEntries"], 1)
        self.assertEqual(len(pump["gradient"]["timetable"]), 2)

    def test_a_second_pump_file_is_hashed_but_not_parsed(self) -> None:
        acq = self._acq()
        source = self._method_dir(acq) / "BinPump_1.xml"
        shutil.copyfile(source, self._method_dir(acq) / "BinPump_2.xml")

        method, warnings = read_method(acq)

        self.assertEqual(method["status"], "parsed")
        self.assertTrue(any("2 份" in item for item in warnings), warnings)
        self.assertIn("BinPump_2.xml", method["provenance"])
        self.assertIn("BinPump_1.xml", method["provenance"])

    def test_the_method_block_is_wired_into_read_d_metadata(self) -> None:
        metadata = read_d_metadata(make_fake_d(self.root))

        self.assertEqual(metadata["method"]["status"], "parsed")
        self.assertEqual(metadata["method"]["lc"]["pump"]["flowMlPerMin"], 0.4)
        self.assertEqual(metadata["warnings"], [])

    def test_a_missing_method_is_a_warning_on_the_metadata(self) -> None:
        metadata = read_d_metadata(make_fake_d(self.root, with_method=False))

        self.assertEqual(metadata["method"]["status"], "missing")
        self.assertTrue(
            any("方法目录" in item for item in metadata["warnings"]),
            metadata["warnings"],
        )


if __name__ == "__main__":
    unittest.main()
