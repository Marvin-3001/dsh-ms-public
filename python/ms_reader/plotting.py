"""把**已经算好的数组**画成图（TIC / 质谱图）。

三条边界（与 ``README`` 的「已知限制」一一对应）：

* **不取数**：数组由调用方（``MsService.plot``）从 ``mzml_reader`` 的既有函数取来
  （``tic_curve`` / ``spectrum_at``），本模块不认识 mzML，也不重新选谱。
* **不重算**：这里只做呈现——不重新求和、不重新找峰、不算 ppm。图上每个数值都来自
  传进来的数组，因此"图上的最大值"与 ``ms_tic`` / ``ms_spectrum`` 报的
  ``maxIntensity`` 不可能是两个数。
* **不污染**：matplotlib 惰性 import（只有真要画图才付这笔钱）、Agg 后端（无 GUI）、
  ``rc_context`` 隔离（一次调用的样式不会漏到下一次）、``MPLCONFIGDIR`` 在 import
  之前 pin 到可写目录（默认位置 ``~/.matplotlib`` 在沙箱允许范围之外）。

样式分三层，这是"既规范又留自由度"的落点：

1. **预设**（``PRESETS``）：``default`` / ``compact`` / ``publication`` 三个整档，
   把"图该长什么样"的默认值写死在这里；
2. **白名单覆盖**（``STYLE_KEYS``）：只有列出来的键能被改，未知键**报错而不是忽略**
   ——忽略会让人以为样式生效了；
3. **逃生口**：超出白名单的用法请自己写脚本读 CSV。本模块不打算长成一个绘图库。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np

from .errors import MsError

#: 默认预设名。
DEFAULT_PRESET = "default"

#: 渲染器版本。**任何会改变图像内容的实现改动都要 +1**：它进绘图签名，于是老图不会被
#: 新代码静默覆盖（否则同一路径会得到一张字节不同、却"看着还是那张图"的文件）。
RENDERER_VERSION = "2"

#: 允许的输出格式。PNG 是宿主 GUI 能直接内联预览的那一种。
OUTPUT_FORMATS = ("png", "svg", "pdf")

#: 三个整档的默认值，``figsize`` 按 kind 分开。数值是"屏幕阅读"与"印刷"两头的起点。
PRESETS: dict[str, dict[str, Any]] = {
    "default": {
        "dpi": 150,
        "figsize": {"tic": (10.0, 3.6), "spectrum": (10.0, 4.0)},
        "fontSize": 9,
        "titleSize": 10,
        "labelSize": 9,
        "tickSize": 8,
        "lineWidth": 1.0,
        "stemWidth": 0.6,
        "grid": True,
        "gridStyle": ":",
        "spineTop": True,
        "spineRight": True,
    },
    "compact": {
        "dpi": 120,
        "figsize": {"tic": (7.0, 2.8), "spectrum": (7.0, 3.0)},
        "fontSize": 8,
        "titleSize": 9,
        "labelSize": 8,
        "tickSize": 7,
        "lineWidth": 1.0,
        "stemWidth": 0.5,
        "grid": True,
        "gridStyle": ":",
        "spineTop": True,
        "spineRight": True,
    },
    "publication": {
        "dpi": 300,
        "figsize": {"tic": (3.5, 2.4), "spectrum": (3.5, 2.6)},
        "fontSize": 7,
        "titleSize": 8,
        "labelSize": 7,
        "tickSize": 6,
        "lineWidth": 0.8,
        "stemWidth": 0.4,
        "grid": False,
        "gridStyle": ":",
        "spineTop": False,
        "spineRight": False,
    },
}

#: 可以被 ``style`` 覆盖的键（**白名单**）。值里写的是这个键接受什么。
#: 只有"呈现"类参数在这里；任何会改变数值的（求和方式、选峰规则、容差）都不允许从
#: 绘图入口改——它们属于 ``ms_tic`` / ``ms_spectrum`` 的参数面。
STYLE_KEYS: dict[str, str] = {
    "figsize": "两个正数 [宽, 高]（英寸）",
    "fontFamily": "字体族名，例如 'DejaVu Sans'；中文需本机有 CJK 字体",
    "fontSize": "基础字号（pt）",
    "titleSize": "标题字号（pt）",
    "labelSize": "轴标签字号（pt）",
    "tickSize": "刻度字号（pt）",
    "lineWidth": "曲线线宽（pt）",
    "stemWidth": "谱图竖线线宽（pt）",
    "grid": "是否画网格（布尔）",
    "gridStyle": "网格线型，例如 ':'、'--'",
    "spineTop": "是否保留上边框（布尔）",
    "spineRight": "是否保留右边框（布尔）",
    "xLimits": "[下限, 上限]；显式裁掉数据时会在 sidecar 的 clipped 里记账",
    "yLimits": "[下限, 上限]；同上",
    "colorPrimary": "主曲线颜色（任何 matplotlib 认的颜色写法）",
}


def resolve_preset(name: str) -> dict[str, Any]:
    """取一个预设；不认识的名字**报错**，不悄悄退回 default。"""

    if name not in PRESETS:
        raise MsError(
            "PLOT_BAD_PRESET", f"preset 只能是 {sorted(PRESETS)} 之一，收到 {name!r}。"
        )
    return PRESETS[name]


def validate_style(style: dict[str, Any] | None) -> dict[str, Any]:
    """校验 ``style``：只接受白名单键，类型不对当场报错。

    **不认识的键报错而不是忽略**——静默忽略会让人以为样式生效了，而图看起来"就是没改"。
    """

    if style is None:
        return {}
    if not isinstance(style, dict):
        raise MsError(
            "PLOT_BAD_STYLE", f"style 应为对象（键值对），收到 {type(style).__name__}。"
        )
    unknown = sorted(key for key in style if key not in STYLE_KEYS)
    if unknown:
        raise MsError(
            "PLOT_BAD_STYLE",
            f"style 里有不支持的键 {unknown}；允许的键：{'、'.join(sorted(STYLE_KEYS))}。"
            "需要白名单之外的画法，请自己读 CSV 画（本工具不打算长成绘图库）。",
        )

    cleaned: dict[str, Any] = {}
    for key, value in style.items():
        if key in ("figsize", "xLimits", "yLimits"):
            if (
                not isinstance(value, (list, tuple))
                or len(value) != 2
                or not all(
                    isinstance(item, (int, float)) and not isinstance(item, bool)
                    for item in value
                )
            ):
                raise MsError(
                    "PLOT_BAD_STYLE",
                    f"style.{key} 应为两个数字的数组，收到 {value!r}。",
                )
            pair = (float(value[0]), float(value[1]))
            if pair[0] >= pair[1]:
                raise MsError(
                    "PLOT_BAD_STYLE",
                    f"style.{key} 的下限必须小于上限，收到 {value!r}。",
                )
            cleaned[key] = pair
        elif key in ("grid", "spineTop", "spineRight"):
            if not isinstance(value, bool):
                raise MsError(
                    "PLOT_BAD_STYLE",
                    f"style.{key} 应为布尔，收到 {type(value).__name__}。",
                )
            cleaned[key] = value
        elif key in (
            "fontSize",
            "titleSize",
            "labelSize",
            "tickSize",
            "lineWidth",
            "stemWidth",
        ):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise MsError(
                    "PLOT_BAD_STYLE", f"style.{key} 应为数字，收到 {value!r}。"
                )
            if float(value) <= 0:
                raise MsError(
                    "PLOT_BAD_STYLE", f"style.{key} 必须为正数，收到 {value!r}。"
                )
            cleaned[key] = float(value)
        else:
            if not isinstance(value, str) or not value.strip():
                raise MsError(
                    "PLOT_BAD_STYLE",
                    f"style.{key} 应为非空字符串，收到 {value!r}。",
                )
            cleaned[key] = value.strip()
    return cleaned


def config_dir_for(output_dir: str | Path | None) -> Path | None:
    """给 matplotlib 找一个可写的配置目录（字体缓存会写进去）。

    ``~/.matplotlib`` 在"只允许写工作区"的沙箱里通常写不了，所以默认放到产物根下的
    ``_mplconfig``：随产物走、可删、不污染用户目录。调用方显式给了 ``MPLCONFIGDIR``
    时以环境变量为准（matplotlib 自己的规矩），此时返回 None。
    """

    if os.environ.get("MPLCONFIGDIR"):
        return None
    if output_dir is None:
        return None
    target = Path(output_dir) / "_mplconfig"
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        # 建不出来不静默换别处：交回 matplotlib 的默认行为，sidecar 记 configDir=null。
        return None
    return target


def _mpl(config_dir: Path | None) -> tuple[Any, Any]:
    """惰性导入 matplotlib，并把后端与配置目录定下来。"""

    if config_dir is not None:
        # **必须在 import matplotlib 之前**：字体缓存路径在导入期就算好了。
        os.environ.setdefault("MPLCONFIGDIR", str(config_dir))
    try:
        import matplotlib
    except ImportError as error:  # pragma: no cover - 装好依赖后走不到这条
        raise MsError(
            "PLOT_BACKEND_MISSING",
            "这台机器没有安装 matplotlib，画不了图；其余七个工具不受影响。"
            f"装法见 README「已知限制」（{error}）。",
        ) from error
    matplotlib.use("Agg", force=True)
    import matplotlib.pyplot as plt

    return matplotlib, plt


def _rc_params(
    preset: dict[str, Any], style: dict[str, Any], grid: bool | None
) -> dict[str, Any]:
    """把预设 + 白名单覆盖拼成一份 rcParams（用 rc_context 应用，不污染全局）。"""

    def pick(key: str) -> Any:
        return style.get(key, preset[key])

    families = (
        [style["fontFamily"]]
        if "fontFamily" in style
        else ["DejaVu Sans", "Arial", "sans-serif"]
    )
    return {
        "font.family": "sans-serif",
        "font.sans-serif": families,
        "font.size": pick("fontSize"),
        "axes.titlesize": pick("titleSize"),
        "axes.labelsize": pick("labelSize"),
        "xtick.labelsize": pick("tickSize"),
        "ytick.labelsize": pick("tickSize"),
        "lines.linewidth": pick("lineWidth"),
        "axes.grid": pick("grid") if grid is None else grid,
        "grid.linestyle": pick("gridStyle"),
        "grid.alpha": 0.5,
        "axes.spines.top": pick("spineTop"),
        "axes.spines.right": pick("spineRight"),
        "figure.autolayout": False,
    }


def _require_points(x: np.ndarray, y: np.ndarray, kind: str) -> None:
    """退化输入必须报具体错误——**绝不产出一张空白图**。

    空白图会被读成"这份数据没有东西"，而那与"窗口筛空了"是两件事。
    """

    if x.size == 0 or y.size == 0:
        raise MsError(
            "PLOT_NOTHING_TO_DRAW",
            f"要为{kind}画图，但取到的数据是 0 个点。"
            "常见原因：mzMin/mzMax 把窗口筛空了，或这份文件在该选择下没有谱。"
            "换一个窗口/模式再看，或先用 ms_tic / ms_spectrum 确认取到了数据。",
        )
    if not np.isfinite(y).any() or float(np.nanmax(y)) <= 0.0:
        raise MsError(
            "PLOT_ALL_ZERO",
            f"{kind}的强度全为 0 或全为非有限值，画出来是一条贴底的直线。"
            "请先核对数据（例如这份文件在这个时间窗口里是不是真的没有响应）。",
        )


def _figsize(
    preset: dict[str, Any], style: dict[str, Any], kind: str
) -> tuple[float, float]:
    """图幅：``style.figsize`` > 预设按 kind 给的值。"""

    if "figsize" in style:
        return style["figsize"]
    return preset["figsize"][kind]


def _resolved_font(matplotlib: Any) -> str:
    """实际命中的字体文件——中文变成方块时，这一条能直接说明是字体没命中。

    注意：``FontProperties(family="sans-serif")`` 会抛 ``ParseException``（fontconfig 式
    族名解析不接受连字符），必须传**族名列表**，用 rcParams 里已经生效的那一串。
    """

    from matplotlib import font_manager

    families = list(matplotlib.rcParams.get("font.sans-serif") or [])
    try:
        return str(font_manager.findfont(font_manager.FontProperties(family=families)))
    except Exception:  # pragma: no cover - 字体子系统异常不该拖垮绘图
        return "unknown"


def _finish(
    fig: Any,
    ax: Any,
    plt: Any,
    path: Path,
    dpi: int,
    font: str,
    x: np.ndarray,
    y: np.ndarray,
    style: dict[str, Any],
    extra: dict[str, Any],
) -> dict[str, Any]:
    """收尾：应用显式坐标范围、给"被裁掉的点"记账、保存并返回图面事实。"""

    clipped = {"x": 0, "y": 0}
    if "xLimits" in style:
        low, high = style["xLimits"]
        clipped["x"] = int(np.count_nonzero((x < low) | (x > high)))
        ax.set_xlim(low, high)
    if "yLimits" in style:
        low, high = style["yLimits"]
        clipped["y"] = int(np.count_nonzero((y < low) | (y > high)))
        ax.set_ylim(low, high)

    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=dpi)
    width_px = int(round(fig.get_figwidth() * dpi))
    height_px = int(round(fig.get_figheight() * dpi))
    figsize = [round(float(fig.get_figwidth()), 3), round(float(fig.get_figheight()), 3)]
    x_limits = [round(float(value), 6) for value in ax.get_xlim()]
    y_limits = [round(float(value), 6) for value in ax.get_ylim()]
    plt.close(fig)
    return {
        "widthPx": width_px,
        "heightPx": height_px,
        "figsizeIn": figsize,
        "xLimits": x_limits,
        "yLimits": y_limits,
        "clipped": clipped,
        "fontFile": font,
        "options": extra,
    }


def render_tic(
    retention_time: np.ndarray,
    intensity: np.ndarray,
    *,
    path: str | Path,
    fmt: str,
    dpi: int,
    preset_name: str,
    style: dict[str, Any] | None,
    log_y: bool,
    grid: bool | None,
    title: str,
    x_label: str,
    y_label: str,
    marks: list[float] | None,
    config_dir: Path | None,
) -> dict[str, Any]:
    """画一条 TIC（或 EIC）；数组按原样画，不做平滑、不做基线。"""

    preset = resolve_preset(preset_name)
    cleaned = validate_style(style)
    _require_points(retention_time, intensity, " TIC ")

    if log_y and np.any(intensity <= 0):
        raise MsError(
            "PLOT_LOG_REQUIRES_POSITIVE",
            "logY=true 要求所有强度都大于 0，但这条曲线里有 0 或负值点。"
            "对数轴会把它们丢掉，而丢掉的那些点不会出现在图上——"
            "请改用线性轴（logY=false），或先确认这些 0 是真的没有响应。",
        )

    matplotlib, plt = _mpl(config_dir)
    rc = _rc_params(preset, cleaned, grid)
    with matplotlib.rc_context(rc=rc):
        fig, ax = plt.subplots(figsize=_figsize(preset, cleaned, "tic"))
        colour = cleaned.get("colorPrimary", "tab:blue")
        ax.plot(
            retention_time,
            intensity,
            lw=cleaned.get("lineWidth", preset["lineWidth"]),
            color=colour,
        )
        if log_y:
            ax.set_yscale("log")
        else:
            # 强度轴的 0 就是底：默认 5% 边距会把下限推成负数，而"负的计数"没有意义。
            ax.set_ylim(bottom=0)

        apex = int(np.argmax(intensity))
        ax.plot(
            [float(retention_time[apex])],
            [float(intensity[apex])],
            "o",
            ms=4,
            color=colour,
        )

        ax.set_xlabel(x_label)
        ax.set_ylabel(y_label)
        if title:
            # wrap：长标题在窄图（publication 3.5 in）上会被裁掉，
            # 折行总比看不见强；默认标题已由 service 截短，这是给显式长标题兜底。
            ax.set_title(title, wrap=True)
        ax.margins(x=0.02)

        for mark in marks or []:
            if float(retention_time.min()) <= mark <= float(retention_time.max()):
                ax.axvline(mark, ls="--", lw=0.8, color="0.55")
                # 标签放**底部**：顶部通常正好是峰，标注会压在峰值和 apex 点上。
                ax.annotate(
                    f"{mark:g} min",
                    xy=(mark, 0.0),
                    xycoords=("data", "axes fraction"),
                    xytext=(2, 3),
                    textcoords="offset points",
                    fontsize=max(4.0, rc["font.size"] - 1),
                    color="0.35",
                    rotation=90,
                    va="bottom",
                )

        facts = _finish(
            fig,
            ax,
            plt,
            Path(path),
            dpi,
            _resolved_font(matplotlib),
            retention_time,
            intensity,
            cleaned,
            {"logY": log_y, "marks": [float(mark) for mark in marks or []]},
        )

    facts.update(
        {
            "preset": preset_name,
            "dpi": dpi,
            "format": fmt,
            "kind": "tic",
            "appliedStyle": cleaned,
            "backend": {"matplotlib": matplotlib.__version__, "numpy": np.__version__},
        }
    )
    return facts


def render_spectrum(
    mz: np.ndarray,
    intensity: np.ndarray,
    *,
    path: str | Path,
    fmt: str,
    dpi: int,
    preset_name: str,
    style: dict[str, Any] | None,
    grid: bool | None,
    normalize: bool,
    title: str,
    x_label: str,
    y_label: str,
    label_peaks: list[float] | None,
    config_dir: Path | None,
) -> dict[str, Any]:
    """画一张质谱图（竖线）。``normalize=true`` 时 y 轴是"相对基峰 %"。"""

    preset = resolve_preset(preset_name)
    cleaned = validate_style(style)
    _require_points(mz, intensity, "质谱图")

    matplotlib, plt = _mpl(config_dir)
    rc = _rc_params(preset, cleaned, grid)
    with matplotlib.rc_context(rc=rc):
        fig, ax = plt.subplots(figsize=_figsize(preset, cleaned, "spectrum"))
        colour = cleaned.get("colorPrimary", "tab:blue")
        ax.vlines(
            mz,
            0,
            intensity,
            lw=cleaned.get("stemWidth", preset["stemWidth"]),
            color=colour,
        )

        base = float(np.max(intensity))
        # 要标峰时多留一点顶部空间：竖排的 m/z 标签会往上长。
        ax.set_ylim(0, base * (1.25 if label_peaks else 1.12))

        for target in label_peaks or []:
            nearest = int(np.argmin(np.abs(mz - target)))
            ax.annotate(
                f"{float(mz[nearest]):.4f}",
                xy=(float(mz[nearest]), float(intensity[nearest])),
                xytext=(3, 2),
                textcoords="offset points",
                fontsize=max(4.0, rc["font.size"] - 1),
                rotation=90,
                va="bottom",
            )

        ax.set_xlabel(x_label)
        ax.set_ylabel(y_label)
        if title:
            # wrap：长标题在窄图（publication 3.5 in）上会被裁掉，
            # 折行总比看不见强；默认标题已由 service 截短，这是给显式长标题兜底。
            ax.set_title(title, wrap=True)
        ax.margins(x=0.01)

        facts = _finish(
            fig,
            ax,
            plt,
            Path(path),
            dpi,
            _resolved_font(matplotlib),
            mz,
            intensity,
            cleaned,
            {"normalize": normalize, "labelPeaks": [float(v) for v in label_peaks or []]},
        )

    facts.update(
        {
            "preset": preset_name,
            "dpi": dpi,
            "format": fmt,
            "kind": "spectrum",
            "appliedStyle": cleaned,
            "backend": {"matplotlib": matplotlib.__version__, "numpy": np.__version__},
        }
    )
    return facts
