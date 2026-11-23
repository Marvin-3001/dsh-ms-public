"""命令行入口：不装插件也能直接用这套能力。

用法示例::

    python -m ms_reader probe "E:/data/sample.d"
    python -m ms_reader convert "E:/data/sample.d"
    python -m ms_reader tic "E:/data/sample.d" --source-kind spectra
    python -m ms_reader chromatogram "E:/data/srm.mzML" --mode list
    python -m ms_reader chromatogram "E:/data/srm.mzML" --mode get --id "SRM SIC 87,46"
    python -m ms_reader spectrum "E:/data/sample.d" --rt 12.34 --mode apex
    python -m ms_reader scans "E:/data/sample.d" --stride 10
    python -m ms_reader eic "E:/data/sample.d" --mz 100.05 --ppm 10 --scan-ms-level 1
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from typing import Any

from .errors import MsError
from .service import MsService


def _json_default(value: Any) -> Any:
    """兜底处理 numpy 标量等不可直接序列化的类型。"""

    item = getattr(value, "item", None)
    if callable(item):
        return item()
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def _dump(payload: dict[str, Any]) -> None:
    """把结果以 UTF-8 JSON 打到标准输出。"""

    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))
    sys.stdout.write("\n")


def _add_common(parser: argparse.ArgumentParser) -> None:
    """加上所有子命令共用的参数。"""

    parser.add_argument(
        "source",
        help="安捷伦 .d 目录、Thermo .raw 文件，或 .mzML 文件（按内容识别，不看后缀）",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="mzML 与派生 CSV 的输出目录；默认 <当前目录>/output/dsh-ms",
    )


def _add_convert_options(parser: argparse.ArgumentParser) -> None:
    """加上转换相关参数。"""

    parser.add_argument(
        "--peak-picking",
        choices=("vendor", "cwt", "true", "none"),
        default="vendor",
        help="vendor=厂商 DLL 质心化；cwt=ProteoWizard 小波算法；true=布尔式同义写法；"
        "none=不质心化，保留 profile 原始点（文件可大一个数量级，且 --ms-level 会被拒绝）",
    )
    parser.add_argument("--threshold-mode", choices=("absolute", "relative"), default=None)
    parser.add_argument("--threshold-value", type=float, default=None)
    parser.add_argument(
        "--threshold-orientation",
        choices=("most-intense", "least-intense"),
        default="most-intense",
    )
    parser.add_argument("--msconvert-path", default=None)
    parser.add_argument(
        "--ms-level",
        default=None,
        help="峰检测应用的 ms level（msconvert 的 int_set；不填按 '1-' 即所有水平）。"
        "它不筛选写出的谱：未覆盖的级数会以未质心化（profile）的形式留下。"
        "与 --peak-picking none 互斥——那时它没有任何作用，会被拒绝",
    )
    parser.add_argument(
        "--keep-ms-levels",
        default=None,
        help="只保留这些级数的谱（msconvert 的谱表过滤器，如 '2'）。"
        "与 --ms-level 不是一回事：这个会真的丢掉谱，因而谱数会变少",
    )
    parser.add_argument(
        "--sim-as-spectra",
        action="store_true",
        help="把 SIM 写成谱图而不是色谱（Thermo 的 SIM 默认只存在色谱里）",
    )
    parser.add_argument(
        "--srm-as-spectra",
        action="store_true",
        help="把 SRM/PRM 写成谱图而不是色谱",
    )
    parser.add_argument("--timeout-s", type=float, default=1800.0)
    parser.add_argument("--overwrite", action="store_true")


def _convert_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """从命令行参数取出转换选项。"""

    return {
        "peak_picking": args.peak_picking,
        "threshold_mode": args.threshold_mode,
        "threshold_value": args.threshold_value,
        "threshold_orientation": args.threshold_orientation,
        "ms_level": args.ms_level,
        "keep_ms_levels": args.keep_ms_levels,
        "sim_as_spectra": args.sim_as_spectra,
        "srm_as_spectra": args.srm_as_spectra,
        "msconvert_path": args.msconvert_path,
        "timeout_s": args.timeout_s,
    }


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""

    parser = argparse.ArgumentParser(
        prog="ms_reader",
        description=(
            "厂商原始数据（安捷伦 .d / Thermo .raw）-> mzML 转换，"
            "以及 TIC 与任意保留时间质谱的读取。"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe = subparsers.add_parser("probe", help="读元数据，不转换")
    _add_common(probe)
    probe.add_argument("--shallow", action="store_true", help="mzML 只做浅层概况")
    probe.add_argument(
        "--metadata-depth",
        choices=("summary", "full"),
        default="summary",
        help="acquisition 的展开程度：summary（默认）只给常用字段与计数，full 展开设备与样品字段",
    )
    probe.add_argument(
        "--levels",
        action="store_true",
        help="额外给出逐级谱数（Thermo 会多跑一次 spectrum_table，数秒）",
    )
    probe.add_argument(
        "--no-redact-paths",
        action="store_true",
        help="不把样品/方法路径换成本文件名占位（默认脱敏；只在本机排查时用）",
    )
    probe.add_argument("--msconvert-path", default=None)

    convert = subparsers.add_parser("convert", help="厂商原始数据转 mzML")
    _add_common(convert)
    _add_convert_options(convert)

    tic = subparsers.add_parser("tic", help="提取 TIC")
    _add_common(tic)
    _add_convert_options(tic)
    tic.add_argument(
        "--source-kind", choices=("chromatogram", "spectra"), default="chromatogram"
    )
    tic.add_argument("--mz-min", type=float, default=None)
    tic.add_argument("--mz-max", type=float, default=None)
    tic.add_argument("--no-csv", action="store_true")
    tic.add_argument("--no-compare", action="store_true")
    tic.add_argument("--top-n", type=int, default=10, help="内联回传的强度最高点数")

    chromatogram = subparsers.add_parser(
        "chromatogram", help="列出 mzML 的色谱图，或取其中一条的曲线"
    )
    _add_common(chromatogram)
    _add_convert_options(chromatogram)
    chromatogram.add_argument(
        "--mode", choices=("list", "get"), default="list", help="list（默认）或 get"
    )
    chromatogram.add_argument(
        "--id", default=None, help="get 用：色谱 id，如 'SRM SIC 87,46'"
    )
    chromatogram.add_argument("--index", type=int, default=None, help="get 用：0 基下标")
    chromatogram.add_argument(
        "--limit", type=int, default=20, help="list 内联的条数上限（完整表落 CSV）"
    )
    chromatogram.add_argument("--top-n", type=int, default=5, help="get 内联的最强点数")
    chromatogram.add_argument("--no-csv", action="store_true")

    spectrum = subparsers.add_parser("spectrum", help="读取指定保留时间的质谱")
    _add_common(spectrum)
    _add_convert_options(spectrum)
    spectrum.add_argument("--rt", type=float, required=True, help="目标保留时间（分钟）")
    spectrum.add_argument("--mode", choices=("nearest", "apex", "window"), default="nearest")
    spectrum.add_argument("--window-min", type=float, default=0.05)
    spectrum.add_argument("--merge", choices=("sum", "mean"), default="sum")
    spectrum.add_argument("--merge-tolerance", type=float, default=0.01)
    spectrum.add_argument("--mz-min", type=float, default=None)
    spectrum.add_argument("--mz-max", type=float, default=None)
    spectrum.add_argument("--min-intensity", type=float, default=None)
    spectrum.add_argument("--normalize", action="store_true")
    spectrum.add_argument("--top-n", type=int, default=20)
    spectrum.add_argument(
        "--max-inline-peaks",
        type=int,
        default=None,
        help="峰数不超过该值时整张峰表内联返回；不填则用与工具 schema 一致的默认上限",
    )
    spectrum.add_argument("--no-csv", action="store_true")

    scans = subparsers.add_parser("scans", help="枚举每个保留时间点")
    _add_common(scans)
    _add_convert_options(scans)
    scans.add_argument("--stride", type=int, default=1)
    scans.add_argument("--mz-min", type=float, default=None)
    scans.add_argument("--mz-max", type=float, default=None)
    scans.add_argument("--no-csv", action="store_true")
    scans.add_argument("--max-records-inline", type=int, default=200)

    eic = subparsers.add_parser("eic", help="提取一个离子的 EIC（提取离子色谱）")
    _add_common(eic)
    _add_convert_options(eic)
    eic.add_argument("--mz", type=float, required=True, help="离子中心 m/z（Th）")
    eic.add_argument(
        "--ppm",
        type=float,
        default=None,
        help="相对容差（ppm）：窗口半宽 = mz × ppm × 1e-6，缺省 10。"
        "标称质量 / 单位分辨数据不要用缺省值（框不住任何峰），改给 --tol-da",
    )
    eic.add_argument(
        "--tol-da",
        type=float,
        default=None,
        help="绝对容差（Da）：窗口半宽 = tolDa；给了它就不使用 ppm。与 --ppm 互斥",
    )
    eic.add_argument(
        "--label", default=None, help="曲线名字（缺省由 m/z 生成，如 mz100.05）"
    )
    eic.add_argument(
        "--scan-ms-level",
        type=int,
        default=None,
        help="只看这一级数的谱（1=MS1，2=MS2）。缺省时：文件只有一级就用它，多于一级则拒答",
    )
    eic.add_argument("--combine", choices=("sum", "max"), default="sum")
    eic.add_argument("--rt-min", type=float, default=None)
    eic.add_argument("--rt-max", type=float, default=None)
    eic.add_argument("--stride", type=int, default=1)
    eic.add_argument("--top-n", type=int, default=5)
    eic.add_argument("--no-csv", action="store_true")

    peaks = subparsers.add_parser(
        "peaks", help="全部扫描 × 全部峰：概览（默认）或按选区导出 5 列长表"
    )
    _add_common(peaks)
    _add_convert_options(peaks)
    peaks.add_argument("--mode", choices=("overview", "export"), default="overview")
    peaks.add_argument(
        "--scan-ms-level",
        type=int,
        default=None,
        help="只看这一级数的谱（1=MS1，2=MS2）。缺省时：文件只有一级就用它，"
        "多于一级时概览只回级数清单、导出拒答",
    )
    peaks.add_argument("--rt-min", type=float, default=None)
    peaks.add_argument("--rt-max", type=float, default=None)
    peaks.add_argument("--mz-min", type=float, default=None)
    peaks.add_argument("--mz-max", type=float, default=None)
    peaks.add_argument("--min-intensity", type=float, default=None)
    peaks.add_argument("--min-relative-percent", type=float, default=None)
    peaks.add_argument("--slice-min", type=float, default=None, help="概览切片宽度（分钟）")
    peaks.add_argument("--max-slices", type=int, default=None, help="概览切片上限，缺省 24")
    peaks.add_argument("--top-peaks", type=int, default=None, help="每切片返回几个峰，缺省 5")
    peaks.add_argument(
        "--overview-ppm", type=float, default=None, help="概览并峰容差，缺省 10 ppm"
    )
    peaks.add_argument(
        "--targets-mz", type=float, nargs="+", default=None, help="导出用的目标 m/z 列表"
    )
    peaks.add_argument("--targets-ppm", type=float, default=None)
    peaks.add_argument("--targets-tol-da", type=float, default=None)
    peaks.add_argument("--compress", action="store_true", help="导出写 .csv.gz")
    peaks.add_argument("--max-rows-per-file", type=int, default=0)
    peaks.add_argument("--no-csv", action="store_true", help="导出只算不写")
    peaks.add_argument(
        "--allow-profile", action="store_true", help="接受逐谱声明为 profile 的文件"
    )

    plot = subparsers.add_parser(
        "plot", help="把 TIC / 质谱图画成图片（PNG/SVG/PDF），并落一份 sidecar"
    )
    _add_common(plot)
    _add_convert_options(plot)
    plot.add_argument("--kind", choices=("tic", "spectrum"), required=True)
    plot.add_argument("--format", choices=("png", "svg", "pdf"), default="png")
    plot.add_argument(
        "--dpi", type=int, default=None, help="缺省按 preset：default/compact 150，publication 300"
    )
    plot.add_argument(
        "--preset", choices=("default", "compact", "publication"), default="default"
    )
    plot.add_argument(
        "--style",
        default=None,
        help="JSON 对象，只接受白名单键（figsize/fontSize/lineWidth/xLimits/…，见 README）",
    )
    plot.add_argument("--grid", choices=("on", "off"), default=None)
    plot.add_argument("--title", default=None)
    plot.add_argument("--x-label", default=None)
    plot.add_argument("--y-label", default=None)
    plot.add_argument("--source-kind", choices=("chromatogram", "spectra"), default="chromatogram")
    plot.add_argument("--mz-min", type=float, default=None)
    plot.add_argument("--mz-max", type=float, default=None)
    plot.add_argument("--log-y", action="store_true")
    plot.add_argument("--mark-rt", type=float, nargs="*", default=None, help="要竖线标注的保留时间")
    plot.add_argument("--rt", type=float, default=None, help="kind=spectrum 时必填")
    plot.add_argument("--mode", choices=("nearest", "apex", "window"), default="nearest")
    plot.add_argument("--window-min", type=float, default=0.05)
    plot.add_argument("--merge", choices=("sum", "mean"), default="sum")
    plot.add_argument("--merge-tolerance", type=float, default=0.01)
    plot.add_argument("--min-intensity", type=float, default=None)
    plot.add_argument("--normalize", action="store_true")
    plot.add_argument(
        "--label-peaks", type=float, nargs="*", default=None, help="要标注的 m/z（取最近峰）"
    )
    plot.add_argument("--no-csv", action="store_true")

    return parser


def run(args: argparse.Namespace) -> dict[str, Any]:
    """执行一个子命令并返回结果字典。"""

    service = MsService()
    try:
        if args.command == "probe":
            return service.probe(
                args.source,
                output_dir=args.output_dir,
                deep=not args.shallow,
                metadata_depth=args.metadata_depth,
                levels=args.levels,
                redact_paths=not args.no_redact_paths,
                msconvert_path=args.msconvert_path,
            )

        if args.command == "convert":
            return service.convert(
                args.source,
                output_dir=args.output_dir,
                overwrite=args.overwrite,
                **_convert_kwargs(args),
            )

        if args.command == "tic":
            return service.tic(
                args.source,
                output_dir=args.output_dir,
                source_kind=args.source_kind,
                mz_min=args.mz_min,
                mz_max=args.mz_max,
                compare=not args.no_compare,
                write_csv=not args.no_csv,
                top_n=args.top_n,
                **_convert_kwargs(args),
            )

        if args.command == "chromatogram":
            return service.chromatograms(
                args.source,
                output_dir=args.output_dir,
                mode=args.mode,
                chromatogram_id=args.id,
                chromatogram_index=args.index,
                limit=args.limit,
                top_n=args.top_n,
                write_csv=not args.no_csv,
                **_convert_kwargs(args),
            )

        if args.command == "spectrum":
            inline = (
                {}
                if args.max_inline_peaks is None
                else {"max_inline_peaks": args.max_inline_peaks}
            )
            return service.spectrum(
                args.source,
                retention_time=args.rt,
                output_dir=args.output_dir,
                mode=args.mode,
                window_min=args.window_min,
                merge=args.merge,
                merge_tolerance=args.merge_tolerance,
                mz_min=args.mz_min,
                mz_max=args.mz_max,
                min_intensity=args.min_intensity,
                normalize=args.normalize,
                top_n=args.top_n,
                write_csv=not args.no_csv,
                **inline,
                **_convert_kwargs(args),
            )

        if args.command == "scans":
            return service.scans(
                args.source,
                output_dir=args.output_dir,
                stride=args.stride,
                mz_min=args.mz_min,
                mz_max=args.mz_max,
                write_csv=not args.no_csv,
                max_records_inline=args.max_records_inline,
                **_convert_kwargs(args),
            )

        if args.command == "eic":
            return service.eic(
                args.source,
                mz=args.mz,
                output_dir=args.output_dir,
                ppm=args.ppm,
                tol_da=args.tol_da,
                label=args.label,
                scan_ms_level=args.scan_ms_level,
                combine=args.combine,
                rt_min=args.rt_min,
                rt_max=args.rt_max,
                stride=args.stride,
                top_n=args.top_n,
                write_csv=not args.no_csv,
                **_convert_kwargs(args),
            )

        if args.command == "peaks":
            return service.peaks(
                args.source,
                mode=args.mode,
                output_dir=args.output_dir,
                scan_ms_level=args.scan_ms_level,
                rt_min=args.rt_min,
                rt_max=args.rt_max,
                mz_min=args.mz_min,
                mz_max=args.mz_max,
                min_intensity=args.min_intensity,
                min_relative_percent=args.min_relative_percent,
                slice_min=args.slice_min,
                max_slices=24 if args.max_slices is None else args.max_slices,
                top_peaks=5 if args.top_peaks is None else args.top_peaks,
                overview_ppm=10.0 if args.overview_ppm is None else args.overview_ppm,
                targets_mz=args.targets_mz,
                targets_ppm=args.targets_ppm,
                targets_tol_da=args.targets_tol_da,
                compress=args.compress,
                max_rows_per_file=args.max_rows_per_file,
                write_csv=not args.no_csv,
                allow_profile=args.allow_profile,
                **_convert_kwargs(args),
            )

        if args.command == "plot":
            style = None
            if args.style:
                try:
                    style = json.loads(args.style)
                except json.JSONDecodeError as error:
                    raise MsError(
                        "BAD_ARGUMENT_TYPE", f"--style 不是合法 JSON：{error}"
                    ) from error
            return service.plot(
                args.source,
                kind=args.kind,
                output_dir=args.output_dir,
                fmt=args.format,
                dpi=args.dpi,
                preset=args.preset,
                style=style,
                grid=None if args.grid is None else (args.grid == "on"),
                title=args.title,
                x_label=args.x_label,
                y_label=args.y_label,
                source_kind=args.source_kind,
                mz_min=args.mz_min,
                mz_max=args.mz_max,
                log_y=args.log_y,
                marks=args.mark_rt,
                retention_time=args.rt,
                mode=args.mode,
                window_min=args.window_min,
                merge=args.merge,
                merge_tolerance=args.merge_tolerance,
                min_intensity=args.min_intensity,
                normalize=args.normalize,
                label_peaks=args.label_peaks,
                write_csv=not args.no_csv,
                **_convert_kwargs(args),
            )

        raise MsError("UNKNOWN_COMMAND", f"未知子命令：{args.command}")
    finally:
        service.close()


def main(argv: list[str] | None = None) -> int:
    """CLI 主函数。

    ``stdout`` 只放最终那份 JSON：第三方库的 print 会把管道里的输出打坏（实测 pymzML
    对没有 index 的 mzML 会连打两条 ``[Warning] Not index found …``），所以执行期间
    一切 stdout 都改道 stderr，``_dump`` 才恢复原样。
    """

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            payload = run(args)
        _dump(payload)
    except MsError as error:
        _dump({"ok": False, "error": error.to_dict()})
        return 2
    except Exception as error:  # noqa: BLE001 - CLI 不该抛 traceback
        _dump({"ok": False, "error": {"code": "INTERNAL", "message": f"{type(error).__name__}: {error}"}})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
