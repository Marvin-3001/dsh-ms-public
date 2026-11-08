"""worker / CLI 的 stdout 只能是协议帧。

为什么值得单独钉：实测 pymzML 对**没有 index** 的 mzML 会 ``print("[Warning] Not index
found …")``，一次打开能打两条（构造时一条、迭代结束重开时一条）。worker 的 stdout 就是
JSON 行协议，被这行一插，上游只看到"worker 写了一行不是 JSON 的东西"——真实的告警内容
反而丢了，而且 worker 会被重启。CLI 同理：`python -m ms_reader` 的 stdout 是要被管道解析的。
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401
from _fixtures import make_mzml

import ms_bridge.__main__ as worker
import ms_reader.__main__ as cli


class _FakeStream(io.StringIO):
    """StringIO 没有 ``reconfigure``，而这两个入口都会调用它。"""

    def reconfigure(self, **_kwargs: object) -> None:
        return None


class _WorkerStdoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="ms-worker-")
        self.root = Path(self._tmp)
        # 没有 index 的 mzML：正是会触发 pymzML print 的形状。
        self.product = make_mzml(
            self.root / "chrom.mzML",
            chromatograms=[{"id": "TIC", "time": [1.0, 2.0], "intensity": [5.0, 50.0]}],
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _run(self, requests: list[dict]) -> tuple[list[str], str]:
        stdin = _FakeStream("\n".join(json.dumps(item) for item in requests) + "\n")
        stdout = _FakeStream()
        stderr = _FakeStream()
        with patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", stdout), patch.object(
            sys, "stderr", stderr
        ):
            worker.main()
        return stdout.getvalue().splitlines(), stderr.getvalue()

    def test_a_library_print_does_not_break_the_frame_stream(self) -> None:
        lines, stderr = self._run(
            [
                {"id": 1, "op": "probe", "args": {"source": str(self.product)}},
                {"id": 2, "op": "ping", "args": {}},
            ]
        )

        # 两帧、两行，而且每一行都能解析——pymzML 的告警被赶到了 stderr。
        self.assertEqual(len(lines), 2, lines)
        frames = [json.loads(line) for line in lines]
        self.assertEqual([frame["id"] for frame in frames], [1, 2])
        self.assertTrue(all(frame["ok"] for frame in frames), frames)
        self.assertIn("Not index found", stderr)

    def test_an_error_is_a_frame_not_a_crash(self) -> None:
        lines, _stderr = self._run(
            [{"id": 1, "op": "probe", "args": {"source": str(self.root / "missing.mzML")}}]
        )

        self.assertEqual(len(lines), 1)
        frame = json.loads(lines[0])
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["error"]["code"], "PATH_NOT_FOUND")


class _CliStdoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="ms-cli-")
        self.root = Path(self._tmp)
        self.product = make_mzml(
            self.root / "chrom.mzML",
            chromatograms=[{"id": "TIC", "time": [1.0, 2.0], "intensity": [5.0, 50.0]}],
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_the_cli_prints_json_only(self) -> None:
        stdout = _FakeStream()
        stderr = _FakeStream()
        with patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
            code = cli.main(["probe", str(self.product), "--shallow"])

        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())   # 整份输出必须是一次 JSON
        self.assertEqual(payload["spectrumCount"], 0)
        self.assertIn("Not index found", stderr.getvalue())

    def test_the_cli_reports_a_failure_as_json_too(self) -> None:
        stdout = _FakeStream()
        with patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", _FakeStream()):
            code = cli.main(["probe", str(self.root / "missing.mzML")])

        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "PATH_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
