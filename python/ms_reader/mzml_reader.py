"""读取 mzML：TIC 曲线，以及任意保留时间对应的质谱图。

设计要点（都来自对真实数据的实测）：

* **索引只建一次**：遍历一遍文件记录 (保留时间, 谱图 ID, ms level)。
  实测 1191 张谱只需 0.28 s，之后按 ID 直读一张约 1 ms。
* **大数组不回传**：数千个峰全量写成 JSON 可达数十 KB，而只回传前 20 个峰不到 400 B。
  所以本模块只负责算，落盘交给 :mod:`ms_reader.export`。
* **TIC 有两条来源**：mzML 自带的 TIC 色谱，和把每张谱的强度求和。
  实测两者数值可差数个数量级（vendor 的 TIC 与导出的峰表不同源），
  因此必须由调用方显式选择，并把差异如实报出来。
* **空谱是真实存在的**：实测 87 张谱里有 1 张 0 个峰。
  所以遇到空谱只记录并告警，不当作错误。
* **0 张谱不等于坏文件**：实测一份 MRM 产物的 306,585 B mzML 里没有 ``spectrumList``，
  只有 ``chromatogramList``（1 条 TIC + 46 条 SRM SIC）。所以"没有任何谱"只对**谱类**
  读取（扫谱、取谱、EIC）是拒答理由，对 `probe`/`tic`/`ms_chromatogram` 不是——
  那种文件照样能读，只是读的不是谱。判据见 :func:`no_spectra_message`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any, Sequence

import numpy as np

from .errors import MsError
from .pymzml_support import close_reader, open_reader

# 读谱模式。
SCAN_MODES = ("nearest", "apex", "window")
MERGE_METHODS = ("sum", "mean")


@dataclass
class MzmlHandle:
    """一个已建立索引、可随机访问的 mzML 文件。"""

    path: Path
    reader: Any
    retention_times: np.ndarray
    spectrum_ids: np.ndarray
    ms_levels: np.ndarray
    source_mtime: float
    source_size: int
    direct_access: bool = True
    warnings: list[str] = field(default_factory=list)
    #: 索引时"级数标注缺失或非法、被缺省记成 MS1"的谱数。
    #: 0 表示每一张谱的级数都是**读出来的**；非 0 表示"只有一种级数"可能是"我们没读到级数"。
    unreadable_level_scans: int = 0
    #: 文件里 ``chromatogramList`` 的条目数。``None`` 表示**没数**，不是 0——
    #: 有谱的文件上 pymzML 给不出这个数（它只在两者之一处停下），不去替它猜。
    chromatogram_count: int | None = None
    #: 索引时顺带记下的扫描窗口并集（m/z，``(low, high)``）。``None`` 表示文件里没有
    #: 可用的窗口（缺字段，或这一档写成 0–0）——**不是**"窗口是 0"。走的是建索引那一遍，
    #: 所以不额外读文件；也因为没有抽样，多时间段的数据不会被漏掉一段。
    scan_range_mz: tuple[float, float] | None = None
    _tic_chromatogram: tuple[np.ndarray, np.ndarray] | None = None
    _tic_from_spectra: tuple[np.ndarray, np.ndarray] | None = None
    #: 派生曲线的缓存（目前是 EIC）：同一份数据上反复问同一个问题时不必再遍历一遍全部谱。
    _derived_cache: dict[str, Any] = field(default_factory=dict)
    #: 色谱目录与曲线缓存（由 :mod:`ms_reader.chromatogram` 填充）——按文件懒加载：
    #: 建谱图索引时不碰它们，只有真的要色谱时才付一次流式遍历的代价。
    _chromatogram_catalog: Any = None
    _chromatogram_curves: dict[str, Any] = field(default_factory=dict)
    #: 曲线缓存是否因为总量超过上限而停止缓存（真时 ``chromatogram`` 会自己再读一遍）。
    _chromatogram_curves_capped: bool = False

    @property
    def scan_count(self) -> int:
        """谱图总数。"""

        return int(self.retention_times.size)

    def close(self) -> None:
        """关闭底层文件句柄。"""

        close_reader(self.reader)


class MzmlCache:
    """按需打开、按修改时间失效的 mzML 句柄缓存。

    常驻 worker 会反复访问同一个文件；缓存既避免重复建索引，
    也避免反复开关文件句柄。
    """

    def __init__(self, max_entries: int = 4) -> None:
        self._handles: dict[str, MzmlHandle] = {}
        self._max_entries = max(1, max_entries)

    def get(self, mzml_path: str | Path) -> MzmlHandle:
        """取（必要时先建）一个文件的句柄。"""

        path = Path(mzml_path).expanduser().resolve()
        if not path.is_file():
            raise MsError("PATH_NOT_FOUND", f"找不到 mzML 文件：{path}")

        stat = path.stat()
        cached = self._handles.get(str(path))
        if cached is not None:
            if (
                cached.source_mtime == stat.st_mtime
                and cached.source_size == stat.st_size
            ):
                return cached
            # 文件被重新生成过，旧的索引与句柄都作废。
            cached.close()
            del self._handles[str(path)]

        if len(self._handles) >= self._max_entries:
            oldest = next(iter(self._handles))
            self._handles.pop(oldest).close()

        handle = build_handle(path, stat.st_mtime, stat.st_size)
        self._handles[str(path)] = handle
        return handle

    def close_all(self) -> None:
        """关闭全部缓存句柄。"""

        for handle in self._handles.values():
            handle.close()
        self._handles.clear()


#: ``chromatogramList`` 的计数属性，以及"一个 chromatogram 开标签"。两者都可能带命名
#: 空间前缀，所以按**标签名**匹配而不是按完整标签；``<chromatogramList`` 不会被
#: ``_CHROM_OPEN`` 命中（``chromatogram`` 后面跟的是 ``List``，不是空白或 ``>``）。
_CHROM_LIST_COUNT = re.compile(rb'chromatogramList[^>]*\bcount="(\d+)"')
_CHROM_OPEN = re.compile(rb'<[A-Za-z0-9_.-]*:?chromatogram[\s>]')

#: 流式数标签时块与块之间保留的重叠字节数：一个标签可能正好被 1 MiB 的分块切断。
_SCAN_OVERLAP = 64


def chromatogram_count_from_bytes(path: str | Path) -> int | None:
    """从文件字节里数 ``chromatogramList`` 的条目数（流式，不建 XML 树）。

    只在 pymzML 报不出数时才用——它有谱的时候一律返回 ``None``：``_init_iter`` 停在
    ``spectrumList`` 上就不再往下看。而"到底有没有色谱图"恰恰是判断"0 张谱是坏文件
    还是纯色谱图文件"所需的唯一事实。

    :returns: 条目数；``None`` 表示文件读不出来（**不是** 0）。
    """

    declared: int | None = None
    opened = 0
    try:
        with Path(path).open("rb") as handle:
            tail = b""
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                data = tail + chunk
                if declared is None:
                    match = _CHROM_LIST_COUNT.search(data)
                    if match:
                        declared = int(match.group(1))
                opened += len(_CHROM_OPEN.findall(data))
                tail = data[-_SCAN_OVERLAP:]
    except OSError:
        return None
    # count 属性是作者自己声明的，优先采信；没有它才退回数开标签。
    return declared if declared is not None else opened


def no_spectra_message(
    path: str | Path, chromatogram_count: int | None = None
) -> str:
    """0 张谱时的统一说法：先说清"这里有什么"，再说"该用哪个工具"。

    措辞**必须**分两支：实测那份 MRM 产物是完整的（306,585 B、47 条色谱图），缺的不是
    数据而是本插件的读取能力，所以对它说"请重新转换"是错的方向；只有既没有谱也没有
    色谱图时才像截断或空文件。
    """

    if chromatogram_count:
        return (
            f"{path} 里没有谱（0 张谱 / {chromatogram_count} 条色谱图）。"
            "MRM/SRM、SIM 这类采集把每条 transition 写成了一条色谱，不在谱图里："
            "用 ms_chromatogram 列出或取曲线，用 ms_tic 取 TIC。"
            "谱类读取（ms_scans / ms_spectrum / ms_eic）在这份数据上没有可读的内容；"
            "如果这份数据本该有谱，那这次转换确实出了问题。"
        )
    if chromatogram_count == 0:
        return (
            f"{path} 里既没有谱也没有色谱图；"
            "如果这是空文件或被截断的转换结果，请重新转换。"
        )
    return (
        f"{path} 里没有读取到任何带保留时间的质谱数据；"
        "如果这是空文件或被截断的转换结果，请重新转换。"
    )


def require_spectra(handle: MzmlHandle) -> None:
    """谱类读取的前置条件：0 张谱就拒答，并把"该用什么"写进消息里。"""

    if handle.scan_count == 0:
        raise MsError(
            "NO_SPECTRA", no_spectra_message(handle.path, handle.chromatogram_count)
        )


def build_handle(path: Path, mtime: float, size: int) -> MzmlHandle:
    """遍历一次 mzML，建立 (RT, 谱图 ID, ms level) 索引。"""

    reader = open_reader(path)
    retention_times: list[float] = []
    spectrum_ids: list[Any] = []
    ms_levels: list[int] = []
    skipped = 0
    unreadable_level = 0
    range_low: float | None = None
    range_high: float | None = None

    for spectrum in reader:
        try:
            retention_time = float(spectrum.scan_time_in_minutes())
            spectrum_id = spectrum.ID
        except (AttributeError, TypeError, ValueError):
            skipped += 1
            continue
        if not np.isfinite(retention_time) or spectrum_id is None:
            skipped += 1
            continue
        retention_times.append(retention_time)
        spectrum_ids.append(spectrum_id)
        try:
            level = int(spectrum.ms_level)
        except (AttributeError, TypeError, ValueError):
            level = 1
            unreadable_level += 1
        if level < 1:
            level = 1
            unreadable_level += 1
        ms_levels.append(level)
        # 扫描窗口顺手在**这一遍**收齐：索引本来就要逐张过一遍谱，多读两个 cvParam
        # 不解码二进制。收在这里而不是抽样，是因为"这份数据扫到哪"一旦抽样就可能
        # 漏掉后半个时间段的窗口，而漏掉是看不出来的。
        window_range = _scan_window_range(spectrum)
        if window_range is not None:
            low, high = window_range
            range_low = low if range_low is None else min(range_low, low)
            range_high = high if range_high is None else max(range_high, high)

    if not retention_times:
        # 0 张谱**不一定是坏文件**：纯色谱图 mzML（MRM/SIM 的产物）本来就没有 spectrum。
        # 只有"既没有谱也没有色谱图"才是拒答的理由。判据用文件字节数出来，
        # 因为 pymzML 在有谱时不给色谱图数、在无谱时给——正好是这里需要的那个方向。
        chromatograms = chromatogram_count_from_bytes(path)
        if not chromatograms:
            close_reader(reader)
            raise MsError("NO_SPECTRA", no_spectra_message(path, chromatograms))
        # reader 留着：`ms_tic` 的色谱旁路（`reader["TIC"]`）走的是它，与遍历无关——
        # 实测遍历到 StopIteration 之后它已重开了文件句柄，仍可随机取。
        handle = MzmlHandle(
            path=path,
            reader=reader,
            retention_times=np.asarray([], dtype=float),
            spectrum_ids=np.asarray([], dtype=object),
            ms_levels=np.asarray([], dtype=int),
            source_mtime=mtime,
            source_size=size,
            chromatogram_count=chromatograms,
        )
        handle.warnings.append(
            f"这是一份纯色谱图 mzML：0 张谱、{chromatograms} 条色谱图。"
            "ms_scans / ms_spectrum / ms_eic 在这里没有可读的内容；"
            "用 ms_chromatogram 列出或取曲线，用 ms_tic 取 TIC。"
        )
        return handle

    handle = MzmlHandle(
        path=path,
        reader=reader,
        retention_times=np.asarray(retention_times, dtype=float),
        spectrum_ids=np.asarray(spectrum_ids, dtype=object),
        ms_levels=np.asarray(ms_levels, dtype=int),
        source_mtime=mtime,
        source_size=size,
        unreadable_level_scans=unreadable_level,
        scan_range_mz=(
            None
            if range_low is None or range_high is None
            else (range_low, range_high)
        ),
    )
    if skipped:
        handle.warnings.append(f"有 {skipped} 张谱图缺少可用的保留时间或 ID，已跳过。")
    if unreadable_level:
        # 这条不是洁癖：缺了它，"文件里只有一种级数"这句话就没法与"我们没读到级数"区分开。
        handle.warnings.append(
            f"有 {unreadable_level} 张谱图没有可用的 ms level 标注（缺失或非法值），"
            "已按 MS1 记入索引；按级数筛选的结果因此可能不准。"
        )
    return handle


def present_scan_levels(handle: MzmlHandle) -> list[int]:
    """索引里**实际出现过**的 ms level（升序）。"""

    return sorted({int(level) for level in handle.ms_levels.tolist()})


def describe_scan_levels(handle: MzmlHandle) -> str:
    """把每一级的谱数与 RT 范围写成一句人能读的话（用于拒答时的消息）。"""

    parts: list[str] = []
    for level in present_scan_levels(handle):
        mask = handle.ms_levels == level
        times = handle.retention_times[mask]
        parts.append(
            f"MS{level}: {int(np.count_nonzero(mask))} 张 "
            f"(RT {float(times.min()):.4f}–{float(times.max()):.4f} min)"
        )
    # 空表不能返回 ""：调用方会把它拼进"级数分布是：{}"，得到一句读不通的话。
    return "；".join(parts) if parts else "（没有谱）"


def select_scan_level(handle: MzmlHandle, requested: int | None) -> tuple[int, str]:
    """决定这条曲线用哪个 ms level，并说明是显式给的还是自动选的。

    缺省（``requested is None``）时：文件只有一级就用它（``auto``）；多于一级就**拒答**
    （``MSLEVEL_AMBIGUOUS``）。把 MS1 与 MS2 的强度加进同一条曲线没有物理含义——MS1 里的
    m/z 是母离子、MS2 里同一个 m/z 是碎片——却每一级都不报错，所以这里不猜。

    :returns: ``(level, source)``；``source`` 是 ``auto`` 或 ``explicit``。
    :raises MsError: ``NO_SPECTRA``（文件里一张谱都没有）、``BAD_MS_LEVEL``
        （< 1，含 0：本插件没有"全部级数"这一档）、``MS_LEVEL_NOT_PRESENT``、
        ``MSLEVEL_AMBIGUOUS``。
    """

    # 0 张谱时不能往下走：`levels` 会是空表，于是"没有级数"被说成"多个级数"（实测原样）。
    require_spectra(handle)
    levels = present_scan_levels(handle)
    if requested is not None:
        wanted = int(requested)
        if wanted < 1:
            raise MsError(
                "BAD_MS_LEVEL",
                f"readMsLevel 必须是 ≥ 1 的整数（1 = MS1，2 = MS2），收到 {wanted}。"
                "本插件没有『全部级数』这一档——需要每一级时请分别调用一次。",
            )
        if wanted not in levels:
            raise MsError(
                "MS_LEVEL_NOT_PRESENT",
                f"文件里没有 MS{wanted} 的谱。这个文件读到的级数分布是："
                f"{describe_scan_levels(handle)}。",
            )
        return wanted, "explicit"

    if len(levels) == 1:
        return levels[0], "auto"

    raise MsError(
        "MSLEVEL_AMBIGUOUS",
        f"文件里有多个 ms level（{describe_scan_levels(handle)}），必须用 readMsLevel 指定一级。"
        "把 MS1 与 MS2 的强度加进同一条曲线没有物理含义：MS1 里的 m/z 是母离子，"
        "MS2 里同一个 m/z 是碎片。",
    )


# --------------------------------------------------------------------------
# 逐谱元数据（母离子、电荷、碰撞能量、极性）
# --------------------------------------------------------------------------

#: 从 **precursor 元素内部**读的 CV accession。
#:
#: 检索范围必须限定在那个元素内，两个理由都是实测/源码读出来的：
#:
#: 1. 整谱检索会撞上 SRM/PRM 的 **product** isolation window —— 它用同一批 accession
#:    （``MS:1000827`` 等），结果会取到产物离子的窗口；
#: 2. pymzML 的 ``spectrum[...]`` 会把 ``value=""`` 变成 ``True``（`spec.py:672-673`），
#:    于是"没给值"会被读成"是"，而本模块宁可报"没有这个信息"。
_ISO_TARGET = "MS:1000827"          # isolation window target m/z
_ISO_LOWER = "MS:1000828"           # isolation window lower offset
_ISO_UPPER = "MS:1000829"           # isolation window upper offset
_SELECTED_MZ = "MS:1000744"         # selected ion m/z
_SELECTED_INTENSITY = "MS:1000042"  # selected ion intensity
_CHARGE = "MS:1000041"              # charge state
_COLLISION_ENERGY = "MS:1000045"    # collision energy
_POSITIVE_SCAN = "MS:1000130"
_NEGATIVE_SCAN = "MS:1000129"

#: 从 **scan 元素内部**读的 CV accession（实验条件，不是母离子）。
#:
#: 限定在 ``<scan>`` 内检索：这四个 accession 不会出现在 precursor 里，但把范围收窄
#: 能保证"读到的是这一张谱的扫描条件"，而不是某个嵌套元素碰巧同名的项。
_FILTER_STRING = "MS:1000512"       # filter string（Thermo 的 "FTMS + p ESI ..."）
_ION_INJECTION_TIME = "MS:1000927"  # ion injection time（毫秒）
_RESOLVING_POWER = "MS:1000800"     # mass resolving power
_SCAN_WINDOW_LOW = "MS:1000501"     # scan window lower limit
_SCAN_WINDOW_HIGH = "MS:1000500"    # scan window upper limit


def _cv_values(element: Any, accession: str) -> list[str]:
    """按 accession 取出某个元素**内部**的 cvParam 原始取值（可能为空）。"""

    values: list[str] = []
    iterator = getattr(element, "iter", None)
    if not callable(iterator):
        return values
    try:
        for node in iterator():
            if not str(getattr(node, "tag", "")).endswith("cvParam"):
                continue
            if node.get("accession") != accession:
                continue
            text = node.get("value")
            if text is not None:
                values.append(str(text))
    except Exception:  # noqa: BLE001 - 畸形 XML 不能中断整次读取
        return values
    return values


def _as_float(value: object) -> float | None:
    """把 CV 取值解析成浮点数；``""``、``None``、非数字都算"没有这个值"。"""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _as_int(value: object) -> int | None:
    number = _as_float(value)
    return None if number is None else int(number)


def _first_float(values: Sequence[str]) -> float | None:
    for item in values:
        number = _as_float(item)
        if number is not None:
            return number
    return None


def _polarity_of(spectrum_element: Any) -> str | None:
    """谱级极性：正离子 / 负离子。一次遍历同时看两个 accession。"""

    seen_positive = seen_negative = False
    iterator = getattr(spectrum_element, "iter", None)
    if not callable(iterator):
        return None
    try:
        for node in iterator():
            if not str(getattr(node, "tag", "")).endswith("cvParam"):
                continue
            accession = node.get("accession")
            if accession == _POSITIVE_SCAN:
                seen_positive = True
            elif accession == _NEGATIVE_SCAN:
                seen_negative = True
    except Exception:  # noqa: BLE001
        return None
    if seen_positive:
        return "positive"
    if seen_negative:
        return "negative"
    return None


def _precursor_of(spectrum: Any) -> dict[str, object] | None:
    """一张谱的母离子信息；没有（MS1 / EI）就是 ``None``。

    **只报文件里确实记了的字段，缺的键不出现**：空值与 0 是两件事，
    而"母离子 m/z = 0"会被下游当成一个测出来的数。EI 的单同位素峰无法从峰表识别，
    所以这里也不猜——MS1 没有 precursorList 就是 ``None``。

    ``selectedIonList`` 有多项时（DIA / MSX）取**第一项**并附 ``selectedIonCount``：
    不做平均，也不挑"最像的那个"。
    """

    try:
        selected = getattr(spectrum, "selected_precursors", None) or []
    except Exception:  # noqa: BLE001 - 畸形谱不能中断整次读取
        return None
    if not selected:
        return None

    entry = selected[0] if isinstance(selected[0], dict) else {}
    element = entry.get("element")
    if element is None:
        return None

    # pymzML 也从 selectedIon 里解析出 mz / i / charge，元素里读不到时用它兜底。
    mz = _first_float(_cv_values(element, _SELECTED_MZ))
    if mz is None:
        mz = _first_float(_cv_values(element, _ISO_TARGET))
    if mz is None:
        mz = _as_float(entry.get("mz"))

    intensity = _first_float(_cv_values(element, _SELECTED_INTENSITY))
    if intensity is None:
        intensity = _as_float(entry.get("i"))

    charge = _as_int(_first_float(_cv_values(element, _CHARGE)))
    if charge is None:
        charge = _as_int(entry.get("charge"))

    precursor: dict[str, object] = {}
    if mz is not None:
        precursor["mz"] = mz
    if intensity is not None:
        precursor["intensity"] = intensity
    if charge is not None:
        precursor["charge"] = charge
    energy = _first_float(_cv_values(element, _COLLISION_ENERGY))
    if energy is not None:
        precursor["collisionEnergy"] = energy

    window: dict[str, float] = {}
    target = _first_float(_cv_values(element, _ISO_TARGET))
    lower = _first_float(_cv_values(element, _ISO_LOWER))
    upper = _first_float(_cv_values(element, _ISO_UPPER))
    if target is not None:
        window["targetMz"] = target
    if lower is not None:
        window["lowerOffset"] = lower
    if upper is not None:
        window["upperOffset"] = upper
    if window:
        precursor["isolationWindow"] = window

    polarity = _polarity_of(getattr(spectrum, "element", None))
    if polarity is not None:
        precursor["polarity"] = polarity

    if len(selected) > 1:
        precursor["selectedIonCount"] = len(selected)
    return precursor or None


def _first_descendant(element: Any, local_name: str) -> Any | None:
    """取第一个本地名匹配的后代元素（用于从谱里定位 ``<scan>``）。"""

    iterator = getattr(element, "iter", None)
    if not callable(iterator):
        return None
    try:
        for node in iterator():
            tag = str(getattr(node, "tag", ""))
            if tag.rsplit("}", 1)[-1] == local_name:
                return node
    except Exception:  # noqa: BLE001 - 畸形 XML 不能中断整次读取
        return None
    return None


def _cv_text(element: Any, accession: str) -> str | None:
    """取某个 accession 的第一个非空**文本**取值。"""

    for value in _cv_values(element, accession):
        text = str(value).strip()
        if text:
            return text
    return None


def _scan_conditions_of(spectrum: Any) -> dict[str, object] | None:
    """一张谱的扫描条件：filter string、注入时间、分辨率、扫描窗口。

    只报文件里确实记了的字段（缺的键不出现）。这些量是**实验条件**，与母离子
    不是一回事：EI/MS1 谱没有母离子，但一样有扫描窗口与分辨率。
    """

    element = getattr(spectrum, "element", None)
    if element is None:
        return None
    scan = _first_descendant(element, "scan")
    if scan is None:
        return None

    conditions: dict[str, object] = {}
    filter_string = _cv_text(scan, _FILTER_STRING)
    if filter_string:
        conditions["filterString"] = filter_string
    injection = _first_float(_cv_values(scan, _ION_INJECTION_TIME))
    if injection is not None:
        conditions["ionInjectionTime"] = injection
    resolving = _first_float(_cv_values(scan, _RESOLVING_POWER))
    if resolving is not None:
        conditions["resolvingPower"] = resolving
    window: dict[str, float] = {}
    low = _first_float(_cv_values(scan, _SCAN_WINDOW_LOW))
    high = _first_float(_cv_values(scan, _SCAN_WINDOW_HIGH))
    if low is not None:
        window["lowerLimit"] = low
    if high is not None:
        window["upperLimit"] = high
    if window:
        conditions["scanWindow"] = window
    return conditions or None


def _scan_window_range(spectrum: Any) -> tuple[float, float] | None:
    """一张谱声明的扫描窗口（m/z 下界与上界）；没写、写不全或写成 0–0 时返回 ``None``。

    0–0 是"这里没有窗口"，不是"窗口是 0"：实测安捷伦的 mzML 里第一张谱与所有空谱
    都把上下界写成 0.0，照数值取 min 会把整份数据的范围一路压到 0，而那是个看起来很
    正常的数。倒置（high < low）同样不可用——它只能说明这一档读错了。
    """

    scan = _first_descendant(getattr(spectrum, "element", None), "scan")
    if scan is None:
        return None
    low = _first_float(_cv_values(scan, _SCAN_WINDOW_LOW))
    high = _first_float(_cv_values(scan, _SCAN_WINDOW_HIGH))
    if low is None or high is None:
        return None
    if high <= 0 or high <= low:
        return None
    return (low, high)


def _merge_precursors(
    precursors: Sequence[dict[str, object] | None], warnings: list[str]
) -> dict[str, object] | None:
    """多张谱合并成一张时，母离子信息怎么归属。

    单张谱直接用它的。``window`` 模式把窗口内每张谱合并起来，各谱的母离子未必相同；
    取值不一致时**不报**并留下警告——挑一个代表合并谱，会让读者以为那是测出来的那一个。
    """

    present = [item for item in precursors if item]
    if not present:
        return None
    first = present[0]
    if all(item == first for item in present):
        return first
    warnings.append(
        f"合并了 {len(precursors)} 张谱，它们的母离子信息不一致（{len(present)} 张有记录、"
        "取值不同），因此没有给出 precursor；要逐谱母离子请用 ms_scans，或逐张读。"
    )
    return None


def _extract(
    spectrum: Any,
) -> tuple[
    np.ndarray,
    np.ndarray,
    int,
    dict[str, object] | None,
    dict[str, object] | None,
]:
    """从 pymzML 谱对象里取出 m/z、强度、ms level、母离子信息与扫描条件。"""

    mz_values = np.asarray(spectrum.mz, dtype=float)
    intensity_values = np.asarray(spectrum.i, dtype=float)
    if mz_values.shape != intensity_values.shape:
        raise MsError(
            "MALFORMED_SPECTRUM",
            f"谱图 {getattr(spectrum, 'ID', '?')} 的 m/z 与强度数组长度不一致。",
        )
    try:
        level = int(spectrum.ms_level)
    except (AttributeError, TypeError, ValueError):
        level = 1
    return (
        mz_values,
        intensity_values,
        (level if level >= 1 else 1),
        _precursor_of(spectrum),
        _scan_conditions_of(spectrum),
    )


def read_spectrum_by_index(
    handle: MzmlHandle, index: int
) -> tuple[
    np.ndarray,
    np.ndarray,
    int,
    dict[str, object] | None,
    dict[str, object] | None,
]:
    """按索引读取一张质谱，连同它的母离子信息与扫描条件（没有就是 ``None``）。

    优先用 mzML 索引直接定位（实测约 1 ms）；文件没有索引时，
    退化为重新遍历一次文件，并在 handle 上留下告警。
    """

    if index < 0 or index >= handle.scan_count:
        raise MsError(
            "SCAN_INDEX_OUT_OF_RANGE",
            f"谱图索引 {index} 超出范围 0..{handle.scan_count - 1}。",
        )

    if handle.direct_access:
        try:
            return _extract(handle.reader[handle.spectrum_ids[index]])
        except MsError:
            raise
        except Exception as error:  # noqa: BLE001 - 索引缺失时 pymzML 报错类型不定
            handle.direct_access = False
            handle.warnings.append(
                "mzML 缺少可用索引，随机读取已退化为逐张遍历（会明显变慢）；"
                f"原始错误：{type(error).__name__}: {error}",
            )

    with open_reader(handle.path) as reader:
        try:
            for position, spectrum in enumerate(reader):
                if position == index:
                    return _extract(spectrum)
        finally:
            close_reader(reader)

    raise MsError(
        "SCAN_NOT_FOUND",
        f"遍历整个文件也没有找到第 {index} 张谱图，文件可能在读取期间被改动。",
    )


# --------------------------------------------------------------------------
# TIC
# --------------------------------------------------------------------------


def tic_from_chromatogram(handle: MzmlHandle) -> tuple[np.ndarray, np.ndarray]:
    """读取 mzML 里自带的 TIC 色谱。

    "自带 TIC"在本插件里指 **id 恰好是 ``TIC``** 的那条色谱（pymzML 的
    ``__getitem__`` 就是这么匹配的）。id 换了名字（``TIC 1``、``Total Ion Current``）
    就找不到——那时 ``ms_chromatogram`` 仍能列出它（它按 chromatogramList 走，不看 id）。
    """

    if handle._tic_chromatogram is not None:
        return handle._tic_chromatogram

    try:
        chromatogram = handle.reader["TIC"]
        peaks = np.asarray(chromatogram.peaks(), dtype=float).reshape(-1, 2)
    except Exception as error:  # noqa: BLE001 - 不同文件缺 TIC 的报错类型不一
        if handle.scan_count == 0:
            advice = (
                "这个文件里没有谱，所以也不能改用 source='spectra' 求和；"
                "请用 ms_chromatogram list 看它到底有哪些色谱图。"
            )
        else:
            advice = (
                "可以改用 source='spectra' 把每张谱的强度求和来得到 TIC；"
                "如果这份数据有别的色谱图（不是 id=TIC 的那种），用 ms_chromatogram 列出来。"
            )
        raise MsError(
            "NO_TIC",
            "这个 mzML 里没有 id 恰好是 'TIC' 的色谱。" + advice,
        ) from error

    if peaks.size == 0:
        raise MsError(
            "NO_TIC",
            "mzML 里的 TIC 色谱是空的。可以改用 source='spectra' 现场求和。",
        )

    valid = np.all(np.isfinite(peaks), axis=1)
    peaks = peaks[valid]
    if peaks.size == 0:
        raise MsError("NO_TIC", "mzML 的 TIC 色谱全是无效数值。")

    handle._tic_chromatogram = (peaks[:, 0], peaks[:, 1])
    return handle._tic_chromatogram


def tic_from_spectra(
    handle: MzmlHandle,
    mz_min: float | None = None,
    mz_max: float | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """把每张谱的强度求和当作 TIC。

    :raises MsError: ``NO_SPECTRA``——0 张谱时**不返回空曲线**。返回空曲线会让
        :func:`compare_tic_sources` 在 ``max()`` 上空数组抛 ``ValueError``（实测），
        而"没有谱"是能被说清的事，不该退化成内部错误。
    """

    require_spectra(handle)
    cacheable = mz_min is None and mz_max is None
    if cacheable and handle._tic_from_spectra is not None:
        return handle._tic_from_spectra

    sums = np.empty(handle.scan_count, dtype=float)
    empty_scans = 0
    for index in range(handle.scan_count):
        mz_values, intensity_values, _, _, _ = read_spectrum_by_index(handle, index)
        if mz_values.size == 0:
            empty_scans += 1
            sums[index] = 0.0
            continue
        if mz_min is None and mz_max is None:
            sums[index] = float(intensity_values.sum())
            continue
        mask = np.isfinite(mz_values)
        if mz_min is not None:
            mask &= mz_values >= mz_min
        if mz_max is not None:
            mask &= mz_values <= mz_max
        sums[index] = float(intensity_values[mask].sum())

    if empty_scans:
        message = f"有 {empty_scans} 张谱图没有数据点，其 TIC 记为 0。"
        if message not in handle.warnings:
            handle.warnings.append(message)

    curve = (handle.retention_times.copy(), sums)
    if cacheable:
        handle._tic_from_spectra = curve
    return curve


def tic_curve(
    handle: MzmlHandle,
    source: str = "chromatogram",
    mz_min: float | None = None,
    mz_max: float | None = None,
) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """按指定来源取 TIC 曲线。

    :param handle: 已建索引的文件句柄。
    :param source: ``chromatogram``（mzML 自带）或 ``spectra``（逐谱求和）。
    :param mz_min: 只求和该 m/z 以上的信号（仅 ``spectra`` 有意义）。
    :param mz_max: 只求和该 m/z 以下的信号（仅 ``spectra`` 有意义）。
    :returns: ``(retention_time, intensity, warnings)``。
    :raises MsError: source 取值非法。
    """

    if source == "chromatogram":
        retention_time, intensity = tic_from_chromatogram(handle)
        warnings: list[str] = []
    elif source == "spectra":
        retention_time, intensity = tic_from_spectra(handle, mz_min, mz_max)
        warnings = []
    else:
        raise MsError(
            "BAD_TIC_SOURCE",
            f"source 只能是 'chromatogram' 或 'spectra'，收到 {source!r}。",
        )

    if retention_time.size == 0:
        raise MsError(
            "NO_TIC",
            f"source={source!r} 拿到的 TIC 曲线是空的（0 个点）。"
            "如果是 0 张谱的文件，请改看色谱图（ms_chromatogram）。",
        )
    return retention_time, intensity, warnings


def compare_tic_sources(handle: MzmlHandle) -> dict[str, object]:
    """比较两种 TIC 来源，把差异如实报出来。

    实测两者可以相差很大（vendor TIC 与导出的峰表不同源，谁大谁小取决于数据），
    所以只要两条都能拿到就提示调用方，避免默默用了错的那条。
    """

    result: dict[str, object] = {}
    try:
        chrom_rt, chrom_i = tic_from_chromatogram(handle)
        result["chromatogram"] = {
            "points": int(chrom_rt.size),
            "maxIntensity": float(chrom_i.max()),
            "maxRetentionTimeMin": float(chrom_rt[int(np.argmax(chrom_i))]),
        }
    except MsError as error:
        result["chromatogram"] = {"error": error.message}
    try:
        spec_rt, spec_i = tic_from_spectra(handle)
        result["spectra"] = {
            "points": int(spec_rt.size),
            "maxIntensity": float(spec_i.max()),
            "maxRetentionTimeMin": float(spec_rt[int(np.argmax(spec_i))]),
        }
    except MsError as error:
        result["spectra"] = {"error": error.message}

    chrom = result.get("chromatogram")
    spec = result.get("spectra")
    if isinstance(chrom, dict) and isinstance(spec, dict):
        if "maxIntensity" in chrom and "maxIntensity" in spec:
            higher = max(float(chrom["maxIntensity"]), float(spec["maxIntensity"]))
            lower = min(float(chrom["maxIntensity"]), float(spec["maxIntensity"]))
            if lower > 0:
                result["ratio"] = round(higher / lower, 2)
            result["note"] = (
                "两种 TIC 来源不同源，数值可以相差很多，谁大谁小取决于数据本身，"
                "这里只回报两者的比值（ratio）。选择哪一条取决于用途："
                "与仪器界面比对用 chromatogram，与谱图峰表一致用 spectra。"
            )
    return result


# --------------------------------------------------------------------------
# 选点与读谱
# --------------------------------------------------------------------------


def nearest_index(retention_times: np.ndarray, target: float) -> int:
    """二分查找距离目标 RT 最近的扫描点；并列时取较早的一张。"""

    if retention_times.size == 0:
        raise MsError("NO_SPECTRA", "谱图索引为空。")
    insertion = int(np.searchsorted(retention_times, target))
    candidates: list[int] = []
    if insertion > 0:
        candidates.append(insertion - 1)
    if insertion < retention_times.size:
        candidates.append(insertion)
    return min(candidates, key=lambda i: abs(retention_times[i] - target))


def window_indices(
    retention_times: np.ndarray, target: float, window_min: float
) -> np.ndarray:
    """返回 ``[target-window, target+window]`` 内的扫描点索引。"""

    if window_min < 0:
        raise MsError("BAD_WINDOW", "window_min 不能为负数。")
    mask = np.abs(retention_times - target) <= window_min
    return np.flatnonzero(mask)


def merge_spectra(
    mz_blocks: list[np.ndarray],
    intensity_blocks: list[np.ndarray],
    tolerance: float,
    method: str = "sum",
) -> tuple[np.ndarray, np.ndarray]:
    """把多张谱按 m/z 聚类合并成一张。

    :param mz_blocks: 每张谱的 m/z 数组。
    :param intensity_blocks: 每张谱的强度数组。
    :param tolerance: 同一簇内允许的 m/z 跨度（Da）。
    :param method: ``sum`` 累加强度，``mean`` 取平均强度。
    :returns: 合并后的 ``(mz, intensity)``，按 m/z 升序。
    """

    if method not in MERGE_METHODS:
        raise MsError(
            "BAD_MERGE_METHOD",
            f"merge 只能是 {MERGE_METHODS} 之一，收到 {method!r}。",
        )
    if tolerance <= 0:
        raise MsError("BAD_TOLERANCE", "merge_tolerance 必须为正数。")

    usable_mz = [block for block in mz_blocks if block.size]
    if not usable_mz:
        return np.asarray([], dtype=float), np.asarray([], dtype=float)

    mz_all = np.concatenate(usable_mz)
    intensity_all = np.concatenate(
        [block for block in intensity_blocks if block.size]
    )
    order = np.argsort(mz_all, kind="stable")
    mz_all = mz_all[order]
    intensity_all = intensity_all[order]

    # 相邻峰距离超过容差就开新簇。
    breaks = np.flatnonzero(np.diff(mz_all) > tolerance) + 1
    starts = np.concatenate(([0], breaks))
    ends = np.concatenate((breaks, [mz_all.size]))

    merged_mz = np.empty(starts.size, dtype=float)
    merged_intensity = np.empty(starts.size, dtype=float)
    for position, (start, end) in enumerate(zip(starts, ends)):
        block_intensity = intensity_all[start:end]
        block_mz = mz_all[start:end]
        total = float(block_intensity.sum())
        if method == "sum":
            merged_intensity[position] = total
        else:
            merged_intensity[position] = total / max(1, block_intensity.size)
        # 用强度加权平均代表该簇的 m/z，强度全为 0 时退化为算术平均。
        merged_mz[position] = (
            float(np.average(block_mz, weights=block_intensity))
            if total > 0
            else float(block_mz.mean())
        )
    return merged_mz, merged_intensity


def prepare_spectrum(
    mz_values: np.ndarray,
    intensity_values: np.ndarray,
    *,
    mz_min: float | None = None,
    mz_max: float | None = None,
    min_intensity: float | None = None,
    normalize: bool = False,
) -> tuple[np.ndarray, np.ndarray, bool]:
    """按 m/z 范围、强度阈值过滤，并按需归一化到基峰为 100。

    :returns: ``(mz, intensity, normalized)``；范围内没有点时返回空数组
        而不是抛错——空谱是真实存在的，调用方需要能把「本来就没有」和
        「筛选条件太严」区分开。
    """

    if mz_min is not None and mz_max is not None and mz_min >= mz_max:
        raise MsError("BAD_MZ_RANGE", "mz_min 必须小于 mz_max。")

    mask = np.isfinite(mz_values) & np.isfinite(intensity_values)
    if mz_min is not None:
        mask &= mz_values >= mz_min
    if mz_max is not None:
        mask &= mz_values <= mz_max
    if min_intensity is not None:
        mask &= intensity_values >= min_intensity

    selected_mz = mz_values[mask].astype(float, copy=True)
    selected_intensity = intensity_values[mask].astype(float, copy=True)

    normalized = False
    if normalize and selected_intensity.size:
        maximum = float(selected_intensity.max())
        if maximum > 0:
            selected_intensity *= 100.0 / maximum
            normalized = True
    return selected_mz, selected_intensity, normalized


def _nearest_index_in(
    handle: MzmlHandle,
    target: float,
    allowed: np.ndarray | None,
) -> int:
    """在 ``allowed`` 掩码选中的扫描点里找离目标最近的一张。

    ``allowed is None`` 时退化为全文件最近；掩码由 :func:`select_scan_level` 校验过，
    因此这里不会出现"该级一张都没有"的情况。
    """

    if allowed is None:
        return nearest_index(handle.retention_times, target)
    subset = np.flatnonzero(allowed)
    if subset.size == 0:
        raise MsError("NO_SPECTRA", "选中的 ms level 在索引里没有扫描点。")
    picked = nearest_index(handle.retention_times[subset], target)
    return int(subset[picked])


def select_scan(
    handle: MzmlHandle,
    target_rt: float,
    *,
    mode: str = "nearest",
    window_min: float = 0.05,
    level: int | None = None,
) -> tuple[list[int], list[str]]:
    """按模式挑出要读取的扫描点索引。

    :param handle: 文件句柄。
    :param target_rt: 目标保留时间（分钟）。
    :param mode: ``nearest`` 最近一张；``apex`` 窗口内 TIC 最高的一张；
        ``window`` 窗口内全部。
    :param window_min: 搜索/合并半窗宽（分钟）。
    :param level: 只在指定的 ms level 里选；``None`` 表示不限级。
    :returns: ``(索引列表, 告警)``。
    :raises MsError: ``MSLEVEL_MIXED_WINDOW``——``window`` 模式下窗口内跨级且没有给
        ``level``。把 MS1 与 MS2 的峰合进一张谱，得到的是一张从未被采集过的谱。
    """

    if mode not in SCAN_MODES:
        raise MsError(
            "BAD_SCAN_MODE",
            f"scanMode 只能是 {SCAN_MODES} 之一，收到 {mode!r}。",
        )
    if not np.isfinite(target_rt):
        raise MsError("BAD_RETENTION_TIME", "target_rt 必须是有限数值。")
    # 先挡 0 张谱：否则下面的 RT 范围警告会对空数组求 min()，抛出一个非 MsError 的
    # ValueError（实测），到 worker 里就变成没有信息量的 INTERNAL。
    require_spectra(handle)

    allowed: np.ndarray | None = None
    if level is not None:
        # 复用 eic/peaks 那套校验：<1 报 BAD_MS_LEVEL，不存在报 MS_LEVEL_NOT_PRESENT
        # 并附上各级谱数——拒绝消息比"没找到谱"更有用。
        resolved, _ = select_scan_level(handle, level)
        allowed = handle.ms_levels == resolved

    warnings: list[str] = []
    rt_min = float(handle.retention_times.min())
    rt_max = float(handle.retention_times.max())
    if target_rt < rt_min or target_rt > rt_max:
        warnings.append(
            f"请求的保留时间 {target_rt:g} min 超出数据范围 "
            f"[{rt_min:.4f}, {rt_max:.4f}] min，将返回最近的边界扫描点。"
        )

    if mode == "nearest":
        return [_nearest_index_in(handle, target_rt, allowed)], warnings

    candidates = window_indices(handle.retention_times, target_rt, window_min)
    if allowed is not None:
        candidates = candidates[allowed[candidates]]
    if candidates.size == 0:
        warnings.append(
            f"在 {target_rt:g} ± {window_min:g} min 内没有任何扫描点，"
            "已退化为最近的一张谱。"
        )
        return [_nearest_index_in(handle, target_rt, allowed)], warnings

    if mode == "window":
        if allowed is None:
            used = sorted({int(value) for value in handle.ms_levels[candidates].tolist()})
            if len(used) > 1:
                counts = "；".join(
                    f"MS{value}: {int(np.count_nonzero(handle.ms_levels[candidates] == value))} 张"
                    for value in used
                )
                raise MsError(
                    "MSLEVEL_MIXED_WINDOW",
                    f"{target_rt:g} ± {window_min:g} min 窗口内跨了多个 ms level（{counts}）。"
                    "把 MS1 与 MS2 的峰合并成一张谱没有物理含义，请用 readMsLevel 指定一级，"
                    "或收窄 windowMin 只覆盖一级。",
                )
        return candidates.tolist(), warnings

    # apex：窗口内逐张读，取总强度最大者。
    best_index = int(candidates[0])
    best_total = -1.0
    for index in candidates.tolist():
        _, intensity_values, _, _, _ = read_spectrum_by_index(handle, index)
        total = float(intensity_values.sum()) if intensity_values.size else 0.0
        if total > best_total:
            best_total = total
            best_index = index
    return [best_index], warnings


def spectrum_at(
    handle: MzmlHandle,
    target_rt: float,
    *,
    mode: str = "nearest",
    window_min: float = 0.05,
    merge: str = "sum",
    merge_tolerance: float = 0.01,
    mz_min: float | None = None,
    mz_max: float | None = None,
    min_intensity: float | None = None,
    normalize: bool = False,
    top_n: int = 20,
    level: int | None = None,
) -> dict[str, object]:
    """取出指定保留时间对应的质谱图，并给出摘要。

    :param level: 只读这一级的谱；``None`` 表示不限级（``window`` 跨级时会拒答，
        见 :func:`select_scan`）。
    :returns: 可直接 JSON 序列化的摘要；完整峰表由调用方落盘。
        键 ``mz``/``intensity`` 保存 numpy 数组，供落盘使用，
        因此这个返回值本身不适合直接 JSON 化——用
        :func:`spectrum_summary` 取可序列化部分。
    """

    if top_n < 1:
        raise MsError("BAD_TOP_N", "top_n 至少为 1。")

    indices, warnings = select_scan(
        handle, target_rt, mode=mode, window_min=window_min, level=level
    )

    mz_blocks: list[np.ndarray] = []
    intensity_blocks: list[np.ndarray] = []
    levels: list[int] = []
    precursors: list[dict[str, object] | None] = []
    for index in indices:
        mz_values, intensity_values, scan_level, precursor, _ = read_spectrum_by_index(
            handle, index
        )
        mz_blocks.append(mz_values)
        intensity_blocks.append(intensity_values)
        levels.append(scan_level)
        precursors.append(precursor)

    if level is not None and sorted(set(levels)) != [level]:
        raise MsError(
            "MSLEVEL_MISMATCH",
            f"按 MS{level} 选出的扫描点里出现了级别 {sorted(set(levels))}——"
            "过滤没有生效，拒绝返回一张混合谱。",
        )

    if mode == "window" and len(indices) > 1:
        mz_values, intensity_values = merge_spectra(
            mz_blocks, intensity_blocks, merge_tolerance, merge
        )
    else:
        mz_values, intensity_values = mz_blocks[0], intensity_blocks[0]

    empty_raw = mz_values.size == 0
    raw_peak_count = int(mz_values.size)
    raw_mz_min = float(mz_values.min()) if mz_values.size else None
    raw_mz_max = float(mz_values.max()) if mz_values.size else None

    mz_values, intensity_values, normalized = prepare_spectrum(
        mz_values,
        intensity_values,
        mz_min=mz_min,
        mz_max=mz_max,
        min_intensity=min_intensity,
        normalize=normalize,
    )

    if empty_raw:
        warnings.append(
            f"保留时间 {handle.retention_times[indices[0]]:.4f} min 处的扫描点本身没有数据点（空谱）。"
        )
    elif mz_values.size == 0:
        # 把未过滤前的真实范围报出来：调用方最需要知道的是「数据根本不在这里」。
        warnings.append(
            f"筛选之后没有任何峰，但该扫描点本身有 {raw_peak_count} 个峰，"
            f"实际 m/z 范围是 {raw_mz_min:.4f}~{raw_mz_max:.4f}。"
            "请检查 mz_min/mz_max 或 min_intensity 是否设错。"
        )

    used_rt = float(handle.retention_times[indices[len(indices) // 2]])
    result: dict[str, object] = {
        "requestedRetentionTimeMin": float(target_rt),
        "usedRetentionTimeMin": used_rt,
        "deltaRetentionTimeMin": float(used_rt - target_rt),
        "scanMode": mode,
        "scansUsed": len(indices),
        "scanIndex": indices[0],
        "msLevels": sorted(set(levels)),
        # 只在显式给了级别时回显，避免既有调用的返回形状变化。
        **({"readMsLevel": level} if level is not None else {}),
        "rawPeakCount": raw_peak_count,
        "rawMzMin": raw_mz_min,
        "rawMzMax": raw_mz_max,
        "mzMin": float(mz_values.min()) if mz_values.size else None,
        "mzMax": float(mz_values.max()) if mz_values.size else None,
        "peakCount": int(mz_values.size),
        "totalIntensity": float(intensity_values.sum()) if intensity_values.size else 0.0,
        "normalized": normalized,
        "warnings": warnings,
        "mz": mz_values,
        "intensity": intensity_values,
    }
    # 母离子信息：单张谱直接用它的；合并谱只在各谱取值一致时才给（见 _merge_precursors）。
    # 文件没记录（MS1 / EI）时**整个键不出现**，不用 null 占位。
    precursor = _merge_precursors(precursors, warnings)
    if precursor is not None:
        result["precursor"] = precursor
    return result


def top_peaks(
    mz_values: np.ndarray, intensity_values: np.ndarray, top_n: int
) -> list[list[float]]:
    """按强度取前 N 个峰，返回 ``[[mz, intensity], ...]``。"""

    if mz_values.size == 0:
        return []
    count = min(top_n, mz_values.size)
    order = np.argsort(intensity_values)[::-1][:count]
    # 同强度时按 m/z 升序，保证输出可复现。
    ordered = sorted(
        order.tolist(),
        key=lambda i: (-float(intensity_values[i]), float(mz_values[i])),
    )
    return [
        [round(float(mz_values[i]), 6), round(float(intensity_values[i]), 6)]
        for i in ordered
    ]


def spectrum_summary(result: dict[str, object], top_n: int = 20) -> dict[str, object]:
    """把 :func:`spectrum_at` 的结果转成 JSON 可序列化的摘要。"""

    mz_values = result["mz"]
    intensity_values = result["intensity"]
    assert isinstance(mz_values, np.ndarray)
    assert isinstance(intensity_values, np.ndarray)

    base_index = int(np.argmax(intensity_values)) if intensity_values.size else -1
    summary = {
        key: value
        for key, value in result.items()
        if key not in ("mz", "intensity")
    }
    summary["basePeakMz"] = (
        round(float(mz_values[base_index]), 6) if base_index >= 0 else None
    )
    summary["basePeakIntensity"] = (
        round(float(intensity_values[base_index]), 6) if base_index >= 0 else None
    )
    summary["topPeaks"] = top_peaks(mz_values, intensity_values, top_n)
    return summary


def _transition_label(
    precursor: dict[str, object],
    selected_mz: np.ndarray,
    peak_count: int,
    raw_peak_count: int,
    level: int,
) -> str | None:
    """一张谱如果是"单点 MS2"，给它一个 ``Q1>Q3@CE`` 的标签；否则 ``None``。

    四个条件**同时**成立才给（每一条都有实测理由）：

    * ``raw_peak_count == 1``——用**未过滤**的峰数。``peak_count`` 是 m/z 过滤之后的，
      拿它判"单峰"会把一张多峰谱说成单点谱，合成出假的 transition（实测：
      ``ms_scans(mzMin=90, mzMax=100)`` 就会这样）；
    * ``peak_count == 1``——那个峰还得通过过滤，否则没有 Q3 可写；
    * ``level >= 2``——产物离子谱定义上是 MS2；这一条挡掉单峰的 MS1 与 SIM（SIM 没有 Q3）；
    * Q1 与 CE 都要有——缺 CE 时 ``136>94`` 会让两条不同能量的 transition 撞名。

    返回值是**标签**，不是主键：``:g`` 只保留 6 位有效数字（高分辨数据的 144.982498 会写成
    144.982）。要去重或连接，请用 ``(precursorMz, basePeakMz, collisionEnergy)`` 三列数值。
    """

    if level < 2 or peak_count != 1 or raw_peak_count != 1:
        return None
    q1 = precursor.get("mz")
    energy = precursor.get("collisionEnergy")
    if q1 is None or energy is None:
        return None
    return f"{float(q1):g}>{float(selected_mz[0]):g}@{float(energy):g}"


def scan_overview(
    handle: MzmlHandle,
    *,
    mz_min: float | None = None,
    mz_max: float | None = None,
    stride: int = 1,
) -> dict[str, object]:
    """遍历所有扫描点，给出每张谱的峰数与 TIC 概览。

    :param stride: 抽样步长；1 表示逐张都读。
    :returns: 含 ``records``（落盘用）与统计量的字典。
    :raises MsError: ``NO_SPECTRA``——0 张谱时拒答。一张返回 0 行的表看起来像"枚举成功、
        这个文件里就是没有扫描点"，而真相会是"这份数据是色谱图，没有谱可枚举"。
    """

    if stride < 1:
        raise MsError("BAD_STRIDE", "stride 至少为 1。")
    require_spectra(handle)

    records: list[dict[str, object]] = []
    empty_scans = 0
    for index in range(0, handle.scan_count, stride):
        mz_values, intensity_values, level, precursor, conditions = (
            read_spectrum_by_index(handle, index)
        )
        mask = np.isfinite(mz_values) & np.isfinite(intensity_values)
        if mz_min is not None:
            mask &= mz_values >= mz_min
        if mz_max is not None:
            mask &= mz_values <= mz_max
        selected = intensity_values[mask]
        selected_mz = mz_values[mask]
        peak_count = int(selected.size)
        if mz_values.size == 0:
            empty_scans += 1
        # 基峰取**过滤后**的峰集：与同一行的 peakCount / tic 描述同一个视图，
        # 否则会给出一颗"在你窗口外面"的基峰。
        base_peak_mz = (
            round(float(selected_mz[int(np.argmax(selected))]), 6) if peak_count else None
        )
        record: dict[str, object] = {
            "scanIndex": index,
            "retentionTimeMin": round(float(handle.retention_times[index]), 6),
            "msLevel": int(level),
            "peakCount": peak_count,
            "tic": float(selected.sum()) if peak_count else 0.0,
            "basePeakMz": base_peak_mz,
        }
        # 每张谱都只有一个母离子信息，不存在合并歧义。文件没记录就整键省略，
        # 落盘时对应单元格为空——空表示"没有这项信息"，不是 0。
        if precursor is not None:
            record["precursor"] = precursor
            transition = _transition_label(
                precursor, selected_mz, peak_count, int(mz_values.size), level
            )
            if transition is not None:
                record["transitionId"] = transition
        # 扫描条件（filter string / 注入时间 / 分辨率 / 窗口）同理：缺的键不出现。
        if conditions is not None:
            record["scan"] = conditions
        records.append(record)

    warnings = list(handle.warnings)
    if empty_scans:
        warnings.append(f"抽样范围内有 {empty_scans} 张空谱（0 个数据点）。")

    tic_values = np.asarray([record["tic"] for record in records], dtype=float)
    apex_position = int(np.argmax(tic_values)) if records else -1
    summary: dict[str, object] = {
        "records": records,
        "sampledScans": len(records),
        "stride": stride,
        "scanCount": handle.scan_count,
        "peakCountMedian": (
            float(np.median([record["peakCount"] for record in records]))
            if records
            else 0.0
        ),
        "peakCountMax": max((record["peakCount"] for record in records), default=0),
        "apexRetentionTimeMin": (
            records[apex_position]["retentionTimeMin"] if apex_position >= 0 else None
        ),
        "apexIntensity": float(tic_values.max()) if records else 0.0,
        "warnings": warnings,
    }
    if stride == 1:
        # stride=1 时这个计数是**完整**的。stride>1 时整键不出现：抽样去重会偏小，
        # 而"偏小的计数"看起来完全正常——本仓库最忌讳的就是这种静默错误。
        transitions = {
            (
                float(record["precursor"]["mz"]),  # type: ignore[index]
                float(record["basePeakMz"]),  # type: ignore[arg-type]
                float(record["precursor"]["collisionEnergy"]),  # type: ignore[index]
            )
            for record in records
            if "transitionId" in record
        }
        if transitions:
            summary["transitionCount"] = len(transitions)
    return summary


def summarize_mzml(handle: MzmlHandle, *, deep: bool = True) -> dict[str, object]:
    """给出一个 mzML 的整体概况（供 probe 使用）。

    ``chromatogramCount`` 是**数出来**的，不是从谱图推断的：有谱的文件上 pymzML 给不出
    这个数，只能扫一遍文件字节（实测 34 MB 约 0.03 s、100 MB 约 0.18 s）。浅层
    （``deep=False``）不扫，此时该字段是 ``None``（= 没数），**不是** 0。
    """

    retention_times = handle.retention_times
    intervals = np.diff(retention_times)
    empty = handle.scan_count == 0

    chromatogram_count = handle.chromatogram_count
    if chromatogram_count is None and deep:
        chromatogram_count = chromatogram_count_from_bytes(handle.path)

    summary: dict[str, object] = {
        "kind": "mzml",
        "path": str(handle.path),
        "spectrumCount": handle.scan_count,
        "chromatogramCount": chromatogram_count,
        "dataKind": (
            "empty"
            if empty and not chromatogram_count
            else "chromatogram-only"
            if empty
            else "spectra"
        ),
        "rtStartMin": None if empty else float(retention_times.min()),
        "rtEndMin": None if empty else float(retention_times.max()),
        "medianScanIntervalMin": (
            float(np.median(intervals)) if intervals.size else None
        ),
        "msLevels": sorted(set(int(level) for level in handle.ms_levels.tolist())),
        "sizeMb": round(handle.source_size / (1024 * 1024), 2),
        "warnings": list(handle.warnings),
    }
    # 扫描窗口并集：回答"这份数据扫到哪"。来自建索引那一遍，deep=False 时也有；
    # 文件没写窗口就整键不出现——填 0 会被读成"扫的是 0–0"。
    if handle.scan_range_mz is not None:
        summary["mzRange"] = list(handle.scan_range_mz)
    if empty:
        # 没有谱就没有"峰数/apex"可报，这些键整块不出现——填 0 会被读成"测出来是 0"。
        return summary
    if deep:
        started = time.perf_counter()
        overview = scan_overview(handle, stride=max(1, handle.scan_count // 500))
        summary["peakCountMedian"] = overview["peakCountMedian"]
        summary["peakCountMax"] = overview["peakCountMax"]
        summary["sampledScans"] = overview["sampledScans"]
        summary["apex"] = {
            "retentionTimeMin": overview["apexRetentionTimeMin"],
            "summedIntensity": overview["apexIntensity"],
        }
        summary["scanOverviewSeconds"] = round(time.perf_counter() - started, 3)
        if overview["warnings"]:
            summary["warnings"] = overview["warnings"]
    return summary
