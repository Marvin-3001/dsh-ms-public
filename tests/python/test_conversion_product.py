"""R2：转换产物判定的回归测试（0 谱 / 0 色谱图 / 显式要谱却 0 谱）。

这一组的核心不是"读不出来"，而是"**产出是空的**"这个已知事实要不要参与判决。
所有用例都不需要真 msconvert：判定逻辑吃的是"产物文件 + 厂商侧基准"两样东西，
前者用真实写出的小 mzML，后者按需 monkeypatch。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401
from _fixtures import make_fake_d, make_mzml

from ms_reader.converter import (
    _check_product,
    _conversion_options,
    _product_counts,
    _sidecar_path,
    _verify_against_source,
    build_filter_args,
    convert_to_mzml,
    mzml_output_path,
)
from ms_reader.errors import MsError
from ms_reader.formats import detect_source_format

#: 一份"只有色谱图"的产物：MRM/SIM 的合法形状。
_CHROMATOGRAMS = [
    {"id": "TIC", "time": [1.0, 2.0], "intensity": [5.0, 50.0]},
    {"id": "SRM SIC 87,46", "time": [1.0, 2.0], "intensity": [10.0, 20.0], "q1": 87.0, "q3": 46.0, "ce": 15.0},
]

#: 厂商侧拿不到谱数基准（MRM 下就是这一支）。
_NO_BASELINE = {
    "expectedScans": None,
    "source": "msaccess spectrum_table",
    "byMsLevel": None,
    "warnings": [],
}


class ProductCountTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="ms-product-")
        self.root = Path(self._tmp)
        self._stdout = sys.stdout
        sys.stdout = sys.stderr

    def tearDown(self) -> None:
        sys.stdout = self._stdout
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_counts_both_kinds_of_entries(self) -> None:
        only_chromatograms = make_mzml(
            self.root / "chrom.mzML", chromatograms=_CHROMATOGRAMS
        )
        product = _product_counts(only_chromatograms)

        self.assertEqual(product["spectra"], 0)
        self.assertEqual(product["chromatograms"], 2)
        self.assertTrue(product["spectraCounted"])
        self.assertTrue(product["chromatogramsCounted"])

    def test_a_normal_product_counts_spectra_and_its_tic(self) -> None:
        # 真实产物通常是"谱 + 一条 TIC"：两个计数都要，别只数一类。
        path = make_mzml(
            self.root / "scan.mzML",
            spectra=[(1.0, 100.0, 10.0)],
            chromatograms=[_CHROMATOGRAMS[0]],
        )
        product = _product_counts(path)

        self.assertEqual(product["spectra"], 1)
        self.assertEqual(product["chromatograms"], 1)


class CheckProductTests(unittest.TestCase):
    """判定表本身：纯函数，不碰文件。"""

    def test_zero_and_zero_is_an_error(self) -> None:
        with self.assertRaises(MsError) as caught:
            _check_product({"spectra": 0, "chromatograms": 0})

        self.assertEqual(caught.exception.code, "NO_DATA_PRODUCED")
        self.assertIn("没有产出任何谱或色谱图", caught.exception.message)

    def test_the_precise_keep_ms_levels_diagnosis_is_used_verbatim(self) -> None:
        precise = "厂商侧的逐级基准里没有你请求保留的级数（msLevel=2…）"

        with self.assertRaises(MsError) as caught:
            _check_product({"spectra": 0, "chromatograms": 0}, empty_product=precise)

        self.assertEqual(caught.exception.code, "NO_DATA_PRODUCED")
        self.assertEqual(caught.exception.message, precise)

    def test_zero_spectra_with_chromatograms_is_a_legal_product(self) -> None:
        warnings = _check_product({"spectra": 0, "chromatograms": 47})

        self.assertEqual(len(warnings), 1)
        self.assertIn("47 条色谱图", warnings[0])
        self.assertIn("ms_chromatogram", warnings[0])

    def test_asking_for_spectra_and_getting_none_is_an_error(self) -> None:
        with self.assertRaises(MsError) as caught:
            _check_product(
                {"spectra": 0, "chromatograms": 47},
                requested_spectra=True,
                requested_by="srmAsSpectra",
            )

        self.assertEqual(caught.exception.code, "SPECTRA_REQUESTED_BUT_NONE")
        self.assertIn("srmAsSpectra", caught.exception.message)
        self.assertIn("47 条色谱图", caught.exception.message)

    def test_an_unreadable_chromatogram_count_is_not_zero(self) -> None:
        # 读不出来 → 成功 + 明确的"判断不了"；不能拿 None 当 0 去报"没有数据"。
        warnings = _check_product({"spectra": 0, "chromatograms": None})

        self.assertEqual(len(warnings), 1)
        self.assertIn("读不出来", warnings[0])

    def test_an_unreadable_chromatogram_count_still_fails_a_spectra_request(self) -> None:
        with self.assertRaises(MsError) as caught:
            _check_product(
                {"spectra": 0, "chromatograms": None},
                requested_spectra=True,
                requested_by="keepMsLevels",
            )

        self.assertEqual(caught.exception.code, "SPECTRA_REQUESTED_BUT_NONE")

    def test_a_product_with_spectra_is_not_judged_here(self) -> None:
        self.assertEqual(_check_product({"spectra": 3, "chromatograms": 1}), [])

    def test_an_unreadable_spectrum_count_is_not_judged_here(self) -> None:
        self.assertEqual(_check_product({"spectra": None, "chromatograms": 1}), [])

    def test_non_strict_reports_instead_of_raising(self) -> None:
        warnings = _check_product({"spectra": 0, "chromatograms": 0}, strict=False)

        self.assertEqual(len(warnings), 1)
        self.assertIn("没有产出任何谱或色谱图", warnings[0])


class VerifyAgainstSourceTests(unittest.TestCase):
    """接上 ``_verify_against_source``：真产物 + 假基准。"""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="ms-verify-")
        self.root = Path(self._tmp)
        self.source = self.root / "sample.d"   # 只用来做基准查询，内容无关
        self._stdout = sys.stdout
        sys.stdout = sys.stderr

    def tearDown(self) -> None:
        sys.stdout = self._stdout
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _verify(self, product: Path, baseline: dict, **kwargs: object) -> dict:
        with patch("ms_reader.converter.expected_spectra", return_value=baseline):
            return _verify_against_source(
                self.source,
                product,
                detect_source_format(product),
                **kwargs,  # type: ignore[arg-type]
            )

    def test_a_chromatogram_only_product_is_accepted_and_recorded(self) -> None:
        product = make_mzml(self.root / "chrom.mzML", chromatograms=_CHROMATOGRAMS)

        result = self._verify(product, _NO_BASELINE)

        verification = result["verification"]  # type: ignore[index]
        self.assertFalse(verification["checked"])
        self.assertIsNone(verification["expectedScans"])
        self.assertEqual(verification["actualScans"], 0)
        self.assertEqual(verification["product"]["spectra"], 0)
        self.assertEqual(verification["product"]["chromatograms"], 2)
        self.assertTrue(any("ms_chromatogram" in item for item in result["warnings"]))

    def test_asking_for_spectra_on_that_product_is_rejected(self) -> None:
        product = make_mzml(self.root / "chrom.mzML", chromatograms=_CHROMATOGRAMS)

        with self.assertRaises(MsError) as caught:
            self._verify(
                product,
                _NO_BASELINE,
                requested_spectra=True,
                requested_by="srmAsSpectra",
            )

        self.assertEqual(caught.exception.code, "SPECTRA_REQUESTED_BUT_NONE")

    def test_an_empty_product_is_rejected_even_without_a_baseline(self) -> None:
        product = make_mzml(self.root / "empty.mzML", with_empty_spectrum_list=True)

        with self.assertRaises(MsError) as caught:
            self._verify(product, _NO_BASELINE)

        self.assertEqual(caught.exception.code, "NO_DATA_PRODUCED")

    def test_keep_ms_levels_keeps_its_precise_diagnosis(self) -> None:
        product = make_mzml(self.root / "empty.mzML", with_empty_spectrum_list=True)
        baseline = {
            "expectedScans": 10,
            "source": "msaccess spectrum_table",
            "byMsLevel": {"1": 10},
            "warnings": [],
        }

        with self.assertRaises(MsError) as caught:
            self._verify(product, baseline, narrowed_levels="2")

        self.assertEqual(caught.exception.code, "NO_DATA_PRODUCED")
        self.assertIn("逐级基准", caught.exception.message)
        self.assertIn("keepMsLevels", caught.exception.message)

    def test_keep_ms_levels_keeps_its_diagnosis_when_a_tic_survives(self) -> None:
        # 真实 Thermo 转换总是带一条 TIC：keepMsLevels 把谱全过滤掉之后，产物是
        # "0 谱 + 1 色谱图"，于是**不**进 0/0 那一支。改前这里返回通用文案
        # （"开关是否与采集类型相符"），而精确诊断（点名厂商基准与请求的级数）
        # 已经算出来了却被盖掉——实测就是这么丢的。
        product = make_mzml(
            self.root / "tic-only.mzML",
            with_empty_spectrum_list=True,
            chromatograms=_CHROMATOGRAMS[:1],
        )
        baseline = {
            "expectedScans": 3877,
            "source": "msaccess spectrum_table",
            "byMsLevel": {"1": 3877},
            "warnings": [],
        }

        with self.assertRaises(MsError) as caught:
            self._verify(
                product,
                baseline,
                narrowed_levels="2",
                requested_spectra=True,
                requested_by="keepMsLevels",
            )

        self.assertEqual(caught.exception.code, "SPECTRA_REQUESTED_BUT_NONE")
        message = caught.exception.message
        # 精确的那几句：厂商侧的逐级基准里没有 ms2。
        self.assertIn("逐级基准", message)
        self.assertIn("msLevel=2", message)
        self.assertIn("3877", message)
        # 同时仍说清"本次请求"与产物形状，不让读者以为这是采集类型问题。
        self.assertIn("keepMsLevels", message)
        self.assertIn("1 色谱图", message)

    def test_a_normal_product_keeps_the_unverified_verdict(self) -> None:
        product = make_mzml(self.root / "scan.mzML", spectra=[(1.0, 100.0, 10.0)])

        result = self._verify(product, _NO_BASELINE)

        verification = result["verification"]  # type: ignore[index]
        self.assertFalse(verification["checked"])
        self.assertEqual(verification["actualScans"], 1)
        self.assertEqual(verification["product"]["spectra"], 1)
        # 有谱就仍走原来的"无法核对"，不新增错误。
        self.assertTrue(any("无法核对" in item for item in result["warnings"]))


class ReusePathTests(unittest.TestCase):
    """复用路径过去完全不跑校验：0/0 的旧缓存会被安静复用。"""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="ms-reuse-")
        self.root = Path(self._tmp)
        self.output = self.root / "out"
        self.source = make_fake_d(self.root, name="sample.d")
        self._stdout = sys.stdout
        sys.stdout = sys.stderr

    def tearDown(self) -> None:
        sys.stdout = self._stdout
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _prepare(self, product_path: Path) -> None:
        product_path.parent.mkdir(parents=True, exist_ok=True)
        options = _conversion_options(build_filter_args(peak_picking="vendor"), [])
        payload = {
            "source": {
                "path": str(self.source.resolve()),
                "mtime": self.source.stat().st_mtime,
            },
            "filters": options["filters"],
            "conversionFlags": options["conversionFlags"],
            "verification": {"checked": False, "actualScans": 0},
            "msconvertWarnings": [],
        }
        _sidecar_path(product_path).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

    def _convert(self):
        with patch(
            "ms_reader.converter.find_msconvert",
            return_value=Path("C:/fake/msconvert.exe"),
        ):
            return convert_to_mzml(self.source, self.output)

    def test_an_empty_cached_product_is_not_reused(self) -> None:
        product_path = mzml_output_path(self.source, self.output)
        make_mzml(product_path, with_empty_spectrum_list=True)
        self._prepare(product_path)

        with self.assertRaises(MsError) as caught:
            self._convert()

        self.assertEqual(caught.exception.code, "NO_DATA_PRODUCED")

    def test_a_chromatogram_only_cache_is_reused_with_its_product_block(self) -> None:
        product_path = mzml_output_path(self.source, self.output)
        make_mzml(product_path, chromatograms=_CHROMATOGRAMS)
        self._prepare(product_path)

        result = self._convert()

        self.assertEqual(result["status"], "reused")
        product = result["verification"]["product"]  # type: ignore[index]
        self.assertEqual(product["spectra"], 0)
        self.assertEqual(product["chromatograms"], 2)
        self.assertTrue(any("ms_chromatogram" in item for item in result["warnings"]))

    def test_the_live_count_overrides_the_recorded_one(self) -> None:
        # sidecar 里记的是那次转换的结论；复用时"现在这份文件里有多少"要现场数，
        # 否则会出现 `actualScans: 0` 与 `product.spectra: 2` 互相矛盾。
        product_path = mzml_output_path(self.source, self.output)
        make_mzml(product_path, spectra=[(1.0, 100.0, 10.0), (2.0, 120.0, 20.0)])
        self._prepare(product_path)   # sidecar 写的是 actualScans: 0

        result = self._convert()

        self.assertEqual(result["verification"]["actualScans"], 2)
        self.assertEqual(result["verification"]["product"]["spectra"], 2)


if __name__ == "__main__":
    unittest.main()
