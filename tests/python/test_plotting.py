"""``ms_plot`` 的渲染层与服务层测试。

分两类：

* ``StyleTests`` —— 只碰参数校验，**不需要 matplotlib**，任何环境都跑；
* ``RenderTests`` / ``ServicePlotTests`` —— 真的落图，matplotlib 没装时**跳过**
  （``AGENTS.md`` 的"可缺依赖"口径：跳过是如实说明，不是伪装通过）。

判据只落在"文件存在 + 事实与输入一致 + 退化输入报错"三件事上：**不做像素比对**——
PNG 的字节跨版本/字体不稳定，拿它当断言等于钉住一个会漂的东西。
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

import _bootstrap  # noqa: F401

from ms_reader import plotting
from ms_reader.errors import MsError
from ms_reader.service import MsService

try:  # 渲染类用例需要它；没装就跳过，而不是让整套测试变红
    import matplotlib  # noqa: F401

    HAVE_MPL = True
except ImportError:  # pragma: no cover - 装好依赖后走不到这条
    HAVE_MPL = False


def _curve() -> tuple[np.ndarray, np.ndarray]:
    """一条 0–10 min、带一个峰的合成曲线（含一个 0 强度点用于对数轴用例）。"""

    rt = np.linspace(0.0, 10.0, 101)
    intensity = 1000.0 + 5000.0 * np.exp(-((rt - 5.0) ** 2) / 0.2)
    intensity[0] = 0.0
    return rt, intensity


class StyleTests(unittest.TestCase):
    """参数面：只有白名单能改，错的名字/类型必须报错。"""

    def test_unknown_style_key_is_rejected(self) -> None:
        with self.assertRaises(MsError) as ctx:
            plotting.validate_style({"fontsize": 12})
        self.assertEqual(ctx.exception.code, "PLOT_BAD_STYLE")
        self.assertIn("fontsize", ctx.exception.message)

    def test_negative_line_width_is_rejected(self) -> None:
        with self.assertRaises(MsError) as ctx:
            plotting.validate_style({"lineWidth": -1})
        self.assertEqual(ctx.exception.code, "PLOT_BAD_STYLE")

    def test_limits_must_be_ordered_pair(self) -> None:
        with self.assertRaises(MsError) as ctx:
            plotting.validate_style({"yLimits": [10, 1]})
        self.assertEqual(ctx.exception.code, "PLOT_BAD_STYLE")

    def test_unknown_preset_is_rejected(self) -> None:
        with self.assertRaises(MsError) as ctx:
            plotting.resolve_preset("print")
        self.assertEqual(ctx.exception.code, "PLOT_BAD_PRESET")

    def test_presets_cover_both_kinds(self) -> None:
        for name in plotting.PRESETS:
            preset = plotting.resolve_preset(name)
            self.assertIn("tic", preset["figsize"])
            self.assertIn("spectrum", preset["figsize"])
            self.assertGreater(preset["dpi"], 0)

    def test_whitelist_is_presentation_only(self) -> None:
        # 任何改变"数值"的键都不该出现在白名单里。
        for forbidden in ("normalize", "mzMin", "mzMax", "ppm", "topN"):
            self.assertNotIn(forbidden, plotting.STYLE_KEYS)


@unittest.skipUnless(HAVE_MPL, "matplotlib 未安装：跳过实际渲染用例")
class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _render_tic(self, **overrides: object) -> dict[str, object]:
        rt, intensity = _curve()
        options: dict[str, object] = {
            "path": self.dir / "tic.png",
            "fmt": "png",
            "dpi": 150,
            "preset_name": "default",
            "style": None,
            "log_y": False,
            "grid": None,
            "title": "synthetic",
            "x_label": "retention time (min)",
            "y_label": "TIC (counts)",
            "marks": None,
            "config_dir": self.dir / "_mplconfig",
        }
        options.update(overrides)
        return plotting.render_tic(rt, intensity, **options)  # type: ignore[arg-type]

    def test_tic_png_and_facts(self) -> None:
        facts = self._render_tic()
        image = self.dir / "tic.png"
        self.assertTrue(image.is_file())
        self.assertEqual(image.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        # 图幅事实与 dpi 自洽
        self.assertEqual(facts["widthPx"], int(round(facts["figsizeIn"][0] * facts["dpi"])))
        self.assertEqual(facts["heightPx"], int(round(facts["figsizeIn"][1] * facts["dpi"])))
        self.assertEqual(facts["clipped"], {"x": 0, "y": 0})
        self.assertEqual(facts["kind"], "tic")
        self.assertGreater(len(str(facts["fontFile"])), 0)

    def test_spectrum_png_and_labels(self) -> None:
        mz = np.array([100.0, 200.0, 300.0, 301.0])
        intensity = np.array([500.0, 1000.0, 8000.0, 1200.0])
        facts = plotting.render_spectrum(
            mz,
            intensity,
            path=self.dir / "spec.png",
            fmt="png",
            dpi=120,
            preset_name="compact",
            style={"colorPrimary": "tab:purple", "stemWidth": 0.9},
            grid=False,
            normalize=False,
            title="spectrum",
            x_label="m/z",
            y_label="intensity (counts)",
            label_peaks=[300.0],
            config_dir=self.dir / "_mplconfig",
        )
        self.assertTrue((self.dir / "spec.png").is_file())
        self.assertEqual(facts["appliedStyle"]["colorPrimary"], "tab:purple")
        self.assertEqual(facts["options"]["labelPeaks"], [300.0])

    def test_svg_format(self) -> None:
        self._render_tic(path=self.dir / "tic.svg", fmt="svg")
        head = (self.dir / "tic.svg").read_text(encoding="utf-8")[:200]
        self.assertIn("<svg", head)

    def test_limits_are_applied_and_clipping_is_counted(self) -> None:
        facts = self._render_tic(style={"yLimits": [0.0, 2000.0]})
        self.assertEqual(facts["yLimits"], [0.0, 2000.0])
        self.assertGreater(facts["clipped"]["y"], 0)

    def test_empty_series_is_refused(self) -> None:
        with self.assertRaises(MsError) as ctx:
            plotting.render_tic(
                np.array([]),
                np.array([]),
                path=self.dir / "none.png",
                fmt="png",
                dpi=100,
                preset_name="default",
                style=None,
                log_y=False,
                grid=None,
                title="",
                x_label="x",
                y_label="y",
                marks=None,
                config_dir=self.dir / "_mplconfig",
            )
        self.assertEqual(ctx.exception.code, "PLOT_NOTHING_TO_DRAW")
        self.assertFalse((self.dir / "none.png").exists())

    def test_all_zero_series_is_refused(self) -> None:
        rt = np.linspace(0.0, 1.0, 10)
        with self.assertRaises(MsError) as ctx:            plotting.render_tic(
                rt,
                np.zeros_like(rt),
                path=self.dir / "zero.png",
                fmt="png",
                dpi=100,
                preset_name="default",
                style=None,
                log_y=False,
                grid=None,
                title="",
                x_label="x",
                y_label="y",
                marks=None,
                config_dir=self.dir / "_mplconfig",
            )
        self.assertEqual(ctx.exception.code, "PLOT_ALL_ZERO")

    def test_log_axis_refuses_zero_intensity(self) -> None:
        with self.assertRaises(MsError) as ctx:
            self._render_tic(log_y=True)
        self.assertEqual(ctx.exception.code, "PLOT_LOG_REQUIRES_POSITIVE")
        self.assertFalse((self.dir / "tic.png").exists())


@unittest.skipUnless(HAVE_MPL, "matplotlib 未安装：跳过实际渲染用例")
class ServicePlotTests(unittest.TestCase):
    """服务层：图、CSV、sidecar 三件套，以及"同参同路径"。"""

    def setUp(self) -> None:
        from _fixtures import make_mzml

        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.mzml = make_mzml(
            self.dir / "sample.mzML",
            spectra=[
                {"rt": 1.0, "peaks": [(100.0, 5000.0), (200.0, 10000.0)]},
                {"rt": 2.0, "peaks": [(100.0, 3000.0), (200.0, 6000.0)]},
            ],
            chromatograms=[
                {
                    "id": "TIC",
                    "time": [0.5, 1.0, 1.5, 2.0],
                    "intensity": [10.0, 500.0, 900.0, 100.0],
                }
            ],
        )
        self.service = MsService()

    def tearDown(self) -> None:
        self.service.close()
        self._tmp.cleanup()

    def test_tic_writes_image_csv_and_sidecar(self) -> None:
        result = self.service.plot(str(self.mzml), kind="tic", output_dir=self.dir)
        image = Path(str(result["path"]))
        sidecar = Path(str(result["sidecarPath"]))
        csv_path = Path(str(result["csvPath"]))
        for path in (image, sidecar, csv_path):
            self.assertTrue(path.is_file(), path)

        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(payload["tool"], "ms_plot")
        self.assertEqual(payload["kind"], "tic")
        self.assertEqual(payload["data"]["pointCount"], 4)
        self.assertEqual(payload["query"]["sourceKind"], "chromatogram")
        self.assertEqual(payload["figure"]["dpi"], result["dpi"])
        self.assertIn("matplotlib", payload["backend"])

        # 图上的顶点与数据工具报的是同一批数
        tic = self.service.tic(str(self.mzml), output_dir=self.dir, write_csv=False)
        self.assertEqual(result["data"]["maxIntensity"], tic["maxIntensity"])
        self.assertEqual(
            result["data"]["apexRetentionTimeMin"], tic["apexRetentionTimeMin"]
        )

    def test_same_query_same_path(self) -> None:
        first = self.service.plot(str(self.mzml), kind="tic", output_dir=self.dir)
        second = self.service.plot(str(self.mzml), kind="tic", output_dir=self.dir)
        self.assertEqual(first["path"], second["path"])

    def test_presentation_change_gives_a_new_path(self) -> None:
        first = self.service.plot(str(self.mzml), kind="tic", output_dir=self.dir)
        second = self.service.plot(
            str(self.mzml), kind="tic", output_dir=self.dir, preset="compact"
        )
        self.assertNotEqual(first["path"], second["path"])
        self.assertTrue(Path(str(first["path"])).is_file())
        self.assertTrue(Path(str(second["path"])).is_file())

    def test_spectrum_plot(self) -> None:
        result = self.service.plot(
            str(self.mzml), kind="spectrum", retention_time=1.0, output_dir=self.dir
        )
        self.assertEqual(result["data"]["peakCount"], 2)
        self.assertTrue(Path(str(result["path"])).is_file())

    def test_read_level_separates_the_two_products(self) -> None:
        """同一 RT 上的 MS1 与 MS2 必须落到不同的图与 CSV。

        验收时抓到的缺陷：图的产物名由 query 摘要决定，而那份 query 没带级别，
        于是先画 MS2、再画 MS1 会**覆盖同一张图与同一份 CSV**。
        """

        from _fixtures import make_mzml

        mixed = make_mzml(
            self.dir / "mixed.mzML",
            spectra=[
                {"rt": 1.0, "peaks": [(100.0, 5000.0)], "ms_level": 1},
                {"rt": 1.0, "peaks": [(100.0, 7000.0), (150.0, 2000.0)], "ms_level": 2},
            ],
        )
        ms1 = self.service.plot(
            str(mixed), kind="spectrum", retention_time=1.0, output_dir=self.dir,
            read_ms_level=1,
        )
        ms2 = self.service.plot(
            str(mixed), kind="spectrum", retention_time=1.0, output_dir=self.dir,
            read_ms_level=2,
        )

        self.assertNotEqual(ms1["path"], ms2["path"])
        self.assertNotEqual(ms1["csvPath"], ms2["csvPath"])
        self.assertEqual(ms1["data"]["readMsLevel"], 1)
        self.assertEqual(ms2["data"]["readMsLevel"], 2)
        self.assertEqual(ms1["data"]["peakCount"], 1)
        self.assertEqual(ms2["data"]["peakCount"], 2)

    def test_read_level_is_refused_for_a_tic(self) -> None:
        with self.assertRaises(MsError) as ctx:
            self.service.plot(
                str(self.mzml), kind="tic", output_dir=self.dir, read_ms_level=2
            )
        self.assertEqual(ctx.exception.code, "PLOT_LEVEL_NEEDS_SPECTRUM")

    def test_spectrum_numbers_match_the_data_tool(self) -> None:
        """两个工具报同一个查询时，数字**逐字相等**（不是"差不多"）。

        验收时抓到的第二处缺陷：`ms_plot` 回传全精度 ``338.3438064564031``，而
        ``ms_spectrum`` 的摘要 round 到 6 位 —— 同一份数据在两个工具里说得不一样。
        （`ms_spectrum` 把最强峰叫 ``basePeakIntensity``，所以这里按名字对齐后比。）
        """

        plot = self.service.plot(
            str(self.mzml), kind="spectrum", retention_time=1.0, output_dir=self.dir
        )
        data = self.service.spectrum(str(self.mzml), retention_time=1.0, output_dir=self.dir)
        self.assertEqual(plot["data"]["basePeakMz"], data["basePeakMz"])
        self.assertEqual(plot["data"]["maxIntensity"], data["basePeakIntensity"])
        self.assertEqual(plot["data"]["totalIntensity"], data["totalIntensity"])
        self.assertEqual(plot["data"]["peakCount"], data["peakCount"])

    def test_plot_csv_has_the_data_tool_name(self) -> None:
        """同一个查询，图和数据工具必须落到**同一个 CSV**（不是两份同内容不同名）。

        这条是验收时抓到的真缺陷：绘图侧把 `spectrum_` 前缀叠了两次，得到
        ``spectrum_spectrum_rt1.0000min_nearest_*.csv``。
        """

        plot_spectrum = self.service.plot(
            str(self.mzml), kind="spectrum", retention_time=1.0, output_dir=self.dir
        )
        data_spectrum = self.service.spectrum(
            str(self.mzml), retention_time=1.0, output_dir=self.dir
        )
        self.assertEqual(plot_spectrum["csvPath"], data_spectrum["csvPath"])
        self.assertNotIn(
            "spectrum_spectrum_", Path(str(plot_spectrum["csvPath"])).name
        )

        plot_tic = self.service.plot(str(self.mzml), kind="tic", output_dir=self.dir)
        data_tic = self.service.tic(str(self.mzml), output_dir=self.dir)
        self.assertEqual(plot_tic["csvPath"], data_tic["csvPath"])


class ServiceValidationTests(unittest.TestCase):
    """校验在取数之前就挡下来——不需要 matplotlib。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.service = MsService()

    def tearDown(self) -> None:
        self.service.close()
        self._tmp.cleanup()

    def test_bad_kind(self) -> None:
        with self.assertRaises(MsError) as ctx:
            self.service.plot("ignored.mzML", kind="eic", output_dir=self.dir)
        self.assertEqual(ctx.exception.code, "PLOT_BAD_KIND")

    def test_bad_format(self) -> None:
        with self.assertRaises(MsError) as ctx:
            self.service.plot("ignored.mzML", kind="tic", fmt="tiff", output_dir=self.dir)
        self.assertEqual(ctx.exception.code, "PLOT_BAD_FORMAT")

    def test_bad_dpi(self) -> None:
        with self.assertRaises(MsError) as ctx:
            self.service.plot("ignored.mzML", kind="tic", dpi=5000, output_dir=self.dir)
        self.assertEqual(ctx.exception.code, "PLOT_BAD_DPI")

    def test_spectrum_needs_retention_time(self) -> None:
        with self.assertRaises(MsError) as ctx:
            self.service.plot("ignored.mzML", kind="spectrum", output_dir=self.dir)
        self.assertEqual(ctx.exception.code, "PLOT_MISSING_RETENTION_TIME")


if __name__ == "__main__":
    unittest.main()
