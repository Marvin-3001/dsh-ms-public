"""``.d`` 元数据解析的回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401 - 把 python/ 放进 sys.path
from _fixtures import make_fake_d

from ms_reader.d_metadata import read_d_metadata
from ms_reader.errors import MsError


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
        d_dir = make_fake_d(self.root, sample="Sample3")

        metadata = read_d_metadata(d_dir)

        sample = metadata["sample"]
        self.assertEqual(sample["Sample Name"], "Sample3")
        self.assertEqual(sample["Sample Position"], "P2-A3")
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


if __name__ == "__main__":
    unittest.main()
