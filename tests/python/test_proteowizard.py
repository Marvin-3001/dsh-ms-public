"""msconvert 定位的回归测试：五种结论、严格来源、以及"查过哪里"的可解释性。

这些用例把环境完全钉在临时目录上（三个安装根 + ``MSCONVERT_PATH`` + ``PATH``），
所以在装了 msconvert 的机器与干净的 CI 上行为一致。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401

from ms_reader.errors import MsError
from ms_reader.proteowizard import (
    STATUS_EXPLICIT_MISSING,
    STATUS_FOUND,
    STATUS_FOUND_IN_INSTALL_DIR,
    STATUS_INSTALL_DIR_WITHOUT_EXE,
    STATUS_NOT_FOUND,
    describe_missing,
    find_msconvert,
    locate_msconvert,
)


def _empty_env(*, local: str = "", program: str = "", program_x86: str = "") -> dict[str, str]:
    """一个不含 PATH / MSCONVERT_PATH 的环境，三个安装根按调用方给。"""

    env = {
        "LOCALAPPDATA": local,
        "ProgramFiles": program,
        "ProgramFiles(x86)": program_x86,
    }
    return {key: value for key, value in env.items() if value}


class LocateMsconvertTests(unittest.TestCase):
    def test_explicit_missing_path_is_reported_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, _empty_env(local=tmp), clear=True), patch(
                "ms_reader.proteowizard.shutil.which", return_value=None
            ):
                location = locate_msconvert("Z:/definitely/not/msconvert.exe")
                with self.assertRaises(MsError) as caught:
                    find_msconvert("Z:/definitely/not/msconvert.exe")

        self.assertEqual(location.status, STATUS_EXPLICIT_MISSING)
        self.assertFalse(location.available)
        self.assertEqual(location.attempted, Path("Z:/definitely/not/msconvert.exe"))
        self.assertEqual(caught.exception.code, "MSCONVERT_NOT_FOUND")
        # 严格来源给错时不回退：文案必须说明这一点，并给出下一步。
        self.assertIn("不会回退到自动搜索", caught.exception.message)
        # 路径按 Path 的呈现给出（Windows 上是反斜杠），断言用同一口径。
        self.assertIn(str(Path("Z:/definitely/not/msconvert.exe")), caught.exception.message)

    def test_explicit_existing_path_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "msconvert.exe"
            fake.write_bytes(b"stub")

            location = locate_msconvert(fake)

            self.assertEqual(location.status, STATUS_FOUND)
            self.assertEqual(location.source, "explicit")
            self.assertEqual(location.path, fake.resolve())
            self.assertEqual(find_msconvert(fake), fake.resolve())

    def test_env_path_is_also_strict(self) -> None:
        # MSCONVERT_PATH 是"声明"，给错就报，而不是悄悄改用 PATH 或安装目录。
        with patch.dict(
            os.environ, {"MSCONVERT_PATH": "Z:/nope/msconvert.exe"}, clear=True
        ), patch("ms_reader.proteowizard.shutil.which", return_value=r"C:\Tools\msconvert.exe"):
            location = locate_msconvert()

        self.assertEqual(location.status, STATUS_EXPLICIT_MISSING)
        self.assertEqual(location.source, "env")
        self.assertIn(str(Path("Z:/nope/msconvert.exe")), describe_missing(location))

    def test_path_hit_is_reported_as_on_path(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch(
            "ms_reader.proteowizard.shutil.which", return_value=r"C:\Tools\msconvert.exe"
        ):
            location = locate_msconvert()

        self.assertEqual(location.status, STATUS_FOUND)
        self.assertEqual(location.source, "path")
        self.assertTrue(location.on_path)
        self.assertTrue(location.available)

    def test_install_directory_hit_reports_its_source_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "Apps" / "ProteoWizard 3.0.25229.e2d99c4 64-bit"
            install.mkdir(parents=True)
            exe = install / "msconvert.exe"
            exe.write_bytes(b"stub")

            with patch.dict(
                os.environ,
                {"LOCALAPPDATA": str(root), "ProgramFiles": str(root / "none")},
                clear=True,
            ), patch("ms_reader.proteowizard.shutil.which", return_value=None):
                location = locate_msconvert()

        self.assertEqual(location.status, STATUS_FOUND_IN_INSTALL_DIR)
        self.assertEqual(location.source, "install-dir")
        # "不在 PATH 上"正是要在结果里说出来的那一件事。
        self.assertFalse(location.on_path)
        self.assertEqual(location.version, "3.0.25229.e2d99c4")
        self.assertEqual(location.path, exe.resolve())

    def test_install_directory_without_exe_is_its_own_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "Apps" / "ProteoWizard 3.0.24000"
            install.mkdir(parents=True)

            with patch.dict(
                os.environ, {"LOCALAPPDATA": str(root)}, clear=True
            ), patch("ms_reader.proteowizard.shutil.which", return_value=None):
                location = locate_msconvert()

        self.assertEqual(location.status, STATUS_INSTALL_DIR_WITHOUT_EXE)
        self.assertFalse(location.available)
        self.assertIn(str(install), describe_missing(location))

    def test_nothing_found_lists_every_place_searched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ,
                {
                    "LOCALAPPDATA": str(Path(tmp) / "local"),
                    "ProgramFiles": str(Path(tmp) / "pf"),
                    "ProgramFiles(x86)": str(Path(tmp) / "pf86"),
                },
                clear=True,
            ), patch("ms_reader.proteowizard.shutil.which", return_value=None):
                location = locate_msconvert()

            message = describe_missing(location)

        self.assertEqual(location.status, STATUS_NOT_FOUND)
        self.assertFalse(location.available)
        self.assertIn("环境变量 MSCONVERT_PATH（未设置）", message)
        self.assertIn("PATH", message)
        self.assertIn("%LOCALAPPDATA%", message)
        self.assertIn("%ProgramFiles%", message)
        self.assertIn("%ProgramFiles(x86)%", message)
        # 路标：告诉用户装过之后怎么指过来。
        self.assertIn("msconvertPath", message)

    def test_facts_do_not_leak_the_searched_list(self) -> None:
        location = locate_msconvert()
        facts = location.facts()

        self.assertEqual(
            set(facts), {"available", "status", "source", "onPath", "version"}
        )
        self.assertNotIn("searched", facts)


if __name__ == "__main__":
    unittest.main()
