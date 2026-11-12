"""``.d`` 元数据解析的回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401 - 把 python/ 放进 sys.path
from _fixtures import make_fake_d

from ms_reader.d_metadata import read_d_metadata
from ms_reader.errors import MsError

#: ``Devices.xml`` 的外壳；设备项由下面三个常量拼出来。
_DEVICES = """<?xml version="1.0" encoding="utf-8"?>
<Devices>
  <Version>1</Version>
  {devices}
</Devices>
"""

_DEVICE_MS = """  <Device DeviceID="1">
    <Name>SingleQuadrupole</Name>
    <DriverVersion>1.0.0.0</DriverVersion>
    <FirmwareVersion>1.2.3</FirmwareVersion>
    <ModelNumber>M1000</ModelNumber>
    <SerialNumber>SN0000000</SerialNumber>
    <Type>2</Type>
  </Device>"""

_DEVICE_PUMP = """  <Device DeviceID="1011">
    <Name>BinPump</Name>
    <ModelNumber>G7112B</ModelNumber>
    <SerialNumber>SN0000001</SerialNumber>
    <Type>31</Type>
  </Device>"""

_DEVICE_TCC = """  <Device DeviceID="1012">
    <Name>TCC</Name>
    <ModelNumber>G7116A</ModelNumber>
    <SerialNumber>SN0000002</SerialNumber>
    <Type>40</Type>
  </Device>"""

#: 真实文件里的字段名（``InstrumentName`` / ``OperatorName``），外加两个白名单外的字段。
_REAL_SAMPLE_INFO = """<?xml version="1.0"?>
<SampleInfo>
  <Field><Name>Sample Name</Name><Value>sample</Value></Field>
  <Field><Name>Sample Position</Name><Value>P1-A1</Value></Field>
  <Field><Name>InstrumentName</Name><Value>5977</Value></Field>
  <Field><Name>OperatorName</Name><Value>operator</Value></Field>
  <Field><Name>Inj Vol (ul)</Name><Value>2</Value></Field>
  <Field><Name>Dilution</Name><Value>1</Value></Field>
</SampleInfo>
"""

#: ``Contents.xml`` v3：没有 ``TotalRunDuration``，也没有 ``MedicalDevice``。
_CONTENTS_V3 = """<?xml version="1.0" encoding="utf-8"?>
<Contents>
  <Version>3</Version>
  <AcquiredTime>2000-01-01T00:00:00.0000000+00:00</AcquiredTime>
  <AcqStatus>2</AcqStatus>
  <InstrumentName>5977</InstrumentName>
  <LockedMode>0</LockedMode>
  <MeasurementType>2</MeasurementType>
  <SeparationTechnique>2</SeparationTechnique>
  <AcqSoftwareVersion>MassHunter GC/MS Acquisition 10.1.49</AcqSoftwareVersion>
</Contents>
"""

_SEQUENCE = """<?xml version="1.0"?>
<SequenceTableDataSet>
  <Sequence>
    <SampleName>sample</SampleName>
    <AcqMethodFileName>method.m</AcqMethodFileName>
    <InjectorVolume>2</InjectorVolume>
    <SampleType>Sample</SampleType>
    <Vial>1</Vial>
  </Sequence>
</SequenceTableDataSet>
"""


class DMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reads_scans_times_and_status(self) -> None:
        d_dir = make_fake_d(self.root, scans=87, start=0.0463, end=1.4885)

        metadata = read_d_metadata(d_dir)

        self.assertEqual(metadata["kind"], "agilent-d")
        self.assertEqual(metadata["scans"], 87)
        self.assertAlmostEqual(metadata["rtStartMin"], 0.0463)
        self.assertAlmostEqual(metadata["rtEndMin"], 1.4885)
        self.assertEqual(metadata["acqStatus"], "complete")
        self.assertEqual(metadata["instrument"], "QTOF")
        self.assertEqual(metadata["separationTechnique"], "lc")
        self.assertAlmostEqual(metadata["runDurationS"], 129.73)
        self.assertTrue(metadata["hasProfileData"])
        self.assertTrue(metadata["hasPeakData"])
        self.assertEqual(metadata["warnings"], [])

    def test_collects_only_known_sample_fields(self) -> None:
        d_dir = make_fake_d(self.root, sample="sample")

        metadata = read_d_metadata(d_dir)

        sample = metadata["sample"]
        self.assertEqual(sample["Sample Name"], "sample")
        self.assertEqual(sample["Sample Position"], "P1-A1")
        self.assertNotIn("Ignored Field", sample)

    def test_sums_scans_across_time_segments(self) -> None:
        body = """<?xml version="1.0"?>
