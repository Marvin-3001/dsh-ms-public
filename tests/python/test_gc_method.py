"""GC 的机器可读方法（``qqqacqmethod.xml``）读取：只取"离子源这一侧"。

GC 的 ``.d`` 没有 ``AcqMethod.xml``（方法参数是 ``acqmeth.txt`` / ``qqqacqmethod.xml`` /
``.macaml`` 另一套）。按决策 2，本轮只补 `ionSource` / `msInstrument` / `tuneFile`，
柱箱程序与进样口留到单独一轮——所以这里既测"读到了"，也测"没多读"。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401 - 把 python/ 放进 sys.path
from _fixtures import make_fake_d

from ms_reader.d_metadata import read_d_metadata
from ms_reader.method_metadata import read_method
from ms_reader.service import MsService


class GcMethodTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _gc(self, **kwargs: object) -> Path:
        return make_fake_d(  # type: ignore[arg-type]
            self.root,
            with_method=False,
            with_acqmethod=False,
            with_gc_method=True,
            **kwargs,
        ) / "AcqData"

    def test_reads_the_ion_source_and_the_instrument(self) -> None:
        method, warnings = read_method(self._gc())

        self.assertEqual(method["gcStatus"], "parsed")
        self.assertEqual(
            method["gc"],
            {
                "ionSource": "EI",
                "msInstrument": "QQQ",
                "tuneFile": "atunes.eiex.jtune.xml",
            },
        )
        self.assertIn("qqqacqmethod.xml", method["provenance"])
        # LC 那半仍然明说"不是这套"，MS 那半明说"没有方法报告"。
        self.assertEqual(method["status"], "unsupported")
        self.assertEqual(method["msStatus"], "missing")
        self.assertFalse(any("qqqacqmethod" in item for item in warnings), warnings)

    def test_the_unsupported_warning_does_not_contradict_the_ion_source(self) -> None:
        # 摘要里已经有 `ionSource`，警告就不能再说"方法参数读不到"——两句话并排自相矛盾。
        method, warnings = read_method(self._gc())

        self.assertEqual(method["gcStatus"], "parsed")
        self.assertTrue(any("另一套" in item for item in warnings), warnings)
        self.assertFalse(any("读不到" in item for item in warnings), warnings)

    def test_the_oven_and_run_time_are_not_copied_into_the_block(self) -> None:
        # `stopTime=1`（ByChromatographTime）不是运行时長；`solventDelay` 属于 GC 方法参数。
        method, _ = read_method(self._gc())

        blob = json.dumps(method["gc"], ensure_ascii=False)
        self.assertNotIn("stopTime", blob)
        self.assertNotIn("solventDelay", blob)
        self.assertNotIn("stopMode", blob)

    def test_a_gc_without_the_machine_readable_method_is_missing(self) -> None:
        # 真实的另一份 GC 数据就长这样：方法目录里只有 `acq.ms`（INI），没有显式的离子源。
        d_dir = make_fake_d(self.root, with_method=False, with_acqmethod=False)
        directory = d_dir / "AcqData" / "run-2.M"
        directory.mkdir()
        (directory / "acq.ms").write_text("[General]\nTune File=TUNE.U\n", encoding="utf-8")

        method, warnings = read_method(d_dir / "AcqData")

        self.assertEqual(method["gcStatus"], "missing")
        self.assertNotIn("gc", method)
        self.assertFalse(any("qqqacqmethod" in item for item in warnings), warnings)

    def test_a_corrupt_gc_method_is_unparsed(self) -> None:
        method, warnings = read_method(self._gc(gc_method_body="<broken"))

        self.assertEqual(method["gcStatus"], "unparsed")
        self.assertNotIn("gc", method)
        self.assertTrue(any("qqqacqmethod.xml" in item for item in warnings), warnings)

    def test_a_method_file_with_another_root_is_unsupported(self) -> None:
        method, warnings = read_method(self._gc(gc_method_body="<SomethingElse/>"))

        self.assertEqual(method["gcStatus"], "unsupported")
        self.assertTrue(any("MSAcqMethod" in item for item in warnings), warnings)

    def test_lc_data_has_no_gc_block(self) -> None:
        method, _ = read_method(make_fake_d(self.root) / "AcqData")

        self.assertEqual(method["gcStatus"], "missing")
        self.assertNotIn("gc", method)

    def test_the_summary_carries_the_ion_source_for_gc(self) -> None:
        d_dir = make_fake_d(
            self.root, with_method=False, with_acqmethod=False, with_gc_method=True
        )

        summary = MsService().probe(d_dir, output_dir=self.root / "out")

        self.assertEqual(summary["method"]["gcStatus"], "parsed")
        self.assertEqual(summary["method"]["summary"]["ionSource"], "EI")
        self.assertEqual(summary["method"]["files"], 1)
        # GC 的元数据块仍然照常给（这是 acquire 那半的事，与方法块无关）。
        self.assertEqual(summary["method"]["msStatus"], "missing")

    def test_read_d_metadata_carries_the_gc_block(self) -> None:
        metadata = read_d_metadata(
            make_fake_d(
                self.root, with_method=False, with_acqmethod=False, with_gc_method=True
            )
        )

        self.assertEqual(metadata["method"]["gc"]["ionSource"], "EI")
        self.assertEqual(metadata["method"]["gcStatus"], "parsed")


if __name__ == "__main__":
    unittest.main()
