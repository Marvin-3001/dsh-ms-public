"""读取安捷伦 ``.d`` 的**方法参数**（LC 泵 / 柱温箱 / 自动进样器）。

方法文件不在 ``AcqData/`` 顶层，而在**以方法名命名的子目录**里::

    AcqData/<方法名>.m/BinPump_1.xml
    AcqData/<方法名>.m/TCC_1.xml
    AcqData/<方法名>.m/ALS_1.xml

方法名可以是 ``Example method 1.m``、``run-2.M`` 这类——含空格、大小写不一——
所以这里按**目录发现**，不拼固定路径。

三条边界：

* **不读 ``ConfigurationXml`` 的整块内容。** 它是转义后的设备配置，里面同时写着序列号、
  固件与内网 IP。本模块只按白名单取几个值（泵的压力单位、进样器的定量环/注射器体积），
  取完即丢：原始文本不进返回值，也不拼进任何字段。
* **缺的键不出现。** 柱温箱文件不在时整块 ``method.lc.column`` 不出现，而不是给一串
  ``null``——``null`` 会被读成"测出来是空"。
* **不猜。** ``<Timetable />`` 是空元素（真实 2D 方法里就有），这时给
  ``gradientStatus="absent"``，不写成"梯度为空"；它也可能是列编辑器的空表，
  与"没有梯度"不是一回事，所以只报事实。

字段的单位按安捷伦这套 XML 的既定口径写进键名（``flowMlPerMin`` / ``injectionVolumeUl`` /
``leftTempC`` / ``stopTimeMin``），**数值本身不做换算**；文件没写单位的字段保留原始键名
（``drawSpeed`` / ``washTime``），不替它安一个单位。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import xml.etree.ElementTree as ET

#: 一类方法文件对应一个模块，**按文件名精确匹配**（``BinPump_1`` / ``BinPump1`` / ``Pump_2``）。
#: 不能用前缀匹配：方法目录里还有 ``ALS_1_MethodMetaData.xml``、``ALS_1_Pretreatment.xml``，
#: 前缀匹配会把它们当成"三份进样器方法文件"。
_MODULE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pump", re.compile(r"^(?:BinPump|Pump)(?:_?\d+)?$", re.IGNORECASE)),
    ("column", re.compile(r"^TCC(?:_?\d+)?$", re.IGNORECASE)),
    ("autosampler", re.compile(r"^ALS(?:_?\d+)?$", re.IGNORECASE)),
)

#: 时间表最多回传这么多条，超出报数（方法文件本身不受影响）。
MAX_TIMETABLE_ENTRIES = 100

#: ``method.status`` 的取值。``unsupported`` 与 ``unparsed`` 必须分开：
#: 前者是"这一代/这一类方法文件不是这套"，后者是"文件在、但读不出来"。
METHOD_STATUSES = ("parsed", "partial", "missing", "unsupported", "unparsed")


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _float(value: str | None) -> float | None:
    text = _text(value)
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _enum(value: str | None) -> str | None:
    """去掉安捷伦的枚举前缀：``VialSamplerInjectionModeEnum_NeedleWash`` → ``NeedleWash``。"""

    text = _text(value)
    if text is None:
        return None
    return text.rsplit("_", 1)[-1] if "_" in text else text


def _file_fingerprint(path: Path) -> dict[str, object]:
    """方法文件的身份：大小、修改时间、sha256。

    方法文件不在 mzML/msaccess 的 ``sourceFiles`` 里，所以"方法就是这一份"只能由
    插件自己算哈希来证明。
    """

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    stat = path.stat()
    return {
        "sizeBytes": stat.st_size,
        "mtime": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        .astimezone()
        .isoformat(timespec="seconds"),
        "sha256": digest.hexdigest(),
    }


def _module_files(
    directory: Path,
) -> tuple[dict[str, Path], dict[str, list[Path]]]:
    """在方法目录里按模块找文件。

    :returns: ``(每类选中的文件, 每类命中的全部文件)``。同类有多个（如
        ``BinPump_1``/``BinPump_2``）时只解析排序后的第一个，但**全部**都进哈希清单——
        它们是"这次采集用过的方法文件"，不能因为没解析就把第二份从身份里删掉。
    """

    xml_files = sorted(item for item in directory.glob("*.xml") if item.is_file())
    chosen: dict[str, Path] = {}
    matched: dict[str, list[Path]] = {}
    for family, pattern in _MODULE_PATTERNS:
        hits = [item for item in xml_files if pattern.match(item.stem)]
        if hits:
            chosen[family] = hits[0]
            matched[family] = hits
    return chosen, matched


def _has_module_xml(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    stems = [item.stem for item in directory.glob("*.xml")]
    return any(
        pattern.match(stem) for _, pattern in _MODULE_PATTERNS for stem in stems
    )


def _method_directory(acq_data: Path) -> Path | None:
    """找到方法目录：优先"带模块 XML 的子目录"，否则退到 ``*.m`` / ``*.M`` 目录。"""

    directories = sorted(item for item in acq_data.iterdir() if item.is_dir())
    with_modules = [item for item in directories if _has_module_xml(item)]
    candidates = with_modules or [
        item for item in directories if item.suffix.lower() == ".m"
    ]
    return candidates[0] if candidates else None


def _config_values(root: ET.Element) -> dict[str, object]:
    """从 ``ConfigurationXml`` 里按**白名单**取值，其余一律丢弃。

    这一段同时带着序列号、固件与内网 IP——只取下面列出的路径，不返回原始文本。
    """

    raw = root.findtext("ConfigurationXml")
    if not raw:
        return {}
    try:
        config = ET.fromstring(raw)
    except ET.ParseError:
        return {}

    values: dict[str, object] = {}
    unit = _text(config.findtext("PressureUnit"))
    if unit:
        values["pressureUnit"] = unit.replace("Unit_", "").strip().lower()
    syringe = _float(config.findtext("Syringe/InjectionVolume"))
    if syringe is not None:
        values["syringeVolumeUl"] = syringe
    loop = _float(config.findtext("LoopCapillary/InjectionVolume"))
    if loop is not None:
        values["loopVolumeUl"] = loop
    return values


def _channel_letter(value: str | None) -> str | None:
    """``Channel_A`` → ``A``。"""

    text = _text(value)
    if text and text.startswith("Channel_"):
        return text.rsplit("_", 1)[-1]
    return None


def _solvent_initial(root: ET.Element) -> dict[str, float] | None:
    """初始组成来自每个通道的 ``Percentage``（时间表里第一条常是 1 min，不是初始值）。"""

    initial: dict[str, float] = {}
    for element in root.findall("SolventComposition/SolventElement"):
        channel = _channel_letter(element.findtext("Channel"))
        percent = _float(element.findtext("Percentage"))
        if channel and percent is not None:
            initial[channel] = percent
    return initial or None


def _solvents(root: ET.Element) -> dict[str, str]:
    """每个在用通道的溶剂名（取 ``SelectedSolventChannel`` 指向的那一路）。"""

    solvents: dict[str, str] = {}
    for element in root.findall("SolventComposition/SolventElement"):
        channel = _channel_letter(element.findtext("Channel"))
        selected = _text(element.findtext("SelectedSolventChannel"))
        if not channel or not selected:
            continue
        name = _text(
            element.findtext(f"{selected}SolventType/SolventName")
        )
        if name:
            solvents[channel] = name
    return solvents


def _parse_timetable(
    element: ET.Element,
) -> tuple[list[dict[str, object]], int, int]:
    """解析梯度表。

    :returns: ``(组成台阶, 非组成条目数, 被截断条数)``。只有带 ``Percent*`` 的条目算
        组成台阶；只改流速之类的条目计入"非组成条目"，不硬塞进梯度表。
    """

    entries: list[dict[str, object]] = []
    others = 0
    for entry in element.findall("TimetableEntry"):
        time = _float(entry.findtext("Time"))
        percents: dict[str, float] = {}
        for channel in "ABCD":
            value = _float(entry.findtext(f"Percent{channel}"))
            if value is not None:
                percents[channel] = value
        if time is None or not percents:
            others += 1
            continue
        item: dict[str, object] = {"timeMin": time}
        item.update(percents)
        entries.append(item)

    entries.sort(key=lambda item: float(item["timeMin"]))  # type: ignore[arg-type]
    dropped = max(0, len(entries) - MAX_TIMETABLE_ENTRIES)
    return entries[:MAX_TIMETABLE_ENTRIES], others, dropped


def _parse_pump(path: Path) -> dict[str, object]:
    root = ET.parse(path).getroot()
    pump: dict[str, object] = {}

    flow = _float(root.findtext("Flow"))
    if flow is not None:
        pump["flowMlPerMin"] = flow

    stop = root.find("StopTime")
    if stop is not None:
        mode = _enum(stop.findtext("StopTimeMode"))
        if mode:
            pump["stopTimeMode"] = mode
        value = _float(stop.findtext("StopTimeValue"))
        if value is not None:
            pump["stopTimeMin"] = value

    post = root.find("PostTime")
    if post is not None:
        mode = _enum(post.findtext("PostTimeMode"))
        if mode:
            pump["postTimeMode"] = mode

    ramp = _float(root.findtext("MaximumFlowRamp"))
    if ramp is not None:
        pump["maxFlowRamp"] = ramp

    limits: dict[str, float] = {}
    low = _float(root.findtext("LowPressureLimit"))
    high = _float(root.findtext("HighPressureLimit"))
    if low is not None:
        limits["low"] = low
    if high is not None:
        limits["high"] = high
    if limits:
        pump["pressureLimit"] = limits
        unit = _config_values(root).get("pressureUnit")
        if unit:
            pump["pressureUnit"] = unit

    solvents = _solvents(root)
    if solvents:
        pump["solvents"] = solvents

    timetable = root.find("Timetable")
    if timetable is None:
        pump["gradientStatus"] = "absent"
    else:
        entries, others, dropped = _parse_timetable(timetable)
        if entries:
            gradient: dict[str, object] = {"timetable": entries}
            initial = _solvent_initial(root)
            if initial:
                gradient["initial"] = initial
            pump["gradient"] = gradient
            pump["gradientStatus"] = "parsed"
        else:
            pump["gradientStatus"] = "absent"
        if others:
            pump["otherTimetableEntries"] = others
        if dropped:
            pump["timetableOmitted"] = dropped

    return pump


def _parse_column(path: Path) -> dict[str, object]:
    root = ET.parse(path).getroot()
    column: dict[str, object] = {}

    for tag, key in (
        ("LeftTemperatureControl", "leftTempC"),
        ("RightTemperatureControl", "rightTempC"),
    ):
        node = root.find(tag)
        if node is None:
            continue
        temperature = _float(node.findtext("Temperature"))
        if temperature is not None:
            column[key] = temperature
        if "controlMode" not in column:
            mode = _enum(node.findtext("TemperatureControlMode"))
            if mode:
                column["controlMode"] = mode
        if "equilibrationMin" not in column:
            equilibration = _float(node.findtext("NotReadyLimit/EquilibrationTime"))
            if equilibration is not None:
                column["equilibrationMin"] = equilibration

    column_type = _text(root.findtext("EnforceColumnInformation/ColumnType"))
    if column_type:
        column["columnType"] = column_type
    return column


def _parse_autosampler(path: Path) -> dict[str, object]:
    root = ET.parse(path).getroot()
    sampler: dict[str, object] = {}

    injection = root.find("Injection")
    if injection is not None:
        volume = _float(injection.findtext("InjectionVolume"))
        if volume is not None:
            sampler["injectionVolumeUl"] = volume
        mode = _enum(injection.findtext("InjectionMode"))
        if mode:
            sampler["injectionMode"] = mode
        wash = injection.find("NeedleWash")
        if wash is not None:
            wash_time = _float(wash.findtext("WashTime"))
            if wash_time is not None:
                sampler["washTime"] = wash_time
            location = _enum(wash.findtext("NeedleWashLocation"))
            if location:
                sampler["needleWashLocation"] = location

    auxiliary = root.find("Auxiliary")
    if auxiliary is not None:
        for tag, key in (
            ("DrawSpeed", "drawSpeed"),
            ("EjectSpeed", "ejectSpeed"),
            ("WaitTimeAfterDraw", "waitTimeAfterDraw"),
        ):
            value = _float(auxiliary.findtext(tag))
            if value is not None:
                sampler[key] = value

    sampler.update(_config_values(root))
    return sampler


def read_method(acq_data: str | Path) -> tuple[dict[str, object], list[str]]:
    """读一个 ``.d`` 的方法参数。

    :returns: ``(method, warnings)``。``method`` 至少带 ``status``；能读到时另有
        ``directory``、``lc``（``pump`` / ``column`` / ``autosampler``，缺的不出现）
        与 ``provenance``（每个方法文件的 size/mtime/sha256）。
    :raises: 不抛——方法读不到只是元数据不完整，不该让整次调查失败。
    """

    acq = Path(acq_data)
    warnings: list[str] = []
    directory = _method_directory(acq)
    if directory is None:
        return {"status": "missing"}, [
            "AcqData 下没有方法目录（没有以方法名命名的子目录），方法参数读不到。"
        ]

    files, matched = _module_files(directory)
    if not files:
        return {"status": "unsupported", "directory": directory.name}, [
            f"方法目录 {directory.name!r} 里没有 BinPump/TCC/ALS 这类模块 XML，"
            "方法参数读不到（这一代或这一类方法文件不是这套）。"
        ]

    for family, paths in matched.items():
        if len(paths) > 1:
            warnings.append(
                f"{family} 有 {len(paths)} 份方法文件，只解析了 {files[family].name}；"
                "全部文件的哈希都记在 provenance 里。"
            )

    lc: dict[str, object] = {}
    parsed = 0
    unreadable: list[str] = []
    for family, path in files.items():
        try:
            if family == "pump":
                lc["pump"] = _parse_pump(path)
            elif family == "column":
                lc["column"] = _parse_column(path)
            elif family == "autosampler":
                lc["autosampler"] = _parse_autosampler(path)
        except (ET.ParseError, OSError) as error:
            unreadable.append(path.name)
            warnings.append(
                f"{path.name} 解析失败（{type(error).__name__}），这部分方法参数缺失。"
            )
            continue
        parsed += 1

    if parsed == 0:
        return {
            "status": "unparsed",
            "directory": directory.name,
        }, warnings + ["方法目录里的模块 XML 一个都没解析出来，方法参数读不到。"]

    missing = [family for family, _ in _MODULE_PATTERNS if family not in files]
    if missing:
        warnings.append(
            "方法文件不全（缺 "
            + "、".join(missing)
            + "），方法参数只覆盖已解析的部分。"
        )
    status = "parsed" if not missing and not unreadable else "partial"

    method: dict[str, object] = {
        "status": status,
        "directory": directory.name,
        "lc": lc,
        "provenance": {
            path.name: _file_fingerprint(path)
            for paths in matched.values()
            for path in paths
        },
    }
    return method, warnings