<TimeSegments>
  <TimeSegment><StartTime>0.1</StartTime><EndTime>1.0</EndTime><NumOfScans>10</NumOfScans></TimeSegment>
  <TimeSegment><StartTime>1.2</StartTime><EndTime>5.0</EndTime><NumOfScans>32</NumOfScans></TimeSegment>
</TimeSegments>
"""
        d_dir = make_fake_d(self.root, msts_body=body)

        metadata = read_d_metadata(d_dir)

        self.assertEqual(metadata["scans"], 42)
        self.assertEqual(len(metadata["timeSegments"]), 2)
        self.assertAlmostEqual(metadata["rtStartMin"], 0.1)
        self.assertAlmostEqual(metadata["rtEndMin"], 5.0)

    def test_acquiring_status_is_reported_as_a_warning(self) -> None:
        d_dir = make_fake_d(self.root, acq_status=1)

        metadata = read_d_metadata(d_dir)

        self.assertEqual(metadata["acqStatus"], "acquiring")
        self.assertTrue(any("仍在写入" in item for item in metadata["warnings"]))

    def test_missing_msts_yields_warning_and_no_scan_count(self) -> None:
        d_dir = make_fake_d(self.root, with_msts=False)

        metadata = read_d_metadata(d_dir)

        self.assertIsNone(metadata["scans"])
        self.assertTrue(any("MSTS.xml" in item for item in metadata["warnings"]))

    def test_corrupt_xml_does_not_raise(self) -> None:
        d_dir = make_fake_d(self.root, msts_body="<TimeSegments><TimeSegment>")

        metadata = read_d_metadata(d_dir)

        self.assertIsNone(metadata["scans"])
        self.assertTrue(metadata["warnings"])

    def test_missing_acqdata_is_rejected(self) -> None:
        plain = self.root / "not a d"
        plain.mkdir()

        with self.assertRaises(MsError) as caught:
            read_d_metadata(plain)

        self.assertEqual(caught.exception.code, "NOT_AGILENT_D")

    def test_missing_path_is_rejected(self) -> None:
        with self.assertRaises(MsError) as caught:
            read_d_metadata(self.root / "nope.d")

        self.assertEqual(caught.exception.code, "PATH_NOT_FOUND")

    def test_file_instead_of_directory_is_rejected(self) -> None:
        target = self.root / "sample.d"
        target.write_text("not a directory", encoding="utf-8")

        with self.assertRaises(MsError) as caught:
            read_d_metadata(target)

        self.assertEqual(caught.exception.code, "NOT_A_D_DIRECTORY")

    def test_warns_when_no_ms_data_files_exist(self) -> None:
        d_dir = make_fake_d(self.root, with_profile=False, with_peak=False)

        metadata = read_d_metadata(d_dir)

        self.assertFalse(metadata["hasProfileData"])
        self.assertTrue(any("MSProfile.bin" in item for item in metadata["warnings"]))

    def test_devices_give_serial_firmware_and_the_instrument_model(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "Devices.xml").write_text(
            _DEVICES.format(devices=_DEVICE_MS), encoding="utf-8"
        )

        acquisition = read_d_metadata(d_dir)["acquisition"]

        self.assertEqual(acquisition["instrumentModel"], "SingleQuadrupole")
        self.assertEqual(acquisition["instrumentSerial"], "SN0000000")
        self.assertEqual(acquisition["firmware"], "1.2.3")
        self.assertEqual(acquisition["devices"][0]["role"], "ms")
        self.assertEqual(acquisition["provenance"]["instrumentSerial"], "devices.xml")

    def test_a_qtof_devices_file_lists_the_lc_stack_too(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "Devices.xml").write_text(
            _DEVICES.format(devices=_DEVICE_MS + _DEVICE_PUMP + _DEVICE_TCC),
            encoding="utf-8",
        )

        devices = read_d_metadata(d_dir)["acquisition"]["devices"]

        self.assertEqual(len(devices), 3)
        self.assertEqual([item["role"] for item in devices], ["ms", "auxiliary", "auxiliary"])
        self.assertEqual(devices[1]["name"], "BinPump")

    def test_sample_fields_are_all_kept_and_the_real_names_now_match(self) -> None:
        # 白名单原先写 Instrument Name / Operator，而安捷伦写 InstrumentName / OperatorName：
        # 那两条永远匹配不上，机型与操作员静默丢失。
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sample_info.xml").write_text(
            _REAL_SAMPLE_INFO, encoding="utf-8"
        )

        metadata = read_d_metadata(d_dir)

        self.assertIn("OperatorName", metadata["sampleFields"])
        self.assertEqual(metadata["sample"]["OperatorName"], "operator")
        self.assertEqual(metadata["sample"]["InstrumentName"], "5977")
        self.assertEqual(metadata["acquisition"]["sample"]["operator"], "operator")

    def test_a_v3_contents_file_has_no_duration_and_says_why(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "Contents.xml").write_text(
            _CONTENTS_V3, encoding="utf-8"
        )

        metadata = read_d_metadata(d_dir)

        self.assertIsNone(metadata["runDurationS"])
        self.assertTrue(
            any("TotalRunDuration" in item for item in metadata["warnings"]),
            metadata["warnings"],
        )

    def test_locked_mode_is_reported(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "Contents.xml").write_text(
            _CONTENTS_V3.replace("<LockedMode>0</LockedMode>", "<LockedMode>-1</LockedMode>"),
            encoding="utf-8",
        )

        self.assertTrue(read_d_metadata(d_dir)["lockedMode"])

    def test_sequence_supplies_the_injection_volume_and_sample_type(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sequence.xml").write_text(_SEQUENCE, encoding="utf-8")

        metadata = read_d_metadata(d_dir)
        sample = metadata["acquisition"]["sample"]

        self.assertEqual(sample["injectionVolume"], "2")
        self.assertEqual(sample["sampleType"], "Sample")

    def test_sequence_status_is_explicit_when_the_file_is_absent(self) -> None:
        # `{}` 分不清"没有这个文件"与"文件在但读不出"；状态必须能答。
        metadata = read_d_metadata(make_fake_d(self.root))

        self.assertEqual(metadata["sequenceStatus"], "absent")
        self.assertFalse(any("sequence.xml" in item for item in metadata["warnings"]))

    def test_sequence_status_is_parsed_and_feeds_the_normalized_volume(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sequence.xml").write_text(_SEQUENCE, encoding="utf-8")

        acquisition = read_d_metadata(d_dir)["acquisition"]

        self.assertEqual(acquisition["sample"]["injectionVolumeUl"], 2.0)
        self.assertEqual(
            acquisition["provenance"]["sample.injectionVolumeUl"], "sequence.xml"
        )

    def test_a_corrupt_sequence_file_is_reported_as_unparsable(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sequence.xml").write_text(
            "<SequenceTableDataSet><Sequence>", encoding="utf-8"
        )

        metadata = read_d_metadata(d_dir)

        self.assertEqual(metadata["sequenceStatus"], "unparsable")
        self.assertTrue(
            any("sequence.xml" in item and "无法解析" in item for item in metadata["warnings"]),
            metadata["warnings"],
        )

    def test_a_sequence_file_without_a_record_is_reported_as_empty(self) -> None:
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sequence.xml").write_text(
            "<SequenceTableDataSet/>", encoding="utf-8"
        )

        metadata = read_d_metadata(d_dir)

        self.assertEqual(metadata["sequenceStatus"], "empty")
        self.assertTrue(
            any("没有可用的 Sequence" in item for item in metadata["warnings"]),
            metadata["warnings"],
        )

    def test_injection_volume_falls_back_to_sample_info(self) -> None:
        # 没有 sequence.xml 时，值其实在 sample_info 的 `Inj Vol (µl)` 里——不能静默消失。
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sample_info.xml").write_text(
            _REAL_SAMPLE_INFO.replace("Inj Vol (ul)", "Inj Vol (µl)"), encoding="utf-8"
        )

        acquisition = read_d_metadata(d_dir)["acquisition"]

        self.assertNotIn("injectionVolume", acquisition["sample"])
        self.assertEqual(acquisition["sample"]["injectionVolumeUl"], 2.0)
        self.assertEqual(
            acquisition["provenance"]["sample.injectionVolumeUl"], "sample_info.xml"
        )

    def test_the_method_is_the_last_resort_for_the_injection_volume(self) -> None:
        # 默认夹具的 sample_info 没有 Inj Vol、也没有 sequence：值来自方法里的自动进样器。
        acquisition = read_d_metadata(make_fake_d(self.root))["acquisition"]

        self.assertEqual(acquisition["sample"]["injectionVolumeUl"], 2.0)
        self.assertEqual(
            acquisition["provenance"]["sample.injectionVolumeUl"],
            "method.lc.autosampler",
        )
        self.assertNotIn("injectionVolumeConflict", acquisition["sample"])

    def test_a_disagreeing_injection_volume_reports_every_source(self) -> None:
        # 样品信息写 10、方法里是 2：不挑一个装作没看见，三源都报出来。
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sample_info.xml").write_text(
            _REAL_SAMPLE_INFO.replace("<Value>2</Value>", "<Value>10</Value>"),
            encoding="utf-8",
        )

        sample = read_d_metadata(d_dir)["acquisition"]["sample"]

        self.assertEqual(sample["injectionVolumeUl"], 10.0)
        self.assertEqual(
            sample["injectionVolumeConflict"],
            {"sample_info.xml": 10.0, "method.lc.autosampler": 2.0},
        )

    def test_agreeing_sources_do_not_produce_a_conflict(self) -> None:
        # 序列、样品信息、方法三处都写 2：一致时不该多出一个 conflict 键。
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "sequence.xml").write_text(_SEQUENCE, encoding="utf-8")
        (d_dir / "AcqData" / "sample_info.xml").write_text(
            _REAL_SAMPLE_INFO, encoding="utf-8"
        )

        sample = read_d_metadata(d_dir)["acquisition"]["sample"]

        self.assertEqual(sample["injectionVolumeUl"], 2.0)
        self.assertNotIn("injectionVolumeConflict", sample)

    def test_sample_info_supplies_the_normalized_names_and_dilution(self) -> None:
        d_dir = make_fake_d(self.root)
        body = """<?xml version="1.0"?>
