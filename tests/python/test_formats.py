"""输入格式识别的回归测试。

这些测试全部用合成骨架：识别层只看内容与目录标志物，
所以不需要任何真实厂商数据就能覆盖。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401

from ms_reader.formats import (
    detect_source_format,
    is_mzml_input,
    looks_like_mzml_file,
    looks_like_thermo_raw,
    read_mzml_head,
    unsupported_message,
)

# 实测的 Thermo RAW 文件头：0x01A1 之后是 UTF-16LE 的 "Finnigan"。
THERMO_HEAD = b"\x01\xa1" + "Finnigan".encode("utf-16-le") + b"\x00" * 128

# 一份最小但内容确凿的 mzML（识别层只看文件头）。
MZML_BODY = b'<?xml version="1.0"?><indexedmzML><mzML/></indexedmzML>'


class IsMzmlInputTests(unittest.TestCase):
    """``is_mzml_input`` 是插件里唯一的 mzML 入口判定：扩展名**或**内容。

    这一条是 P1-2 的回归：过去只有扩展名，于是"内容是 mzML 但名字不是"
    会被 formats 按内容认出来、又被分派层判成不支持，报出
    "被识别为「mzML」，当前不支持读取"。
    """

    def test_extension_alone_is_enough_without_reading_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.mzML"
            empty.write_bytes(b"")  # 内容不是 mzML，但扩展名是

            self.assertTrue(is_mzml_input(empty))

    def test_content_alone_is_enough_without_the_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unnamed = Path(tmp) / "some_spectrum_data"
            unnamed.write_bytes(MZML_BODY)

            self.assertTrue(is_mzml_input(unnamed))

    def test_gzip_magic_counts_as_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gz = Path(tmp) / "run"
            gz.write_bytes(b"\x1f\x8b" + b"\x00" * 32)

            self.assertTrue(is_mzml_input(gz))

    def test_neither_extension_nor_content_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "notes.txt"
            other.write_text("hello", encoding="utf-8")

            self.assertFalse(is_mzml_input(other))

    def test_a_missing_path_with_an_mzml_name_is_still_mzml_input(self) -> None:
        # 扩展名判定不要求文件存在（存在性由调用方另行报错），与旧行为一致。
        self.assertTrue(is_mzml_input("Z:/nope/never.mzML"))

    def test_the_head_reader_reports_a_snippet_when_it_does_not_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "notes"
            other.write_text("not xml at all", encoding="utf-8")

            plausible, head = read_mzml_head(other)

        self.assertFalse(plausible)
        self.assertIn("not xml", head)

    def test_pymzml_support_delegates_to_the_single_implementation(self) -> None:
        # 2d：判据只应有一处实现，读取层不得再抄一份标记集。
        from ms_reader import pymzml_support

        with tempfile.TemporaryDirectory() as tmp:
            unnamed = Path(tmp) / "data"
            unnamed.write_bytes(MZML_BODY)

            self.assertEqual(pymzml_support.looks_like_mzml(unnamed), read_mzml_head(unnamed))


def make_thermo_raw(path: Path) -> Path:
    """写一个带 Thermo 文件头的假 .raw。"""

    path.write_bytes(THERMO_HEAD)
    return path


class ThermoDetectionTests(unittest.TestCase):
    def test_detects_thermo_by_magic_and_brand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = make_thermo_raw(Path(tmp) / "01.raw")

            detected = detect_source_format(raw)

        self.assertEqual(detected.vendor, "thermo")
        self.assertEqual(detected.layout, "file")
        self.assertTrue(detected.convertible)
        self.assertIn("Finnigan", detected.detail)

    def test_magic_alone_is_not_enough(self) -> None:
        # 只靠两字节魔数会误判，所以必须同时看到品牌串。
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "fake.raw"
            raw.write_bytes(b"\x01\xa1" + b"\x00" * 128)

            self.assertFalse(looks_like_thermo_raw(raw))

    def test_a_directory_named_raw_is_waters_not_thermo(self) -> None:
        # Waters 的 MassLynx .raw 是目录，Thermo 的 .raw 是文件：
        # 这正是「不能按扩展名判断」的原因。
        with tempfile.TemporaryDirectory() as tmp:
            waters = Path(tmp) / "sample.raw"
            waters.mkdir()
            (waters / "_FUNC001.DAT").write_bytes(b"x")

            detected = detect_source_format(waters)

        self.assertEqual(detected.vendor, "waters")
        self.assertEqual(detected.layout, "directory")
        self.assertFalse(detected.convertible)
        self.assertTrue(any("尚未实现" in item for item in detected.warnings))

    def test_a_raw_file_without_the_magic_points_at_waters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "mystery.raw"
            raw.write_bytes(b"not a thermo file")

            detected = detect_source_format(raw)

        self.assertEqual(detected.vendor, "unknown")
        self.assertTrue(any("MassLynx" in item for item in detected.warnings))


class DirectoryDetectionTests(unittest.TestCase):
    def test_agilent_by_acqdata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d_dir = Path(tmp) / "sample.d"
            (d_dir / "AcqData").mkdir(parents=True)

            detected = detect_source_format(d_dir)

        self.assertEqual(detected.vendor, "agilent")
        self.assertTrue(detected.convertible)

    def test_bruker_by_compass_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d_dir = Path(tmp) / "sample.d"
            d_dir.mkdir()
            (d_dir / "analysis.baf").write_bytes(b"x")

            detected = detect_source_format(d_dir)

        self.assertEqual(detected.vendor, "bruker")
        self.assertFalse(detected.convertible)

    def test_both_vendor_directories_are_recognized_as_directories(self) -> None:
        # Agilent 与 Bruker 的 .d 都是目录，但内部结构决定归属。
        with tempfile.TemporaryDirectory() as tmp:
            agilent = Path(tmp) / "a.d"
            (agilent / "AcqData").mkdir(parents=True)
            bruker = Path(tmp) / "b.d"
            bruker.mkdir()
            (bruker / "fid").write_bytes(b"x")

            self.assertEqual(detect_source_format(agilent).vendor, "agilent")
            self.assertEqual(detect_source_format(bruker).vendor, "bruker")

    def test_unknown_directory_is_reported_as_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()

            detected = detect_source_format(plain)

        self.assertEqual(detected.vendor, "unknown")
        self.assertEqual(detected.layout, "directory")
        self.assertFalse(detected.convertible)


class FileDetectionTests(unittest.TestCase):
    def test_mzml_by_xml_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mzml = Path(tmp) / "a.mzML"
            mzml.write_bytes(b'<?xml version="1.0"?>\n<indexedmzML>')

            detected = detect_source_format(mzml)
            # 文件在小节结束时会被删掉，所以内容判断要在 with 内部完成。
            plausible = looks_like_mzml_file(mzml)

        self.assertEqual(detected.vendor, "mzml")
        self.assertTrue(plausible)

    def test_indexed_root_is_recognized_case_insensitively(self) -> None:
        # 回归：标记表若留了大写 "<mzML"，经 lower() 之后永远匹配不上。
        with tempfile.TemporaryDirectory() as tmp:
            mzml = Path(tmp) / "a.mzML"
            mzml.write_bytes(b"<indexedMZML>")

            self.assertTrue(looks_like_mzml_file(mzml))

    def test_mzml_gz_by_gzip_magic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gz = Path(tmp) / "a.mzML.gz"
            gz.write_bytes(b"\x1f\x8b\x08\x00rest")

            self.assertTrue(looks_like_mzml_file(gz))

    def test_a_file_named_d_is_flagged_as_a_common_mistake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "sample.d"
            plain.write_text("x", encoding="utf-8")

            detected = detect_source_format(plain)

        self.assertFalse(detected.convertible)
        self.assertIn(".d", detected.detail)
        self.assertTrue(any("目录" in item for item in detected.warnings))

    def test_wiff_is_recognized_but_not_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wiff = Path(tmp) / "sample.wiff"
            wiff.write_bytes(b"x")

            detected = detect_source_format(wiff)

        self.assertEqual(detected.vendor, "sciex")
        self.assertFalse(detected.convertible)

    def test_unknown_binary_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blob = Path(tmp) / "thing.bin"
            blob.write_bytes(b"\x00\x01\x02")

            detected = detect_source_format(blob)

        self.assertEqual(detected.vendor, "unknown")
        self.assertFalse(detected.convertible)

    def test_unsupported_message_states_the_supported_range(self) -> None:
        # 报错消息里必须同时有「这是什么」和「支持什么」，否则用户无从下手。
        with tempfile.TemporaryDirectory() as tmp:
            blob = Path(tmp) / "thing.bin"
            blob.write_bytes(b"\x00\x01\x02")
            detected = detect_source_format(blob)

            message = unsupported_message(blob, detected)

        self.assertIn("未知文件", message)
        self.assertIn("当前支持", message)
        self.assertIn("Thermo", message)

    def test_unsupported_message_carries_the_vendor_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            waters = Path(tmp) / "sample.raw"
            waters.mkdir()
            (waters / "_FUNC001.DAT").write_bytes(b"x")
            detected = detect_source_format(waters)

            message = unsupported_message(waters, detected, action="读取")

        self.assertIn("Waters", message)
        self.assertIn("不支持读取", message)
        self.assertIn("尚未实现", message)

    def test_missing_path_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            detect_source_format("Z:/definitely/not/here.raw")


if __name__ == "__main__":
    unittest.main()
