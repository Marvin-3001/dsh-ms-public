"""pymzML 打开/关闭行为的回归测试。

重点是那个实测出来的陷阱：``pymzml.run.Reader`` 会先打开文件再解析，
解析失败时把已打开的句柄漏掉，在 Windows 上文件会一直被锁住。
所以「不像 mzML 的文件」必须在构造 Reader 之前就挡住。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401

from ms_reader.errors import MsError
from ms_reader.pymzml_support import close_reader, looks_like_mzml, open_reader


class LooksLikeMzmlTests(unittest.TestCase):
    def test_accepts_an_xml_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.mzML"
            path.write_bytes(b'<?xml version="1.0" encoding="utf-8"?>\n<mzML>')

            plausible, head = looks_like_mzml(path)

        self.assertTrue(plausible)
        self.assertEqual(head, "")

    def test_accepts_an_indexed_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.mzML"
            path.write_bytes(b'<indexedmzML xmlns="http://psi.hupo.org/ms/mzml">')

            plausible, _ = looks_like_mzml(path)

        self.assertTrue(plausible)

    def test_accepts_gzip_by_magic_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.mzML.gz"
            path.write_bytes(b"\x1f\x8b\x08\x00binary garbage")

            plausible, _ = looks_like_mzml(path)

        self.assertTrue(plausible)

    def test_rejects_plain_text_and_reports_the_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.mzML"
            path.write_bytes(b"this is not an mzML file")

            plausible, head = looks_like_mzml(path)

        self.assertFalse(plausible)
        self.assertIn("not an mzML", head)


class OpenReaderTests(unittest.TestCase):
    def test_missing_file_is_reported(self) -> None:
        with self.assertRaises(MsError) as caught:
            open_reader("Z:/definitely/missing.mzML")

        self.assertEqual(caught.exception.code, "PATH_NOT_FOUND")

    def test_non_mzml_file_is_rejected_without_locking_it(self) -> None:
        # 这就是那个实测 bug 的回归测试：如果这里直接交给 pymzML，
        # 异常之后文件仍被锁住，下面的 unlink 会抛 PermissionError。
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "truncated.mzML"
            path.write_bytes(b"not an mzml at all")

            with self.assertRaises(MsError) as caught:
                open_reader(path)

            self.assertEqual(caught.exception.code, "NOT_MZML")
            self.assertIn("重新转换", caught.exception.message)

            path.unlink()
            self.assertFalse(path.exists())

    def test_repeated_rejections_do_not_leak_handles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "truncated.mzML"
            path.write_bytes(b"\x00\x01\x02 not xml")

            for _ in range(5):
                with self.assertRaises(MsError):
                    open_reader(path)

            path.unlink()
            self.assertFalse(path.exists())

    def test_close_reader_tolerates_odd_inputs(self) -> None:
        # 关闭失败绝不能让调用方出错，否则清理路径会把真正的错误盖掉。
        close_reader(None)
        close_reader(object())
        close_reader(type("R", (), {"close": lambda self: (_ for _ in ()).throw(RuntimeError("boom"))})())


def _first_existing_product() -> Path:
    """真实 mzML 的位置：先找统一布局 ``output/dsh-ms``，再找迁移前的 ``output``。

    统一布局下插件把产物写到 ``<会话工作区>/output/dsh-ms``；worker 自己的默认则是
    ``<plugin>/python/output/dsh-ms``。两个位置都认，另外两个旧位置也认 ——
    找不到就白白 skip，而 mzML 读取路径的覆盖面正是靠这个用例撑着的。
    都不存在时返回首选位置，调用方据此 skip。

    **（2026-10）后两个候选是空钩子**：迁移前的 ``output`` 已被清理，
    它们永远命中不了。留着是为了让"旧工作区里还有产物"的情况仍然可用，代价为零。
    """
    name = "sample.mzML"
    here = Path(__file__).resolve()
    candidates = (
        here.parents[2] / "python" / "output" / "dsh-ms",   # worker 自己的默认
        here.parents[2] / "output" / "dsh-ms",              # 插件目录下的统一布局
        here.parents[3] / "output" / "dsh-ms",              # 会话工作区的统一布局
        here.parents[2] / "output",                    # 迁移前：插件目录内
        here.parents[3] / "output",                    # 迁移前：会话工作区
    )
    for directory in candidates:
        if (directory / name).is_file():
            return directory / name
    return candidates[0] / name


class LiveFileTests(unittest.TestCase):
    """对真实转换产物做一次打开/关闭往返；没有产物时自动跳过。"""

    CANDIDATE = _first_existing_product()

    def test_open_close_and_reopen_a_real_mzml(self) -> None:
        if not self.CANDIDATE.is_file():
            self.skipTest(f"缺少真实 mzML：{self.CANDIDATE}")

        for _ in range(3):
            reader = open_reader(self.CANDIDATE)
            try:
                count = sum(1 for _ in reader)
            finally:
                close_reader(reader)
            self.assertEqual(count, 87)

        # 句柄确实释放了：Windows 上能成功改名说明没有被占用。
        renamed = self.CANDIDATE.with_suffix(".lock-probe.mzML")
        try:
            os.replace(self.CANDIDATE, renamed)
            os.replace(renamed, self.CANDIDATE)
            released = True
        except PermissionError:  # pragma: no cover - 只有泄漏时才会走到
            released = False
        self.assertTrue(released, "文件仍被占用，说明读取后句柄没有释放")


if __name__ == "__main__":
    unittest.main()