<SampleInfo>
  <Field><Name>Sample Name</Name><Value>sample</Value></Field>
  <Field><Name>Method</Name><Value>D:\\data\\methods\\method.m</Value></Field>
  <Field><Name>Data File</Name><Value>C:\\data\\run1\\sample.d</Value></Field>
  <Field><Name>Dilution</Name><Value>10</Value></Field>
  <Field><Name>Sample Type</Name><Value>Sample</Value></Field>
</SampleInfo>
"""
        (d_dir / "AcqData" / "sample_info.xml").write_text(body, encoding="utf-8")

        acquisition = read_d_metadata(d_dir)["acquisition"]
        sample = acquisition["sample"]

        # 只留文件名：完整路径属于内部信息，不能顺手塞进归一化键。
        self.assertEqual(sample["methodName"], "method.m")
        self.assertEqual(sample["dataFileName"], "sample.d")
        self.assertEqual(sample["dilution"], 10.0)
        self.assertEqual(sample["sampleType"], "Sample")
        self.assertEqual(acquisition["provenance"]["sample.methodName"], "sample_info.xml")

    def test_an_unknown_measurement_type_says_the_file_wrote_it(self) -> None:
        # `MeasurementType=0` 按 Agilent 的枚举就是 Unknown——是文件自报，不是没读到。
        d_dir = make_fake_d(self.root)
        (d_dir / "AcqData" / "Contents.xml").write_text(
            _CONTENTS_V3.replace("<MeasurementType>2</MeasurementType>", "<MeasurementType>0</MeasurementType>"),
            encoding="utf-8",
        )

        metadata = read_d_metadata(d_dir)

        self.assertEqual(metadata["measurementType"], "unknown")
        self.assertEqual(metadata["measurementTypeCode"], 0)
        self.assertTrue(
            any("文件自报" in item for item in metadata["warnings"]),
            metadata["warnings"],
        )

    def test_a_known_measurement_type_is_not_warned_about(self) -> None:
        metadata = read_d_metadata(make_fake_d(self.root))

        self.assertEqual(metadata["measurementType"], "chromatographic")
        self.assertEqual(metadata["measurementTypeCode"], 2)
        self.assertFalse(any("MeasurementType" in item for item in metadata["warnings"]))


if __name__ == "__main__":
    unittest.main()
