"""读 mzML 的 ``chromatogramList``：目录、单条曲线、以及它们自己的 CV 元数据。

**为什么需要单独一层**：MRM/SRM、SIM 这类采集把每条 transition 写成一条色谱，谱图里只有
一个点。这不是"少一个工具"，而是 mzML 里另一个一等对象——它的 Q1/Q3/CE 挂在
``chromatogram`` 上，不在谱上。

三条实现约束，都是实测撞出来的：

1. **不要在谱图句柄的 reader 上翻 ``skip_chromatogram``**。``Chromatogram`` 没有
   ``scan_time_in_minutes()``，翻开关之后它们会被 :func:`ms_reader.mzml_reader.build_handle`
   当成"缺保留时间的坏谱"跳掉，结果仍是 0 张谱，只多一条假警告。所以这里另开一个
   reader，只做色谱这一件事。
2. **一次流式遍历，别逐条按 id 取**。pymzML 的 ``reader[id]`` 走线性扫描，实测 30 MB
   文件上单次约 1.5 s；而一次遍历拿全部 47 条只要 0.055 s。
3. **不要用 pymzML 的 ``get_chromatogram_properties()``**。按 id 取时它把 ``<chromatogram>``
   片段单独解析，根元素丢了 xmlns，于是它那些 ``tag.endswith("}cvParam")`` 的判断全部落空，
   Q1/Q3/CE/类型**一律返回 None**——文件里明明有。这里的匹配一律"去掉命名空间前缀再比标签名"，
   所以带不带 xmlns 结果一样。

另外两个 CV 细节：Q1 与 Q3 用的是**同一个** accession（``MS:1000827``），所以必须先在
``<precursor>`` / ``<product>`` 里定位、再在各自内部取；强度数组自带单位（MS 色谱是
``number of detector counts``，泵压是 ``pascal``），跨色谱比较或相加强度没有意义。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator

import numpy as np

from .errors import MsError
from .mzml_reader import MzmlHandle
from .pymzml_support import close_reader, open_reader

#: 曲线缓存的总点数上限。超过之后目录照样给，只是不再缓存曲线——``curve()`` 会为被请求
#: 的那一条单独再读一遍。这是一个**已文档化**的行为（README「边界」一节），不是暗中生效。
MAX_CACHED_POINTS = 5_000_000

#: chromatogram 类型 accession → 短码。其余类型按 cvParam 的 ``name`` 原文回退，
#: **绝不返回 None 冒充"没有类型"**。
_TYPE_CODES = {
    "MS:1000235": "TIC",       # total ion current chromatogram
    "MS:1000627": "SIC",       # selected ion current chromatogram
    "MS:1000628": "BPC",       # basepeak intensity chromatogram
    "MS:1000812": "SIM",       # selected ion monitoring chromatogram
    "MS:1000813": "MRM",       # multiple reaction monitoring chromatogram
    "MS:1000814": "SRM",       # selected reaction monitoring chromatogram
    "MS:1000815": "CRM",       # consecutive reaction monitoring chromatogram
    "MS:1001472": "SIM",
    "MS:1001473": "SRM",       # selected reaction monitoring chromatogram（本机实测用这个）
    "MS:1001474": "CRM",
    "MS:1001475": "SIM",
    "MS:1001476": "SIM",
    "MS:1001477": "SRM",
    "MS:1001478": "SRM",
    "MS:1001479": "CRM",
    "MS:1001480": "CRM",
    "MS:1003019": "PRESSURE",  # pressure chromatogram（液相泵压，不是质谱数据）
    "MS:1003020": "FLOW",      # flow rate chromatogram（液相流速，不是质谱数据）
}

_ISO_TARGET = "MS:1000827"     # isolation window target m/z
_COLLISION_ENERGY = "MS:1000045"
_POSITIVE_SCAN = "MS:1000130"
_NEGATIVE_SCAN = "MS:1000129"
_INTENSITY_ARRAY = "MS:1000515"


@dataclass(frozen=True)
class ChromatogramEntry:
    """一条色谱的目录项：只有元数据，不含曲线数组。"""

    index: int
    id: str
    type: str | None
    type_accession: str | None
    q1: float | None
    q3: float | None
    collision_energy: float | None
    polarity: str | None
    intensity_unit: str | None
    points: int
    rt_start_min: float | None
    rt_end_min: float | None
    apex_retention_time_min: float | None
    apex_intensity: float | None

    def to_dict(self) -> dict[str, object]:
        """转成可直接 JSON 化的 camelCase 字典（与其它工具的字段命名一致）。"""

        return {
            "index": self.index,
            "id": self.id,
            "type": self.type,
            "typeAccession": self.type_accession,
            "q1": self.q1,
            "q3": self.q3,
            "collisionEnergy": self.collision_energy,
            "polarity": self.polarity,
            "intensityUnit": self.intensity_unit,
            "points": self.points,
            "rtStartMin": self.rt_start_min,
            "rtEndMin": self.rt_end_min,
            "apexRetentionTimeMin": self.apex_retention_time_min,
            "apexIntensity": self.apex_intensity,
        }


# --------------------------------------------------------------------------
# 命名空间无关的标签 / CV 读取
# --------------------------------------------------------------------------


def _local(tag: object) -> str:
    """标签去掉命名空间前缀。``{ns}cvParam`` 与 ``cvParam`` 得到同一个结果。"""

    return str(tag).rsplit("}", 1)[-1]


def _child(element: Any, name: str) -> Any:
    """第一个**直接子**元素，按去前缀后的标签名匹配。"""

    if element is None:
        return None
    for item in element:
        if _local(getattr(item, "tag", "")) == name:
            return item
    return None


def _cv_params(element: Any, *, direct: bool = True) -> Iterator[Any]:
    """某个元素里的 cvParam（默认只看直接子元素，避免把数组层的 CV 混进来）。"""

    if element is None:
        return
    source = list(element) if direct else element.iter()
    for node in source:
        if _local(getattr(node, "tag", "")) == "cvParam":
            yield node


def _cv_float(element: Any, accession: str) -> float | None:
    """在元素内部（任意深度）取某个 accession 的第一个可用数值。"""

    for node in _cv_params(element, direct=False):
        if node.get("accession") != accession:
            continue
        text = (node.get("value") or "").strip()
        if not text:
            continue
        try:
            return float(text)
        except ValueError:
            continue
    return None


def _type_of(element: Any) -> tuple[str | None, str | None]:
    """chromatogram 的类型：先按已知 accession 给短码，未知则退回 cvParam 的 name 原文。

    :returns: ``(type, accession)``；两者都可能为 None（文件没写类型）。
    """

    for node in _cv_params(element):
        accession = node.get("accession")
        code = _TYPE_CODES.get(str(accession))
        if code is not None:
            return code, str(accession)
    # 未知类型：名字里带 "chromatogram" 的那个 CV 就是类型（压力/流速这类非质谱通道
    # 若没被收进上表，也走这里）。返回 name 原文，别拿 None 冒充"没有类型"。
    for node in _cv_params(element):
        name = (node.get("name") or "").strip()
        if "chromatogram" in name.lower():
            accession = node.get("accession")
            return name, (str(accession) if accession else None)
    return None, None


def _polarity_of(element: Any) -> str | None:
    seen_positive = seen_negative = False
    for node in _cv_params(element):
        accession = node.get("accession")
        if accession == _POSITIVE_SCAN:
            seen_positive = True
        elif accession == _NEGATIVE_SCAN:
            seen_negative = True
    if seen_positive:
        return "positive"
    if seen_negative:
        return "negative"
    return None


def _intensity_unit_of(element: Any) -> str | None:
    """强度数组自己声明的单位；没有就不给（而不是默认成"计数值"）。"""

    for node in element.iter():
        if _local(getattr(node, "tag", "")) != "binaryDataArray":
            continue
        params = list(_cv_params(node))
        if not any(item.get("accession") == _INTENSITY_ARRAY for item in params):
            continue
        for item in params:
            if item.get("accession") == _INTENSITY_ARRAY:
                unit = (item.get("unitName") or "").strip()
                return unit or None
    return None


def _transition_of(element: Any) -> dict[str, float]:
    """Q1 / Q3 / CE。

    三者分属不同子元素，且 Q1 与 Q3 **共用同一个 accession**：整段取会把 Q3 当成 Q1。
    """

    result: dict[str, float] = {}
    precursor = _child(element, "precursor")
    product = _child(element, "product")

    q1 = _cv_float(precursor, _ISO_TARGET)
    q3 = _cv_float(product, _ISO_TARGET)
    if q1 is not None:
        result["q1"] = q1
    if q3 is not None:
        result["q3"] = q3
    energy = _cv_float(precursor, _COLLISION_ENERGY)
    if energy is not None:
        result["collisionEnergy"] = energy
    return result


def _entry_of(
    position: int, element: Any, time_axis: np.ndarray, intensity: np.ndarray
) -> ChromatogramEntry:
    """把一条已经解好轴的元素变成目录项。"""

    name = element.get("id")
    if name is None:
        raise MsError(
            "MALFORMED_CHROMATOGRAM",
            "这个 mzML 里有一条色谱没有 id；没有 id 就无法按名字取，也无法核对是不是同一条。",
        )

    declared = element.get("index")
    index = int(declared) if str(declared).isdigit() else position

    chromatogram_type, type_accession = _type_of(element)
    transition = _transition_of(element)

    apex_rt = apex_intensity = None
    if intensity.size:
        finite = np.isfinite(intensity)
        if finite.any():
            apex_position = int(np.argmax(np.where(finite, intensity, -np.inf)))
            apex_intensity = float(intensity[apex_position])
            apex_rt = float(time_axis[apex_position])

    return ChromatogramEntry(
        index=index,
        id=str(name),
        type=chromatogram_type,
        type_accession=type_accession,
        q1=transition.get("q1"),
        q3=transition.get("q3"),
        collision_energy=transition.get("collisionEnergy"),
        polarity=_polarity_of(element),
        intensity_unit=_intensity_unit_of(element),
        points=int(time_axis.size),
        rt_start_min=float(time_axis.min()) if time_axis.size else None,
        rt_end_min=float(time_axis.max()) if time_axis.size else None,
        apex_retention_time_min=apex_rt,
        apex_intensity=apex_intensity,
    )


def _decode_axes(item: Any) -> tuple[np.ndarray, np.ndarray]:
    """解一条色谱的时间轴与强度轴。

    解码交给 pymzML 的 ``Chromatogram``（base64 + zlib + 32/64 位浮点都由它处理），
    本模块只负责把元素交过去——自己写一个解码器会与它的精度口径分叉。
    """

    time_axis = np.asarray(item.time, dtype=float)
    intensity = np.asarray(item.i, dtype=float)
    return time_axis, intensity


# --------------------------------------------------------------------------
# 目录与取数
# --------------------------------------------------------------------------


def _iter_chromatograms(reader: Any) -> Iterator[tuple[int, Any]]:
    """遍历 reader，只产出 chromatogram 对象（谱图对象在这里一律丢掉）。

    判类用**元素名**而不是对象类型：``skip_chromatogram=False`` 时两类对象混在同一个
    迭代流里，按元素名判对 pymzML 的版本差异更稳。
    """

    position = 0
    for item in reader:
        element = getattr(item, "element", None)
        if element is None or _local(getattr(element, "tag", "")) != "chromatogram":
            continue
        yield position, item
        position += 1


def catalog(handle: MzmlHandle) -> list[ChromatogramEntry]:
    """列出文件里的全部色谱，并把曲线缓存到句柄上。

    代价是**一次完整遍历**（实测 306 KB 的纯色谱图文件 0.055 s；34 MB 的有谱文件 0.37 s
    ——后者会把所有谱也解析一遍再丢掉，所以只应在真要色谱时调用）。

    单条色谱解不出来时**跳过它并记一条警告**，不让一条坏数据毁掉整张目录。

    :returns: 按文件顺序排列的目录项（可能为空表）。
    """

    cached = getattr(handle, "_chromatogram_catalog", None)
    if cached is not None:
        return cached

    entries: list[ChromatogramEntry] = []
    curves: dict[str, tuple[np.ndarray, np.ndarray]] = (
        getattr(handle, "_chromatogram_curves", None) or {}
    )
    total_points = sum(int(time.size) for time, _ in curves.values())
    capped = bool(getattr(handle, "_chromatogram_curves_capped", False))

    reader = open_reader(handle.path, skip_chromatogram=False)
    try:
        for position, item in _iter_chromatograms(reader):
            try:
                time_axis, intensity = _decode_axes(item)
                if time_axis.size != intensity.size:
                    raise MsError(
                        "MALFORMED_CHROMATOGRAM",
                        f"色谱 {item.ID!r} 的时间轴（{time_axis.size} 点）与强度轴"
                        f"（{intensity.size} 点）长度不一致，无法配对。",
                    )
                entry = _entry_of(position, item.element, time_axis, intensity)
            except MsError as error:
                message = f"跳过了 1 条色谱：{error.message}"
                if message not in handle.warnings:
                    handle.warnings.append(message)
                continue

            entries.append(entry)
            if capped:
                continue
            if total_points + entry.points > MAX_CACHED_POINTS:
                # 到顶之后不再缓存：`curve()` 会为被请求的那一条单独读一遍。
                capped = True
                continue
            curves[entry.id] = (time_axis, intensity)
            total_points += entry.points
    finally:
        close_reader(reader)

    handle._chromatogram_catalog = entries
    handle._chromatogram_curves = curves
    handle._chromatogram_curves_capped = capped
    if handle.chromatogram_count is None:
        # 目录本身就是最可靠的计数——它数的是"解析出来的条目"，不是文件头里声明的数。
        handle.chromatogram_count = len(entries)
    if capped:
        message = (
            f"色谱曲线合计超过 {MAX_CACHED_POINTS:,} 点，本次只缓存了一部分；"
            "取未缓存的曲线会再读一遍文件（结果不变，只是慢）。"
        )
        if message not in handle.warnings:
            handle.warnings.append(message)
    return entries


def find(
    handle: MzmlHandle,
    *,
    chromatogram_id: str | None = None,
    index: int | None = None,
) -> ChromatogramEntry:
    """按 id 或 index 找一条色谱。

    :raises MsError: ``CHROMATOGRAM_NOT_FOUND``（没有色谱、或对不上）、
        ``BAD_CHROMATOGRAM_SELECTOR``（id 与 index 都没给）。
    """

    entries = catalog(handle)
    if not entries:
        raise MsError(
            "CHROMATOGRAM_NOT_FOUND",
            f"{handle.path} 里没有色谱图：chromatogramList 不存在或为空。"
            "如果是 0 张谱的文件，那这份文件确实没有可读的数据（请检查转换结果）。",
        )

    if chromatogram_id is not None:
        wanted = str(chromatogram_id).strip()
        for entry in entries:
            if entry.id == wanted:
                return entry
        # 不做模糊匹配：`SRM SIC 87,46` 与 `SRM SIC 87.0,46.0` 是两条不同的名字，
        # 猜一个近似会把用户带到另一条曲线上。
        shown = entries[:10]
        available = ", ".join(repr(item.id) for item in shown)
        more = f"……（共 {len(entries)} 条）" if len(entries) > len(shown) else ""
        raise MsError(
            "CHROMATOGRAM_NOT_FOUND",
            f"没有 id 为 {wanted!r} 的色谱。这份文件里的前 {len(shown)} 条是："
            f"{available}{more}。要完整清单请用 action='list'。",
        )

    if index is not None:
        for entry in entries:
            if entry.index == int(index):
                return entry
        raise MsError(
            "CHROMATOGRAM_NOT_FOUND",
            f"没有 index 为 {int(index)} 的色谱；这份文件里的 index 范围是 "
            f"{min(item.index for item in entries)}..{max(item.index for item in entries)}。",
        )

    raise MsError(
        "BAD_CHROMATOGRAM_SELECTOR",
        "action='get' 需要 chromatogramId（如 'SRM SIC 87,46'）或 chromatogramIndex 二者之一。",
    )


def curve(
    handle: MzmlHandle, entry: ChromatogramEntry
) -> tuple[np.ndarray, np.ndarray]:
    """取一条色谱的两条轴：命中缓存就直接返回，否则为它单独读一遍文件。"""

    curves = getattr(handle, "_chromatogram_curves", None) or {}
    cached = curves.get(entry.id)
    if cached is not None:
        return cached

    reader = open_reader(handle.path, skip_chromatogram=False)
    try:
        for position, item in _iter_chromatograms(reader):
            element = item.element
            declared = element.get("index")
            position_of = int(declared) if str(declared).isdigit() else position
            if str(element.get("id")) != entry.id and position_of != entry.index:
                continue
            time_axis, intensity = _decode_axes(item)
            return time_axis, intensity
    finally:
        close_reader(reader)

    raise MsError(
        "CHROMATOGRAM_NOT_FOUND",
        f"重新遍历文件也没有找到色谱 {entry.id!r}，文件可能在读取期间被改动过。",
    )


def inline_entries(
    entries: list[ChromatogramEntry], limit: int = 20
) -> list[dict[str, object]]:
    """把目录切成"内联回传用"的一小段（完整表由 service 层落 CSV）。"""

    return [entry.to_dict() for entry in entries[: max(0, limit)]]
