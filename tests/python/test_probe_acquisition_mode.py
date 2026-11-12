"""R6：Thermo ``.raw`` 的采集模式推断（"没有 MS1 + 时间轴 0–0" => SRM/MRM）。

判据的三条事实都来自 ``msaccess run_summary``，所以这里用一段**按实测读数构造**的
摘要驱动：MRM/SRM 那份 raw 的读数就是 ``ms1Count=null``、``rtStartS=rtEndS=0``
（见 docs 的实测记录）。这台机器上那份 raw 已不在，因此没有端到端用例；
反例（正常全扫描 42 张 MS1、0–90 s）用的是同一份数据的真实读数。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401

from ms_reader.errors import MsError
from ms_reader.proteowizard import STATUS_FOUND_IN_INSTALL_DIR, MSConvertLocation
from ms_reader.service import (
    MRM_ACQUISITION_MODE,
    MsService,
    acquisition_mode,
)

#: 实测的 Thermo RAW 文件头：0x01A1 之后是 UTF-16LE 的 "Finnigan"。
THERMO_HEAD = b"\x01\xa1" + "Finnigan".encode("utf-16-le") + b"\x00" * 128

LOCATION = MSConvertLocation(
    STATUS_FOUND_IN_INSTALL_DIR,
    Path("C:/Tools/ProteoWizard 3.0.25229/msconvert.exe"),
    "install-dir",
    "3.0.25229",
)


def make_thermo_raw(root: Path, name: str = "sample.raw") -> Path:
    """写一个带 Thermo 文件头的假 .raw（内容识别只看文件头）。"""

    path = root / name
    path.write_bytes(THERMO_HEAD)
    return path


def summary(**overrides: object) -> dict[str, object]:
    """一份 ``run_summary`` 的解析结果；默认值就是 MRM/SRM 那次的实测读数。"""

    base: dict[str, object] = {
        "vendor": "Thermo Fisher Scientific",
        "model": "Test Triple Quad",
        "serialNumber": "SN0000000",
        "acquiredTime": "2000-01-01T00:00:00Z",
        "filename": "sample.raw",
        "ms1Count": None,
        "zoomCount": 0,
        "ms1PointsMean": None,
        "ms1PointsMax": None,
        "rtStartS": 0,
        "rtEndS": 0,
        "rtStartMin": 0.0,
        "rtEndMin": 0.0,
    }
    base.update(overrides)
    return base


class AcquisitionModeRuleTests(unittest.TestCase):
    """纯函数：三条事实同时成立才下判断。"""

    def test_no_ms1_with_a_zero_time_range_is_an_srm_run(self) -> None:
        self.assertEqual(
            acquisition_mode(ms1_count=None, rt_start_s=0, rt_end_s=0),
            MRM_ACQUISITION_MODE,
        )
        # ms1Count == 0（字段存在且是 0）与 null 都成立：两者都表示"没有 MS1 谱"。
        self.assertEqual(
            acquisition_mode(ms1_count=0, rt_start_s=0.0, rt_end_s=0.0),
            MRM_ACQUISITION_MODE,
        )

    def test_a_missing_time_range_also_qualifies(self) -> None:
        # MinRT / MaxRT 为空与 0 是同一件事：时间轴没有任何值。
        self.assertEqual(
            acquisition_mode(ms1_count=None, rt_start_s=None, rt_end_s=None),
            MRM_ACQUISITION_MODE,
        )

    def test_a_healthy_full_scan_is_not_an_srm_run(self) -> None:
        # 本机那份 Orbitrap .raw 的真实读数：42 张 MS1、0–90 s。
        self.assertIsNone(
            acquisition_mode(ms1_count=42, rt_start_s=0, rt_end_s=90)
        )

    def test_a_real_time_range_blocks_the_inference_even_without_ms1(self) -> None:
        # 只有"没有 MS1"一条不足以判定：时间轴有值就说明采到了东西。
        self.assertIsNone(
            acquisition_mode(ms1_count=None, rt_start_s=0, rt_end_s=45)
        )
        self.assertIsNone(
            acquisition_mode(ms1_count=0, rt_start_s=12, rt_end_s=45)
        )

    def test_ms1_spectra_block_the_inference_even_with_a_zero_range(self) -> None:
        self.assertIsNone(
            acquisition_mode(ms1_count=5, rt_start_s=0, rt_end_s=0)
        )


class ThermoProbeTests(unittest.TestCase):
    """服务层：字段与 warning 一起出现，且不污染正常数据。"""

    def _probe(self, root: Path, summary_payload: dict[str, object]) -> dict[str, object]:
        raw = make_thermo_raw(root)
        # 假 .raw 只有文件头，msaccess metadata 必然失败；这里等价于"这台机器没装 msaccess"
        # （工具缺失那条分支不产生 warning）。probe 自己的组装逻辑仍照常执行。
        with patch(
            "ms_reader.service.read_run_summary", return_value=summary_payload
        ), patch(
            "ms_reader.service.read_msaccess_metadata",
            side_effect=MsError("MSCONVERT_NOT_FOUND", "test"),
        ), patch(
            "ms_reader.service.locate_msconvert", return_value=LOCATION
        ):
            return MsService().probe(raw, output_dir=root / "out")

    def test_an_srm_raw_reports_the_mode_and_where_to_read_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self._probe(Path(tmp), summary())

        self.assertEqual(result["kind"], "thermo-raw")
        self.assertEqual(result["acquisitionMode"], MRM_ACQUISITION_MODE)
        text = " ".join(result["warnings"])
        # 消息必须同时说清"这是哪类数据"与"接下来读哪里"，否则用户还是会去转换。
        self.assertIn("chromatogramList", text)
        self.assertIn("ms_chromatogram", text)
        self.assertIn("srmAsSpectra", text)
        # null 与 0 分开写：这一条是"字段为空"。
        self.assertIn("为空（null）", text)

    def test_a_zero_ms1_count_is_worded_differently_from_a_missing_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self._probe(Path(tmp), summary(ms1Count=0))

        self.assertEqual(result["acquisitionMode"], MRM_ACQUISITION_MODE)
        text = " ".join(result["warnings"])
        self.assertIn("是 0", text)
        self.assertNotIn("为空（null）", text)

    def test_a_full_scan_gains_no_mode_and_no_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self._probe(
                Path(tmp), summary(ms1Count=42, rtEndS=90, rtEndMin=1.5)
            )

        # 推不出采集模式时**整个键不出现**，而不是 null："没判断"不能看起来像"判断过"。
        self.assertNotIn("acquisitionMode", result)
        self.assertEqual(result["ms1Count"], 42)
        self.assertEqual(result["warnings"], [])

    def test_the_inference_never_changes_the_conversion_defaults(self) -> None:
        # R6 的硬边界：不因为"这是 MRM"就把 srmAsSpectra 设成默认。
        # 探针只报告，转换默认值仍由 convert 的签名决定。
        import inspect

        from ms_reader.converter import convert_to_mzml

        default = inspect.signature(convert_to_mzml).parameters["srm_as_spectra"].default
        self.assertIs(default, False)


if __name__ == "__main__":
    unittest.main()
