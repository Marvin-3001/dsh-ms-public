"""读级过滤：``select_scan`` / ``spectrum_at`` / 签名。

对应方案 §「A：给 ms_spectrum 加读级过滤」——三件事各锁一条：

* 给了级别时只在那一级里选（``nearest`` / ``apex`` / ``window`` 都一样）；
* ``window`` 未给级别且窗口跨级时**拒答**，而不是把 MS1 与 MS2 的峰加在一起；
* CSV 名字里带上级别（只在该级别显式给出时），而省略级别时签名逐字节不变。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import _bootstrap  # noqa: F401

from ms_reader.errors import MsError
from ms_reader.mzml_reader import MzmlHandle, select_scan, spectrum_at
from ms_reader.service import _spectrum_signature


def make_handle(
    retention_times: tuple[float, ...],
    ms_levels: tuple[int, ...],
) -> MzmlHandle:
    """构造一个不依赖 pymzML 的句柄（与 test_mzml_reader 里的同名工具同形）。"""

    times = np.asarray(retention_times, dtype=float)
    return MzmlHandle(
        path=Path("fake.mzML"),
        reader=None,
        retention_times=times,
        spectrum_ids=np.arange(times.size, dtype=object),
        ms_levels=np.asarray(ms_levels, dtype=int),
        source_mtime=0.0,
        source_size=0,
    )


class SelectScanLevelTests(unittest.TestCase):
    def test_nearest_stays_inside_the_requested_level(self) -> None:
        # 1.0=MS1, 2.0=MS2, 3.0=MS1；目标 2.9：不限级落到 3.0（MS1），限 MS2 只能落到 2.0。
        handle = make_handle((1.0, 2.0, 3.0), (1, 2, 1))

        self.assertEqual(select_scan(handle, 2.9, mode="nearest")[0], [2])
        self.assertEqual(select_scan(handle, 2.9, mode="nearest", level=2)[0], [1])

    def test_window_across_levels_is_refused_without_a_level(self) -> None:
        handle = make_handle((1.0, 1.01), (1, 2))

        with self.assertRaises(MsError) as caught:
            select_scan(handle, 1.0, mode="window", window_min=0.05)

        self.assertEqual(caught.exception.code, "MSLEVEL_MIXED_WINDOW")
        # 消息要给出每一级的张数，否则读者只知道"跨级"却不知道收窄到多少。
        self.assertIn("MS1", caught.exception.message)
        self.assertIn("MS2", caught.exception.message)

    def test_window_with_a_level_keeps_only_that_level(self) -> None:
        handle = make_handle((1.0, 1.01), (1, 2))

        self.assertEqual(
            select_scan(handle, 1.0, mode="window", window_min=0.05, level=1)[0], [0]
        )
        self.assertEqual(
            select_scan(handle, 1.0, mode="window", window_min=0.05, level=2)[0], [1]
        )

    def test_window_with_one_level_present_needs_no_argument(self) -> None:
        handle = make_handle((1.0, 1.01), (2, 2))

        self.assertEqual(
            select_scan(handle, 1.0, mode="window", window_min=0.05)[0], [0, 1]
        )

    def test_absent_level_names_the_distribution(self) -> None:
        handle = make_handle((1.0, 2.0), (1, 1))

        with self.assertRaises(MsError) as caught:
            select_scan(handle, 1.0, mode="nearest", level=2)

        self.assertEqual(caught.exception.code, "MS_LEVEL_NOT_PRESENT")
        self.assertIn("MS1", caught.exception.message)

    def test_zero_level_is_refused(self) -> None:
        handle = make_handle((1.0,), (1,))

        with self.assertRaises(MsError) as caught:
            select_scan(handle, 1.0, mode="nearest", level=0)

        self.assertEqual(caught.exception.code, "BAD_MS_LEVEL")


class SpectrumAtLevelTests(unittest.TestCase):
    def test_result_echoes_the_level_it_filtered_on(self) -> None:
        handle = make_handle((1.0, 2.0), (1, 2))

        def fake_read(_handle, index):
            level = 1 if index == 0 else 2
            return np.array([100.0]), np.array([10.0]), level, None, None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            result = spectrum_at(handle, 1.0, mode="nearest", level=2)

        self.assertEqual(result["msLevels"], [2])
        self.assertEqual(result["readMsLevel"], 2)

    def test_result_omits_the_echo_when_no_level_was_asked(self) -> None:
        handle = make_handle((1.0,), (1,))

        def fake_read(_handle, _index):
            return np.array([100.0]), np.array([10.0]), 1, None, None

        with patch("ms_reader.mzml_reader.read_spectrum_by_index", side_effect=fake_read):
            result = spectrum_at(handle, 1.0, mode="nearest")

        self.assertNotIn("readMsLevel", result)


class SpectrumSignatureTests(unittest.TestCase):
    def test_level_participates_only_when_given(self) -> None:
        base = (5.5, "nearest", 0.05, "sum", 0.01, None, None, None, False)

        # 省略级别必须与加参数之前逐字节相同，否则所有既有 CSV 都会改名。
        self.assertEqual(_spectrum_signature(*base), _spectrum_signature(*base, None))
        # 显式级别必须改变签名：同一 RT 上的 MS1 与 MS2 是两份不同的数据。
        self.assertNotEqual(_spectrum_signature(*base), _spectrum_signature(*base, 2))
        self.assertNotEqual(
            _spectrum_signature(*base, 1), _spectrum_signature(*base, 2)
        )


if __name__ == "__main__":
    unittest.main()
