"""把厂商原始数据转换成 mzML，并校验转换是否完整。

当前支持两类输入：**安捷伦 ``.d`` 目录**与 **Thermo ``.raw`` 文件**。
输入类型由 :mod:`ms_reader.formats` 按内容识别，不靠扩展名。

这个模块只做四件事，但每件都做了防护：

1. **定位 msconvert**：PATH → 环境变量 ``MSCONVERT_PATH`` → 常见安装目录。
2. **构造过滤器**：过滤器的取值先按白名单校验。实测踩过的坑是
   ``threshold absolute 500`` 会报 ``unknown ThresholdFilter orientation``，
   然后 **以退出码 0 静默不产出任何文件**——所以取值要挡在前面，
   运行后还要再确认文件真的存在。
3. **写临时名、校验通过之后才原子改名到最终名**：最终名**要么不存在、要么是一份校验通过的
   完整 mzML**。失败出口（超时、起不来、静默不产出、截断）都不会在最终名上留下半截文件——
   半截文件一旦占住最终名，此后每一次转换都会因为"目标路径上有一份认不出归属的 mzML"而
   改道到带哈希的名字，残留物还会一直留在产物目录里。转换期间用 ``<name>.partial.mzML``。
4. **校验结果**：用**厂商侧**的谱图数核对 mzML 的谱图数，不一致就明确报错，
   而不是让下游拿到一个被截断的文件。安捷伦读 ``MSTS.xml``；
   其他厂商用 ``msaccess spectrum_table``（见 :mod:`ms_reader.msaccess`）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Callable

from .d_metadata import read_d_metadata
from .errors import MsError
from .formats import (
    SourceFormat,
    detect_source_format,
    is_mzml_input,
    unsupported_message,
)
from .msaccess import read_spectrum_table
from .mzml_reader import chromatogram_count_from_bytes
from .paths import ensure_dir, path_digest, resolve_output_dir, safe_name
from .proteowizard import DEFAULT_TIMEOUT_S, find_msconvert
from .pymzml_support import close_reader, open_reader

# msconvert 过滤器的合法取值：越界的取值会导致静默失败，所以先校验。
#
# 本机 msconvert 的帮助明确写 PickerType 只能是 "cwt" 或 "vendor"；
# "true" 是 msconvert 的布尔式写法，同样接受——新调用请写 "vendor" 或 "cwt"。
_PEAK_PICKING_CHOICES = ("vendor", "cwt", "true", "none")
_THRESHOLD_MODES = ("absolute", "relative")
_THRESHOLD_ORIENTATIONS = ("most-intense", "least-intense")

# msconvert 的 int_set 写法（--help 原文：'[a,b]' 与 'a[-][b]' 等价）：
# 允许数字、逗号、连字符、方括号与空白；其余一律拒掉——取值越界同样会
# 让 msconvert 以退出码 0 静默不产出文件。
_INT_SET_ALLOWED = re.compile(r"^[0-9,\-\s\[\]]+$")


def _validated_int_set(value: str, name: str) -> str:
    """校验并规范化一个 int_set 取值。

    :param value: 调用方给的表达式。
    :param name: 参数名，用于报错。
    :returns: 去掉首尾空白的表达式。
    :raises MsError: 空、含非法字符，或根本解析不出级数。
    """

    cleaned = value.strip()
    if not cleaned:
        raise MsError("BAD_FILTER", f"{name} 不能是空字符串；不想筛级数就不要传它。")
    if not _INT_SET_ALLOWED.match(cleaned) or not any(ch.isdigit() for ch in cleaned):
        raise MsError(
            "BAD_FILTER",
            f"{name} 只能是 msconvert 的 int_set 写法（如 '2'、'1,2'、'2-'、'[1,3]'），"
            f"收到 {value!r}。",
        )
    if _int_set_matcher(cleaned) is None:
        raise MsError(
            "BAD_FILTER",
            f"{name} 的 int_set 写法无法解析：{value!r}。支持 '2'、'1,2'、'2-'、'[1,3]'。",
        )
    return cleaned


def _int_set_matcher(expression: str) -> Callable[[int], bool] | None:
    """把 int_set 写法编译成「某个级数是否属于该集合」的判定。

    覆盖 msconvert 帮助里列出的形式：``a``、``a-``（a 及以上）、``a-b``，
    多项用逗号或空白分隔、整体可带方括号。解析不了就返回 None——调用方据此
    退化为"无法核对"，而不是猜一个集合出来。

    :param expression: int_set 表达式。
    :returns: 判定函数，或 None。
    """

    text = expression.strip().strip("[]").replace(",", " ")
    tests: list[Callable[[int], bool]] = []
    for token in text.split():
        if token.endswith("-") and token[:-1].isdigit():
            low = int(token[:-1])
            tests.append(lambda value, low=low: value >= low)
        elif "-" in token:
            low_text, _, high_text = token.partition("-")
            if not (low_text.isdigit() and high_text.isdigit()):
                return None
            low, high = int(low_text), int(high_text)
            tests.append(lambda value, low=low, high=high: low <= value <= high)
        elif token.isdigit():
            exact = int(token)
            tests.append(lambda value, exact=exact: value == exact)
        elif token:
            return None
    if not tests:
        return None
    return lambda value: any(test(value) for test in tests)


def _expected_for_levels(by_ms_level: object, expression: str) -> int | None:
    """从**逐级**基准里取出请求级数的谱数小计；无法判定时返回 None。

    厂商侧逐级基准目前只有 Thermo 的 ``msaccess spectrum_table`` 提供
    （安捷伦的 ``MSTS.xml`` 只报总数，``byMsLevel`` 为 None）。

    **一级都没匹配上时返回 0，而不是 None**：基准给了、只是里面没有你请求的级数，
    这是"知道结果会是 0"，不是"不知道"。实测本机一份 Thermo ``.raw`` 的基准是
    ``{'1': 42}``（全是 MS1），此时传 ``keepMsLevels=2`` 的产物必然是**空 mzML**
    ——那必须报出来，而不是含糊成"无法核对"。None 只留给"压根没有可用基准"。

    :param by_ms_level: ``{级数: 谱数}``，可能为 None 或空。
    :param expression: 请求保留的级数（int_set）。
    :returns: 小计（可能是 0），或 None（没有逐级基准 / 解析不了 / 键不是整数）。
    """

    if not isinstance(by_ms_level, dict) or not by_ms_level:
        return None
    matcher = _int_set_matcher(expression)
    if matcher is None:
        return None
    total = 0
    for key, count in by_ms_level.items():
        try:
            level = int(str(key))
        except (TypeError, ValueError):
            return None
        if matcher(level):
            total += int(count)
    return total


# find_msconvert 现在住在 ms_reader.proteowizard（msaccess 也要用它，
# 放在那边可以避免两个模块互相 import）。这里继续导出这个名字，
# 让既有调用方与 __init__ 不必改动。
__all__ = ["DEFAULT_TIMEOUT_S", "find_msconvert"]


def build_filter_args(
    peak_picking: str = "vendor",
    threshold_mode: str | None = None,
    threshold_value: float | None = None,
    threshold_orientation: str = "most-intense",
    ms_level: str | None = None,
    keep_ms_levels: str | None = None,
) -> list[str]:
    """构造 ``--filter`` 参数列表。

    :param peak_picking: ``vendor`` 用厂商 DLL 的质心化（须置于过滤器链首位），
        ``cwt`` 用 ProteoWizard 自己的小波算法（不依赖厂商 DLL）。
        本机帮助写明 PickerType 只能是这两个；``true`` 是布尔式同义写法，同样接受。
        ``none`` 表示**不质心化**：整条 ``peakPicking`` 过滤器都不加，
        msconvert 原样写出 profile 点（它**不会**把这个值传给 msconvert）。
    :param threshold_mode: ``absolute``/``relative``；None 表示不做阈值过滤。
    :param threshold_value: 阈值大小，必须与 mode 同时给出。
    :param threshold_orientation: ``most-intense`` 或 ``least-intense``。
    :param ms_level: **峰检测**应用的 ms level 表达式（msconvert 的 int_set）。
        ``None`` 表示调用方没给，按 ``1-``（所有水平，ProteoWizard 自己给这类参数的默认写法）
        处理；``2`` 只对 MS2 做峰检测，``2-`` 对 MS2 及以上做。
        **它不筛选写出的谱**：未被覆盖的级数会以**未质心化（profile）**的形式
        留在 mzML 里——实测 56 张谱一张不少、``expectedScans == actualScans``，
        而 MS1 的逐谱峰数从数百涨到 22 万级、体积 0.67 MB → 23.57 MB。
        要真正丢掉某些级数，用 ``keep_ms_levels``。
        **``peak_picking="none"`` 时给出它会直接报错**：那时它没有任何作用。
    :param keep_ms_levels: 只**保留**这些级数的谱（msconvert 的**谱表过滤器**
        ``msLevel <set>``，与上面 peakPicking 的 ``msLevel=`` 是两个不同的东西）；
        None 表示全部保留。它会让谱数真的变少，因此调用方的完整性校验必须
        按级数比对或降级为警告（见 :func:`_verify_against_source`）。
    :returns: 交替出现的 ``--filter`` 与过滤器字符串。
    :raises MsError: 任一取值不在白名单内，int_set 写法无法解析，
        或 ``peak_picking="none"`` 与显式 ``ms_level`` 同时给出。

    **已知坑（两条，都是实测的）：**

    1. ``vendor`` 必须居于过滤器链**首位**。msconvert 帮助原文：vendor 质心化
       ``IT MUST BE THE FIRST FILTER IN ANY LIST OF FILTERS``。本函数按构造方式
       保证这一点（``peakPicking`` 永远是第一个 ``append``），**顺序是有意的**：
       以后要加过滤器，放在它之后。顺序被破坏时 msconvert **不会让转换失败**——
       它只打印一条 warning、照常写出文件，而产物会退化成 profile 数据
       （实测每谱点数 298 → 37 644、文件 0.25 → 5.08 MiB）。那条 warning 现在由
       :func:`_msconvert_warnings` 回传给调用方，不要把它当成"可以忽略的提示"。
    2. ``scanTime`` 的时间范围单位是**秒**，与插件内部一律使用的**分钟**不同
       （帮助原文 ``<scan_time_range> is a time range, specified in seconds``；
       示例 ``scanTime [60,119.99]`` 才是第二分钟）。**本插件当前不产出该过滤器**，
       所以这里没有可校验的输入；将来若要加，必须显式换算并校验，不要照抄
       ``retentionTimeMin`` 的分钟。
    """

    if peak_picking not in _PEAK_PICKING_CHOICES:
        raise MsError(
            "BAD_FILTER",
            f"peakPicking 只能是 {_PEAK_PICKING_CHOICES} 之一，收到 {peak_picking!r}。",
        )
    if threshold_mode is None and threshold_value is not None:
        raise MsError("BAD_FILTER", "给出了 threshold_value 但没有 threshold_mode。")
    if threshold_mode is not None and threshold_value is None:
        raise MsError("BAD_FILTER", "给出了 threshold_mode 但没有 threshold_value。")
    if threshold_mode is not None and threshold_mode not in _THRESHOLD_MODES:
        raise MsError(
            "BAD_FILTER",
            f"threshold_mode 只能是 {_THRESHOLD_MODES} 之一，收到 {threshold_mode!r}。",
        )
    if threshold_orientation not in _THRESHOLD_ORIENTATIONS:
        raise MsError(
            "BAD_FILTER",
            "threshold_orientation 只能是 "
            f"{_THRESHOLD_ORIENTATIONS} 之一，收到 {threshold_orientation!r}；"
            "缺了这一项 msconvert 会以退出码 0 静默不产出文件。",
        )
    keep_levels = None
    if keep_ms_levels is not None:
        keep_levels = _validated_int_set(keep_ms_levels, "keepMsLevels")

    if peak_picking == "none":
        # 不加 peakPicking 过滤器：msconvert 原样写出 profile 点。
        # msLevel 只决定"哪些级数被质心化"，此时它没有任何作用；一个被接受却毫无作用的
        # 参数正是本仓库不接受的那类"暗中生效"，所以显式给出就拒绝，而不是悄悄忽略。
        if ms_level is not None:
            raise MsError(
                "BAD_FILTER",
                "msLevel 只决定哪些级数被质心化（是 peakPicking 过滤器的 msLevel= 取值），"
                "而 peakPicking=none 时整条 peakPicking 过滤器都不加，它不会有任何作用。"
                "要么去掉 msLevel，要么把 peakPicking 设回 vendor / cwt。",
            )
        filters: list[str] = []
    else:
        filters = [f"peakPicking {peak_picking} msLevel={ms_level or '1-'}"]
    if keep_levels is not None:
        # 谱表过滤器：**真的丢掉**其它级数的谱。位置有两条约束：
        # ① 必须在 peakPicking 之后——msconvert 帮助写明 vendor 质心化
        #    "IT MUST BE THE FIRST FILTER IN ANY LIST OF FILTERS";
        # ② 尽量靠前——先丢掉不要的谱，后面的 threshold / zeroSamples
        #    就不必在它们身上白做工。
        filters.append(f"msLevel {keep_levels}")
    if threshold_mode is not None:
        filters.append(
            f"threshold {threshold_mode} {threshold_value:g} {threshold_orientation}"
        )
    filters.append("zeroSamples removeExtra")

    args: list[str] = []
    for item in filters:
        args.extend(["--filter", item])
    return args


# --filter 与它后面的取值是分开的两个列表项，讲人话时要把 --filter 本身滤掉。
_FILTER_FLAG = "--filter"


def _conversion_options(
    filter_args: list[str], conversion_flags: list[str]
) -> dict[str, list[str]]:
    """一次转换的选项，与 sidecar 里记录的两个字段同构，因此可以直接比较。"""

    return {"filters": list(filter_args), "conversionFlags": list(conversion_flags)}


def _describe_conversion(options: dict[str, list[str]]) -> str:
    """把转换选项讲成人话，用在"缓存与本次请求不一致"的警告里。"""

    filters = [item for item in options["filters"] if item != _FILTER_FLAG]
    flags = list(options["conversionFlags"])
    text = "、".join(filters) if filters else "无过滤器"
    return f"{text}；开关={'、'.join(flags) if flags else '无'}"


def plain_mzml_path(source: str | Path, output_dir: str | Path | None = None) -> Path:
    """改道**之前**的候选路径：``<上一级目录名>_<文件名>.mzML``。"""

    source_path = Path(source)
    directory = resolve_output_dir(output_dir)
    base = f"{safe_name(source_path.parent.name)}_{safe_name(source_path.stem)}"
    return directory / f"{base}.mzML"


#: msconvert 转换期间用的名字后缀，**放在 ``.mzML`` 之前**：仍然以 ``.mzML`` 结尾，
#: 按内容的格式识别与 msconvert 的输出名约定都不受影响。
PARTIAL_SUFFIX = ".partial"


def partial_mzml_path(output_path: str | Path) -> Path:
    """转换期间的临时名字：``<name>.partial.mzML``。

    msconvert 只写这个名字；**全部校验通过之后**才由 :func:`_publish` 原子改名到最终名。
    这样最终名要么不存在、要么是一份**校验通过**的完整文件——转换失败**不会**在最终名上
    留下半截 mzML，而半截文件一旦占了最终名，此后每一次转换都会因为"目标路径上有一份
    认不出归属的 mzML"而改道到带哈希的名字，残留物也一直留在产物目录里。
    """

    path = Path(output_path)
    suffix = "".join(path.suffixes) or path.suffix
    stem = path.name[: -len(suffix)] if suffix else path.name
    return path.with_name(f"{stem}{PARTIAL_SUFFIX}{suffix}")


def _publish(partial: Path, output_path: Path) -> None:
    """把校验通过的临时文件原子改名到最终名。

    ``os.replace`` 在**同一卷**上是原子的，而两者同目录，所以最终名不会出现"写了一半"
    的中间状态。被硬杀时最多留下一个 ``.partial.mzML``，而缓存判定读的是最终名，
    因此它永远不会被当成缓存。
    """

    os.replace(partial, output_path)


def _discard_partial(partial: Path) -> None:
    """失败出口尽力清掉临时文件。

    删不掉不是错误：**最终名从头到尾没有被创建过**，所以留下的 ``.partial.mzML``
    不会被复用、也不会占住最终名；下一次转换会直接覆盖它。
    """

    try:
        partial.unlink()
    except OSError:
        pass


def mzml_output_path(source: str | Path, output_dir: str | Path | None = None) -> Path:
    """推导 mzML 输出路径。

    命名沿用「上一级目录名_文件名.mzML」。**只有当同名的 mzML 已经存在、
    而它没有可用的来源 sidecar（或 sidecar 记录的是另一个源数据）时**，
    才追加路径哈希——那才是确凿的撞名。

    sidecar 是"这份 mzML 属于谁"的凭据，不只是缓存优化：没有它就无从确认
    目标路径上那个文件是不是本样品的产物。所以这种情况改道到带哈希的路径，
    **既不把它当作本次的缓存、也不覆盖它**（实测：两个同名父目录下的同名 `.d`
    会落到同一个 mzML 路径，而同一采集方法的两次运行谱数相同，靠谱数区分不了）。

    改道这件事由 :func:`convert_to_mzml` 写进 ``warnings``，不静默发生。
    """

    source_path = Path(source)
    candidate = plain_mzml_path(source_path, output_dir)

    sidecar = _sidecar_path(candidate)
    owned = sidecar.is_file() and _sidecar_matches(sidecar, source_path)
    if candidate.exists() and not owned:
        # 与派生 CSV 目录共用同一套"路径摘要"命名法（paths.path_digest）。
        digest = path_digest(source_path.resolve())
        candidate = candidate.parent / f"{candidate.stem}_{digest}.mzML"
    return candidate


def _sidecar_path(mzml_path: Path) -> Path:
    """mzML 旁边记录来源信息的 sidecar 文件路径。"""

    return mzml_path.with_suffix(mzml_path.suffix + ".source.json")


def _source_fingerprint(source: Path) -> dict[str, object]:
    """源数据的指纹：修改时间 + 体积 + 官方扫描数。"""

    stat = source.stat()
    fingerprint: dict[str, object] = {
        "path": str(source.resolve()),
        "mtime": stat.st_mtime,
        "isDir": source.is_dir(),
    }
    if source.is_dir():
        fingerprint["sizeMb"] = round(
            sum(
                item.stat().st_size
                for item in source.rglob("*")
                if item.is_file()
            )
            / (1024 * 1024),
            2,
        )
    else:
        fingerprint["sizeMb"] = round(stat.st_size / (1024 * 1024), 2)
    return fingerprint


def _sidecar_matches(sidecar: Path, source: Path) -> bool:
    """sidecar 是否描述的就是这个源数据。"""

    if not sidecar.is_file():
        return False
    try:
        recorded = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    recorded_source = recorded.get("source", {})
    return recorded_source.get("path") == str(Path(source).resolve())


def _sidecar_is_fresh(sidecar: Path, source: Path) -> bool:
    """sidecar 是否既属于该源数据、又记录着当前的源修改时间。"""

    if not _sidecar_matches(sidecar, source):
        return False
    try:
        recorded = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return recorded.get("source", {}).get("mtime") == source.stat().st_mtime


def convert_to_mzml(
    source: str | Path,
    output_dir: str | Path | None = None,
    *,
    peak_picking: str = "vendor",
    threshold_mode: str | None = None,
    threshold_value: float | None = None,
    threshold_orientation: str = "most-intense",
    ms_level: str | None = None,
    keep_ms_levels: str | None = None,
    sim_as_spectra: bool = False,
    srm_as_spectra: bool = False,
    msconvert_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    overwrite: bool = False,
) -> dict[str, object]:
    """把厂商原始数据转换成 mzML，并校验结果。

    :param source: 安捷伦 ``.d`` 目录或 Thermo ``.raw`` 文件。
    :param output_dir: 输出目录（本插件的产物根）；None 表示 ``<cwd>/output/dsh-ms``。
    :param peak_picking: ``vendor``（厂商 DLL 质心化）、``cwt``（ProteoWizard 小波算法），
        或 ``none``（不质心化，保留 profile 原始点）。
    :param threshold_mode: ``absolute``/``relative``，可选。
    :param threshold_value: 阈值，需与 mode 同时给出。
    :param threshold_orientation: 阈值方向，默认 ``most-intense``。
    :param ms_level: **峰检测**应用的 ms level 表达式，None 表示按 ``1-``（所有水平）。
        它不筛选写出的谱：未覆盖的级数会以未质心化（profile）的形式留下，
        详见 :func:`build_filter_args`。``peak_picking="none"`` 时给出它会报错。
    :param keep_ms_levels: 只保留这些级数的谱（谱表过滤器）。它**会让谱数真的变少**，
        所以完整性校验改为：有逐级基准时按级数比对，没有时降级为一条写明原因的警告。
    :param sim_as_spectra: 把 SIM（选择离子监测）写成谱图而不是色谱。
        Thermo 的 SIM 数据默认只以色谱存在，不开这个开关就**没有这些谱**。
    :param srm_as_spectra: 同上，针对 SRM/PRM。
    :param msconvert_path: 显式指定 msconvert。
    :param timeout_s: 子进程超时（秒）。
    :param overwrite: 为 True 时忽略已存在的 mzML，重新转换。
    :returns: 含输出路径、耗时、校验结论的字典。
    :raises MsError: 输入不合法或不受支持、找不到 msconvert、转换失败、结果不完整。
    """

    source_path = Path(source).expanduser()
    if not source_path.exists():
        raise MsError("PATH_NOT_FOUND", f"找不到输入路径：{source_path}")

    source_format = detect_source_format(source_path)
    if not source_format.convertible:
        raise MsError("UNSUPPORTED_INPUT", unsupported_message(source_path, source_format))

    executable = find_msconvert(msconvert_path)
    output_path = mzml_output_path(source_path, output_dir)

    # 改道不是静默行为：目标路径上若已有一个"认不出归属"的 mzML，说清楚
    # 本次为什么换了个名字写（原文件既没被复用、也没被覆盖）。
    diverted_note: str | None = None
    plain_candidate = plain_mzml_path(source_path, output_dir)
    if output_path != plain_candidate:
        diverted_note = (
            f"目标路径上已存在 {plain_candidate.name}，但它没有可用的来源 sidecar"
            "（缺失、损坏，或记录的是别的源数据）：本次转换改道到带哈希的路径，"
            "既不把它当作缓存、也不覆盖它"
        )

    # 本次请求的转换选项必须在复用判定**之前**算出来：缓存的 mzML 是**某一次**
    # 转换的产物，只有选项一致时它才是本次请求的答案。顺带一个收益：过滤器取值
    # 非法时现在会当场报错，而不是被"缓存命中"掩盖过去。
    filter_args = build_filter_args(
        peak_picking=peak_picking,
        threshold_mode=threshold_mode,
        threshold_value=threshold_value,
        threshold_orientation=threshold_orientation,
        ms_level=ms_level,
        keep_ms_levels=keep_ms_levels,
    )

    # 这两个是 msconvert 的**顶层开关**而不是 --filter 项：
    # Thermo 的 SIM/SRM 数据默认只写成色谱，不开就真的没有谱。
    conversion_flags: list[str] = []
    if sim_as_spectra:
        conversion_flags.append("--simAsSpectra")
    if srm_as_spectra:
        conversion_flags.append("--srmAsSpectra")

    requested_options = _conversion_options(filter_args, conversion_flags)
    # "本次请求要了谱吗"要在两个出口都用：新转换在完整性校验后判，复用命中时当场判。
    requested_spectra, requested_by = _requested_spectra(
        srm_as_spectra=srm_as_spectra,
        sim_as_spectra=sim_as_spectra,
        keep_ms_levels=keep_ms_levels,
    )

    reuse_blocker: str | None = None
    if output_path.exists() and not overwrite:
        sidecar = _sidecar_path(output_path)
        if _sidecar_matches(sidecar, source_path):
            if not _sidecar_is_fresh(sidecar, source_path):
                reuse_blocker = "源数据在该 mzML 生成之后被修改过"
            else:
                # sidecar 新鲜：直接采信它记录的校验结论。这样一次缓存命中
                # 不必再去跑厂商侧基准（Thermo 上 spectrum_table 要数秒）。
                recorded = _read_sidecar(sidecar)
                cached_options = _conversion_options(
                    recorded.get("filters") or [],
                    recorded.get("conversionFlags") or [],
                )
                if cached_options != requested_options:
                    # 缓存是**另一次**转换的产物，不能当作本次请求的答案。
                    # 缺这两个字段的老 sidecar 也会落到这里——不确定就重转。
                    reuse_blocker = (
                        "已有 mzML 的转换选项与本次请求不一致"
                        f"（缓存：{_describe_conversion(cached_options)}；"
                        f"本次：{_describe_conversion(requested_options)}）"
                    )
                else:
                    # 复用**不重跑完整性校验**（厂商侧基准要数秒），但"这份产物到底有什么"
                    # 必须当场判一次：否则改前留下的 0 谱 / 0 色谱图产物会被安静复用，
                    # 而它正是 R2 要堵的那一类"成功地产出空文件"。
                    product = _product_counts(output_path)
                    product_warnings = _check_product(
                        product,
                        requested_spectra=requested_spectra,
                        requested_by=requested_by,
                    )
                    verification = dict(
                        recorded.get("verification")
                        or {"checked": False, "reason": "sidecar 里没有校验结论。"}
                    )
                    # 老 sidecar 没有这个键：用现场数出来的补上，别把"没记"当成"没有"。
                    verification.setdefault("product", product)
                    # 现场数出来的谱数要覆盖 sidecar 里的旧值：否则同一个对象里会出现
                    # `actualScans: 0` 与 `product.spectra: 2` 两个互相矛盾的计数。
                    verification["actualScans"] = product["spectra"]
                    return {
                        "status": "reused",
                        "mzmlPath": str(output_path),
                        "sizeMb": round(output_path.stat().st_size / (1024 * 1024), 2),
                        "elapsedS": 0.0,
                        "msconvertPath": str(executable),
                        # 回传**记录的真实选项**而不是空列表：复用结果要能自证
                        # 它是怎么转出来的。
                        "filters": cached_options["filters"],
                        "conversionFlags": cached_options["conversionFlags"],
                        "message": "已存在同名 mzML，且转换选项一致，直接复用；需要重转请传 overwrite=true。",
                        "verification": verification,
                        # msconvert 的警告随产物一起回放：同一次转换的产物，第二次
                        # 读它时不该"警告凭空消失"，否则「重跑是否同结论」不成立。
                        # 改前写下的 sidecar 没有这个键，按空表读。
                        "warnings": [*_sidecar_warnings(recorded), *product_warnings],
                    }
        else:
            # 走到这里说明目标路径上的 mzML **没有可用的来源 sidecar**（缺失、损坏，
            # 或记录的是别的源数据）。sidecar 是"这份 mzML 属于谁"的凭据，
            # 没有它就无从确认那个文件是本次请求的产物——**不再按谱图数复用**。
            #
            # 实测（本地验证记录）：同一采集方法的两次运行谱数天然相同
            # （本机 56 == 56），靠"谱数相等"判定会把另一个样品的数据当成本样品的
            # 缓存交出去；缓存文件坏到读不出谱数时（matches=None）同样会被交出去。
            # 所以这里只记录原因，让流程落到重新转换。
            #
            # 这里刻意**不再调用** _verify_against_source：既然结论是不复用，
            # 那次比对既改变不了结果，又要为 Thermo 白跑一次 msaccess。
            # 重新转换后会用新产物做一次真正的核对。
            reuse_blocker = (
                "目标路径上的 mzML 没有可用的来源 sidecar，无法确认它属于本次的源数据"
            )

    ensure_dir(output_path.parent)

    # 转换期间写临时名，全部校验通过后再原子改名到最终名。这样"最终名存在"就等价于
    # "这份文件是校验通过的一次转换的产物"：失败出口不会在最终名上留下半截 mzML。
    partial_path = partial_mzml_path(output_path)

    command = [
        str(executable),
        str(source_path),
        "-o",
        str(output_path.parent),
        "--outfile",
        partial_path.name,
        "--mzML",
        *conversion_flags,
        *filter_args,
        "--64",
        "-z",
    ]

    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        _discard_partial(partial_path)
        raise MsError(
            "CONVERT_TIMEOUT",
            f"msconvert 超过 {timeout_s:g} 秒仍未结束，已放弃等待。"
            "可加大 timeout_s，或先用阈值过滤缩小数据量。",
        ) from error
    except OSError as error:
        _discard_partial(partial_path)
        raise MsError("CONVERT_FAILED", f"无法启动 msconvert：{error}") from error
    elapsed = time.perf_counter() - started

    log_tail = _log_tail(completed.stdout, completed.stderr)
    # 退出码与文件存在性都发现不了警告（msconvert 的警告不改退出码），所以单独收一份。
    msconvert_warnings = _msconvert_warnings(completed.stdout, completed.stderr)

    # 实测的静默失败模式：退出码 0 但根本没写文件。所以先看文件在不在。
    if not partial_path.exists():
        raise MsError(
            "CONVERT_NO_OUTPUT",
            "msconvert 结束但没有生成 mzML 文件"
            f"（退出码 {completed.returncode}）。日志尾部：{log_tail}",
        )
    if completed.returncode != 0:
        _discard_partial(partial_path)
        raise MsError(
            "CONVERT_FAILED",
            f"msconvert 以退出码 {completed.returncode} 失败。日志尾部：{log_tail}",
        )

    result: dict[str, object] = {
        "status": "converted",
        "mzmlPath": str(output_path),
        "sizeMb": round(partial_path.stat().st_size / (1024 * 1024), 2),
        "elapsedS": round(elapsed, 2),
        "msconvertPath": str(executable),
        "sourceFormat": {
            "vendor": source_format.vendor,
            "label": source_format.label,
            "layout": source_format.layout,
        },
        "filters": filter_args,
        "conversionFlags": conversion_flags,
        "command": command,
        "logTail": log_tail,
    }

    # 这一个 try 就是"校验"那一关：截断（INCOMPLETE_CONVERSION）从这里抛出，此时半截
    # 文件还在临时名上，清掉它。**最终名从头到尾没有被创建过**，所以无论这条路怎么失败，
    # 缓存判定都不会看到一份半截的 mzML。
    try:
        result.update(
            _verify_against_source(
                source_path,
                partial_path,
                source_format,
                msconvert_path=msconvert_path,
                timeout_s=timeout_s,
                narrowed_levels=keep_ms_levels,
                requested_spectra=requested_spectra,
                requested_by=requested_by,
            )
        )
    except MsError:
        _discard_partial(partial_path)
        raise

    # msconvert 自己说的警告排在校验结论前面：它是**这次执行**的直接证词，
    # 而下面那些是插件对产物的推断。只在成功路径上放——失败时 warning 已经
    # 跟着 logTail 进了 MsError 的消息，没有第二个读者。
    if msconvert_warnings:
        existing = result.get("warnings")
        result["warnings"] = (
            [*msconvert_warnings, *existing]
            if isinstance(existing, list)
            else list(msconvert_warnings)
        )

    # 校验全部通过：现在才让最终名出现。改名在前、写 sidecar 在后——sidecar 是"最终名上
    # 那份文件属于谁 + 它的校验结论"，它不能描述一份还没就位的文件。
    _publish(partial_path, output_path)
    if diverted_note is not None:
        existing = result.get("warnings")
        result["warnings"] = (
            [diverted_note, *existing] if isinstance(existing, list) else [diverted_note]
        )

    if reuse_blocker is not None:
        existing = result.get("warnings")
        note = f"未复用已有 mzML，已重新转换：{reuse_blocker}。"
        result["warnings"] = (
            [note, *existing] if isinstance(existing, list) else [note]
        )

    if peak_picking == "none":
        # 这条路是**有代价**的，代价必须跟着结果一起回去，而不是只写在 README 里：
        # 不质心化意味着每个峰都是 profile 采样点，逐谱峰数上升数量级。
        existing = result.get("warnings")
        note = (
            "本次没有做质心化（peakPicking=none），mzML 里保留的是 profile 原始点："
            "逐谱峰数会上升数量级、文件与其派生 CSV 都会大很多，"
            "而下游的库检索与候选判定期望质心峰。要细读请先用 m/z 窗口或强度阈值收窄，"
            "或用 peakPicking=vendor/cwt 重新转换。"
        )
        result["warnings"] = [note, *existing] if isinstance(existing, list) else [note]

    sidecar_error = _write_sidecar(
        output_path, source_path, result, msconvert_warnings
    )
    if sidecar_error is not None:
        warning = (
            "sidecar 写入失败，下一次调用无法确认这份 mzML 的归属、会重新转换："
            f"{sidecar_error}"
        )
        existing = result.get("warnings")
        result["warnings"] = (
            [*existing, warning] if isinstance(existing, list) else [warning]
        )
    return result


def _log_tail(stdout: str | None, stderr: str | None, lines: int = 15) -> str:
    """取日志尾部若干行，用于把 msconvert 的真实报错带回给调用方。"""

    merged = "\n".join(part for part in (stdout, stderr) if part)
    stripped = [line for line in merged.splitlines() if line.strip()]
    return "\n".join(stripped[-lines:])


#: msconvert 自己打印的警告。实测（过滤器顺序被破坏时）形如
#: ``[SpectrumList_PeakPicker] Warning: vendor peakPicking requested, but peakPicking is
#: not the first filter. ...``——它**不改退出码、照常写出文件**，所以"退出码 0 + 文件存在"
#: 这两条判据都发现不了它，而 ``log_tail`` 只保留最后 15 行、也不落盘。
_WARNING_LINE = re.compile(r"\bWarning\b", re.IGNORECASE)

#: ``warnings`` 里最多逐条列出几条 msconvert 警告（见 :func:`_msconvert_warnings`）。
_MAX_CONVERTER_WARNINGS = 10


def _msconvert_warnings(
    stdout: str | None, stderr: str | None, limit: int = _MAX_CONVERTER_WARNINGS
) -> list[str]:
    """取出 msconvert 打印的警告行（按出现顺序去重）。

    两条流都要扫：实测那条 PeakPicker 警告走 stderr，但 msconvert 的日志并不保证
    只从一条流出来——按流挑着读，迟早会漏掉一条真正重要的。

    :param limit: 最多逐条回报几条；超出的只报条数。一份刷屏的日志不该把
        ``warnings`` 撑大，而调用方真正要的是"有没有警告、是哪一条"。
    :returns: 警告行原文（可能为空）。
    """

    merged = "\n".join(part for part in (stdout, stderr) if part)
    found: list[str] = []
    for line in merged.splitlines():
        text = line.strip()
        if text and _WARNING_LINE.search(text) and text not in found:
            found.append(text)
    if len(found) > limit:
        extra = len(found) - limit
        return [*found[:limit], f"另有 {extra} 条 msconvert 警告未逐条列出。"]
    return found


def _product_counts(mzml_path: Path) -> dict[str, object]:
    """数出这份产物**到底有什么**：谱与色谱图各多少，以及"数没数出来"。

    两个计数都要，因为"0 张谱"有两种截然不同的含义：这份数据本来就用色谱表示（MRM/SRM、
    SIM 的合法产物），或者这次转换什么都没产出。只看谱数分不开它们。

    ``None`` 表示**读不出来**，与 0 是两件事——判定时必须分开（见 :func:`_check_product`）。

    代价：谱数走 mzML 索引（转换产物总带索引，O(1)）；色谱图数走一次字节扫
    （实测 34 MB 约 0.03 s、100 MB 约 0.18 s，pymzML 在有谱时给不出这个数）。
    """

    spectra = count_spectra(mzml_path)
    chromatograms = chromatogram_count_from_bytes(mzml_path)
    return {
        "spectra": spectra,
        "chromatograms": chromatograms,
        "spectraCounted": spectra is not None,
        "chromatogramsCounted": chromatograms is not None,
    }


def _check_product(
    product: dict[str, object],
    *,
    requested_spectra: bool = False,
    requested_by: str | None = None,
    empty_product: str | None = None,
    strict: bool = True,
) -> list[str]:
    """按"产出了什么 + 本次要什么"判决，返回要追加的 warning（或抛错）。

    判定表（``strict`` 时违反即抛 ``MsError``，否则只告警）：

    ==========  ==============  ================  ==============================
    谱数        色谱图数        本次请求要谱吗     结果
    ==========  ==============  ================  ==============================
    0           0               任意              ``NO_DATA_PRODUCED``
    0           >0              是                ``SPECTRA_REQUESTED_BUT_NONE``
    0           >0              否                成功，但把"0 谱 / N 色谱图"说出来
    0           读不出来        是                ``SPECTRA_REQUESTED_BUT_NONE``
    0           读不出来        否                成功 + 一条"判断不了"的 warning
    >0 / 读不出  任意            任意              不判（交给完整性校验）
    ==========  ==============  ================  ==============================

    ``empty_product`` 是 ``keepMsLevels`` 那条更精确的诊断（它同时给出厂商基准与请求的
    级数）。它在**两条**路径上都要优先：``0/0``（``NO_DATA_PRODUCED``）与"要了谱却 0 谱"
    （``SPECTRA_REQUESTED_BUT_NONE``）——真实 Thermo 转换总会带一条 TIC 色谱图，所以后者
    才是 ``keepMsLevels`` 在真数据上的常见落点。
    """

    spectra = product.get("spectra")
    chromatograms = product.get("chromatograms")

    if spectra != 0:
        # 有谱、或者谱数读不出来：这一层不判，交给上面的完整性校验。
        return []

    if chromatograms == 0:
        message = empty_product or (
            "这次转换没有产出任何谱或色谱图：spectrumList 与 chromatogramList 都是空的。"
            "请检查转换参数（例如 keepMsLevels 是否排除了全部级数），"
            "或确认这份数据本身有没有采集到东西。"
        )
        if strict:
            raise MsError("NO_DATA_PRODUCED", message)
        return [message]

    if requested_spectra:
        detail = (
            f"（产物里有 {chromatograms} 条色谱图，没有谱）"
            if isinstance(chromatograms, int)
            else "（色谱图数读不出来）"
        )
        # `empty_product` 是 keepMsLevels 那条**更精确**的诊断：它说的是"厂商侧的逐级基准里
        # 根本没有你请求的级数"，比"这个开关可能与采集类型不符"这种泛泛的猜测有用得多。
        # 实测（一份只有 MS1 的 Thermo raw，keepMsLevels=2）：产物是 0 谱 + 1 条 TIC 色谱图，
        # 于是**不**进 0/0 那一支；改前精确文案算出来了却被下面的通用文案盖掉。
        if empty_product is not None:
            counted = (
                f"{spectra} 谱 / {chromatograms} 色谱图"
                if isinstance(chromatograms, int)
                else f"{spectra} 谱 / 色谱图数读不出来"
            )
            message = f"{empty_product}（{requested_by or '本次请求'}：{counted}）"
        else:
            message = (
                f"本次请求要求把数据写成谱（{requested_by or '本次请求'}），但产物里 0 张谱{detail}。"
                "请检查这个开关是否与这份数据的采集类型相符——"
                "本来只有色谱的数据（MRM/SRM、SIM）不要开它。"
            )
        if strict:
            raise MsError("SPECTRA_REQUESTED_BUT_NONE", message)
        return [message]

    if chromatograms is None:
        return [
            "这次转换没有产出任何谱；色谱图数也读不出来，无法进一步判断这份产物是不是空的。"
        ]
    return [
        f"这次转换没有产出任何谱，但产出了 {chromatograms} 条色谱图："
        "MRM/SRM 与 SIM 的每条 transition 存在 chromatogramList 里，不在谱图上——"
        "用 ms_chromatogram 列出或取曲线，TIC 用 ms_tic。"
    ]


def _requested_spectra(
    *,
    srm_as_spectra: bool,
    sim_as_spectra: bool,
    keep_ms_levels: str | None,
) -> tuple[bool, str | None]:
    """本次请求是不是"明确要了谱"，以及是哪个参数要的。

    ``keepMsLevels`` 也算：把级数过滤到一张不剩，多半是参数写错了。三个都开时按
    srm > sim > keep 的顺序点名——只报第一个就够，避免一条消息里堆三个参数。
    """

    if srm_as_spectra:
        return True, "srmAsSpectra"
    if sim_as_spectra:
        return True, "simAsSpectra"
    if keep_ms_levels is not None:
        return True, "keepMsLevels"
    return False, None


def _verify_against_source(
    source: Path,
    output_path: Path,
    source_format: SourceFormat,
    *,
    strict: bool = True,
    msconvert_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    narrowed_levels: str | None = None,
    requested_spectra: bool = False,
    requested_by: str | None = None,
) -> dict[str, object]:
    """用厂商侧的谱图数核对转换结果，并判定"这份产物到底算不算产出"。

    :param source_format: 已识别的输入格式，决定去哪个厂商侧取基准。
    :param strict: True 时，谱图数**少于**厂商侧基准按「转换被截断」直接报错；
        多于基准只告警（不同工具对扫描与谱图的计数口径可能不同）。
        False 时一律只告警，用于判断缓存是否还能用。
    :param narrowed_levels: 本次请求用谱表过滤器只保留了这些级数（int_set）。
        它会让谱数**有意**变少，所以比对口径要跟着变：有逐级基准时按请求的
        级数比对；没有逐级基准时**降级为一条写明原因的警告**——既不误报成
        "转换被截断"，也不把"没核对"说成"通过"。
    :param requested_spectra: 本次请求是否**明确要了谱**（``srmAsSpectra`` /
        ``simAsSpectra`` / ``keepMsLevels``）。0 张谱时它决定"合法空产"还是"请求落空"。
    :param requested_by: 是哪个参数要的（用于点名）。
    :returns: 含 ``verification``（内含 ``product``）与 ``warnings`` 的字段。
    :raises MsError: ``INCOMPLETE_CONVERSION`` / ``NO_DATA_PRODUCED`` /
        ``SPECTRA_REQUESTED_BUT_NONE``。
    """

    baseline = expected_spectra(
        source, source_format, msconvert_path=msconvert_path, timeout_s=timeout_s
    )
    warnings = [str(item) for item in baseline.get("warnings") or []]
    expected_scans = baseline.get("expectedScans")
    # 一次数两类条目：过去只数谱，于是"0 张谱"这个**已知事实**只有在厂商侧给了基准时
    # 才会被看到；MRM 下厂商侧给不出基准，它就被整条丢掉了（见 §R2）。
    product = _product_counts(output_path)
    actual_scans: int | None = product["spectra"]  # type: ignore[assignment]

    verification: dict[str, object] = {
        "checked": expected_scans is not None,
        "expectedScans": expected_scans,
        "actualScans": actual_scans,
        "matches": None,
        "baselineSource": baseline.get("source"),
        "byMsLevel": baseline.get("byMsLevel"),
        # "到底产出了什么"无条件记下来：不只在出错时可见。
        "product": product,
    }

    empty_product: str | None = None

    if expected_scans is None:
        warnings.append("厂商侧没有提供可用的谱图数，无法核对转换是否完整。")
    elif actual_scans is None:
        warnings.append("无法读取 mzML 的谱图数，未做完整性校验。")
    else:
        comparison = expected_scans
        unverifiable: str | None = None

        if narrowed_levels is not None:
            subset = _expected_for_levels(baseline.get("byMsLevel"), narrowed_levels)
            if subset is None:
                unverifiable = (
                    f"已按 msLevel={narrowed_levels} 只保留部分级数"
                    f"（厂商侧总谱数 {expected_scans}，mzML 里 {actual_scans} 张），"
                    "厂商侧没有逐级基准，未做完整性核对。"
                )
            else:
                comparison = subset
                verification["expectedScans"] = subset
                verification["expectedScansAllLevels"] = expected_scans
                verification["narrowedLevels"] = narrowed_levels
                if subset == 0:
                    # 基准里有这份数据、但里面**没有**你请求的级数：产物必然是空 mzML。
                    # 实测本机一份 Thermo .raw 的基准是 {'1': 42}（全是 MS1），
                    # 此时传 keepMsLevels=2 会得到一个没有任何谱的文件。
                    # 0 == 0 在数字上"对得上"，所以必须单独说出来。
                    empty_product = (
                        f"厂商侧的逐级基准里没有你请求保留的级数"
                        f"（msLevel={narrowed_levels}，基准：{baseline.get('byMsLevel')}）："
                        "这次转换的产物里没有任何谱。请检查 keepMsLevels 是否写错，"
                        "或这份数据本来就没有该级数。"
                    )

        if unverifiable is not None:
            # 无法验证 ≠ 通过：既不报 ok，也不报截断。
            verification["checked"] = False
            verification["matches"] = None
            warnings.append(unverifiable)
        else:
            verification["matches"] = comparison == actual_scans
            if actual_scans < comparison:
                message = (
                    f"谱图数不一致：厂商侧为 {comparison}，"
                    f"mzML 里只有 {actual_scans} 张谱图，转换被截断了。"
                )
                if strict:
                    raise MsError("INCOMPLETE_CONVERSION", message)
                warnings.append(message)
            elif actual_scans > comparison:
                warnings.append(
                    f"mzML 的谱图数（{actual_scans}）多于厂商侧的 {comparison}；"
                    "通常是计数口径不同，请留意。"
            )

    if empty_product is not None:
        warnings.append(empty_product)

    # 最后判"产出了什么"。它必须排在完整性校验之后：`empty_product` 那条诊断比通用文案
    # 精确，`_check_product` 会把它的原文用于报错。
    warnings.extend(
        _check_product(
            product,
            requested_spectra=requested_spectra,
            requested_by=requested_by,
            empty_product=empty_product,
            strict=strict,
        )
    )

    rt_start = baseline.get("rtStartMin")
    rt_end = baseline.get("rtEndMin")
    if rt_start is not None and rt_end is not None:
        verification["sourceRtRangeMin"] = [rt_start, rt_end]

    return {"verification": verification, "warnings": warnings}


def expected_spectra(
    source: str | Path,
    source_format: SourceFormat | None = None,
    *,
    msconvert_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, object]:
    """取**厂商侧**的谱图数基准，供 :func:`_verify_against_source` 与 probe 使用。

    基线的来源必须是厂商自己，而不是我们转出来的 mzML：

    * 安捷伦：``AcqData/MSTS.xml`` 的 ``NumOfScans``——瞬时、不起子进程。
    * 其他厂商：``msaccess -x spectrum_table`` 的逐谱清单——厂商无关，
      而且逐谱带 ``msLevel``，对含 MS2 的 DDA 数据也是**总**谱数
      （``run_summary`` 只报 MS1 数，会低估）。

    :returns: ``{expectedScans, source, rtStartMin, rtEndMin, byMsLevel, warnings}``；
        取不到基准时 ``expectedScans`` 为 None——**不猜数**。
    """

    path = Path(source).expanduser()
    if source_format is None:
        source_format = detect_source_format(path)

    if source_format.vendor == "agilent":
        try:
            metadata = read_d_metadata(path)
        except MsError as error:
            return {
                "expectedScans": None,
                "source": "MSTS.xml",
                "warnings": [f"无法读取 .d 元数据：{error.message}"],
            }
        return {
            "expectedScans": metadata.get("scans"),
            "source": "MSTS.xml (NumOfScans)",
            "rtStartMin": metadata.get("rtStartMin"),
            "rtEndMin": metadata.get("rtEndMin"),
            "byMsLevel": None,
            "warnings": [str(item) for item in metadata.get("warnings") or []],
        }

    try:
        table = read_spectrum_table(
            path, msaccess_path=msconvert_path, timeout_s=timeout_s
        )
    except MsError as error:
        return {
            "expectedScans": None,
            "source": "msaccess spectrum_table",
            "warnings": [f"无法取得厂商侧谱图基准：{error.message}"],
        }

    return {
        "expectedScans": table.get("spectrumCount"),
        "source": "msaccess spectrum_table",
        "rtStartMin": table.get("rtStartMin"),
        "rtEndMin": table.get("rtEndMin"),
        "byMsLevel": table.get("byMsLevel"),
        "warnings": [],
    }


def _read_sidecar(sidecar: Path) -> dict[str, object]:
    """读 sidecar；坏了就当作空。"""

    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _sidecar_warnings(recorded: dict[str, object]) -> list[str]:
    """从 sidecar 里取回 msconvert 的警告；没有这个键（改前写的）就是空表。"""

    stored = recorded.get("msconvertWarnings")
    return [str(item) for item in stored] if isinstance(stored, list) else []


def count_spectra(mzml_path: str | Path) -> int | None:
    """快速统计 mzML 的谱图数。

    优先用 mzML 自带索引里的计数（无需遍历）；拿不到就退化为遍历一次。
    这里刻意走 :func:`open_reader` 而不是自己构造 Reader——那层有「不像 mzML
    就直接拒绝」的守卫，否则解析失败会漏掉文件句柄并锁住文件。
    """

    reader = None
    try:
        reader = open_reader(mzml_path)
        counted = reader.get_spectrum_count()
        if isinstance(counted, int) and counted > 0:
            return counted
        return sum(1 for _ in reader)
    except Exception:  # noqa: BLE001 - 统计失败不该掩盖转换本身的结果
        return None
    finally:
        close_reader(reader)


def _write_sidecar(
    output_path: Path,
    source_path: Path,
    result: dict[str, object],
    msconvert_warnings: list[str] | None = None,
) -> str | None:
    """记录来源指纹，供下次判断能否复用。

    :param msconvert_warnings: 本次转换 msconvert 打印的警告行，写进 sidecar 供
        复用路径原样回放（否则第二次调用会"警告凭空消失"）。
    :returns: 失败原因；``None`` 表示写成功。写失败不再是"无所谓"：sidecar 是
        复用判定的**身份凭据**，没有它下一次调用会判"无法确认归属"而重新转换。
    """

    payload = {
        "source": _source_fingerprint(source_path),
        "generatedAt": datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"
        ),
        "sourceFormat": result.get("sourceFormat"),
        "msconvertPath": result.get("msconvertPath"),
        "filters": result.get("filters"),
        "conversionFlags": result.get("conversionFlags"),
        "msconvertWarnings": list(msconvert_warnings or []),
        "verification": result.get("verification"),
        "mzml": {
            "path": str(output_path),
            "sizeMb": result.get("sizeMb"),
        },
    }
    try:
        _sidecar_path(output_path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as error:
        return str(error)
    return None


def ensure_mzml(
    source: str | Path,
    output_dir: str | Path | None = None,
    **convert_options: object,
) -> dict[str, object]:
    """统一入口：厂商原始数据就转换，mzML 就直接用。

    :param source: 安捷伦 ``.d`` 目录、Thermo ``.raw`` 文件，或 mzML 文件。
    :param output_dir: 转换输出目录。
    :param convert_options: 透传给 :func:`convert_to_mzml`。
    :returns: 与 :func:`convert_to_mzml` 同构的结果字典；
        输入本来就是 mzML 时 ``status`` 为 ``"input-is-mzml"``。
    :raises MsError: 路径不存在，或格式可识别但当前不支持转换。
    """

    source_path = Path(source).expanduser()

    # mzML 的判定走 formats.is_mzml_input：**扩展名或内容**任一成立。
    # 名字是 mzML 时不在这一步验内容——那一步留给读取层的 open_reader，
    # 它的 NOT_MZML 会带上文件头片段，诊断比这里准。
    if is_mzml_input(source_path):
        return _mzml_passthrough(source_path)

    if not source_path.exists():
        raise MsError("PATH_NOT_FOUND", f"找不到输入路径：{source_path}")

    source_format = detect_source_format(source_path)
    if source_format.vendor == "mzml":
        # 兜底：万一上面的内容判定与这里漂移，也按 mzML 走。
        # 绝不产出"被识别为 mzML，当前不支持转换"这种自相矛盾的话。
        return _mzml_passthrough(source_path)
    if not source_format.convertible:
        raise MsError("UNSUPPORTED_INPUT", unsupported_message(source_path, source_format))

    return convert_to_mzml(source_path, output_dir, **convert_options)  # type: ignore[arg-type]


def _mzml_passthrough(source_path: Path) -> dict[str, object]:
    """输入本身就是 mzML：不转换，直接回报。"""

    if not source_path.is_file():
        raise MsError("PATH_NOT_FOUND", f"找不到 mzML 文件：{source_path}")
    return {
        "status": "input-is-mzml",
        "mzmlPath": str(source_path.resolve()),
        "sizeMb": round(source_path.stat().st_size / (1024 * 1024), 2),
        "elapsedS": 0.0,
        "verification": {"checked": False, "reason": "输入本身就是 mzML。"},
        "warnings": [],
    }


# 别名，不推荐新调用：名字来自它只处理 .d 的年代，而它现在支持的不止 .d。
convert_d_to_mzml = convert_to_mzml
