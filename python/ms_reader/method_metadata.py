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
    """方法文件的身份：大小与 sha256。

    方法文件不在 mzML/msaccess 的 ``sourceFiles`` 里，所以"方法就是这一份"只能由
    插件自己算哈希来证明。**不记 mtime**：文件的修改时间不等于方法的修改时间
    （后者在方法报告里，由 S3 读），而每个文件一行 mtime 会白占回传预算。
    """

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "sizeBytes": path.stat().st_size,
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


def _read_lc(acq: Path, warnings: list[str]) -> dict[str, object]:
    """读 LC 那三个模块 XML；``status`` 只描述这一半（MS 那半另给 ``msStatus``）。"""

    directory = _method_directory(acq)
    if directory is None:
        warnings.append(
            "AcqData 下没有方法目录（没有以方法名命名的子目录），方法参数读不到。"
        )
        return {"status": "missing"}

    files, matched = _module_files(directory)
    if not files:
        # 提示语由调用方补：``unsupported`` 的措辞取决于 GC 那半读没读到
        # （见 :func:`read_method`），这里先不下结论。
        return {"status": "unsupported", "directory": directory.name}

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
        warnings.append("方法目录里的模块 XML 一个都没解析出来，方法参数读不到。")
        return {"status": "unparsed", "directory": directory.name}

    missing = [family for family, _ in _MODULE_PATTERNS if family not in files]
    if missing:
        warnings.append(
            "方法文件不全（缺 "
            + "、".join(missing)
            + "），方法参数只覆盖已解析的部分。"
        )
    return {
        "status": "parsed" if not missing and not unreadable else "partial",
        "directory": directory.name,
        "lc": lc,
        "provenance": {
            path.name: _file_fingerprint(path)
            for paths in matched.values()
            for path in paths
        },
    }


# -- AcqMethod.xml：MS 参数与方法身份 ---------------------------------------

#: ``MethodReport`` 里的字段 → 归一化键。**不取 ``MethodPath``**：
#: 完整路径已经在 ``sample.Method`` 里有一份，再抄一次只是重复内部路径。
_IDENTITY_FIELDS: tuple[tuple[str, str], ...] = (
    ("Version", "version"),
    ("MethodName", "name"),
    ("EstRunTime", "estimatedRunTimeMin"),
    ("Operator", "operator"),
    ("CreatedBy", "createdBy"),
    ("LastModifiedBy", "lastModifiedBy"),
    ("CreationDate", "createdAt"),
    ("LastModificationDate", "lastModifiedAt"),
)

#: 源参数的名字（``Parameter/Id`` 那一列里的原文）→ 归一化键 + 单位已进键名。
_SOURCE_FIELDS: dict[str, str] = {
    "Gas Temp (°C)": "gasTempC",
    "Gas Flow (l/min)": "gasFlowLPerMin",
    "Nebulizer (psig)": "nebulizerPsig",
    "SheathGasTemp": "sheathGasTempC",
    "SheathGasFlow": "sheathGasFlowLPerMin",
    "VCap": "vcapV",
    "Nozzle Voltage (V)": "nozzleV",
    "Fragmentor": "fragmentorV",
    "Skimmer1": "skimmer1V",
    "OctopoleRFPeak": "octopoleRfPeakV",
}

#: 母离子选择里要留的几项（AutoMS2）。
_PRECURSOR_FIELDS: dict[str, str] = {
    "MaxPrecursorPerCycle": "maxPerCycle",
    "PrecursorThresholdAbs": "absThreshold",
    "PrecursorThresholdRel": "relThresholdPercent",
    "MassErrorTol": "massErrorTolerancePpm",
}


def _local(tag: object) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _child_text(element: ET.Element | None, name: str) -> str | None:
    """按**本地名**取子元素文本（``AcqMethod.xml`` 与它的内嵌文档都带默认命名空间）。"""

    if element is None:
        return None
    for child in element:
        if _local(child.tag) == name:
            return _text(child.text)
    return None


def _segment_index(reference: str | None) -> int | None:
    """``RepeaterTimeSegment_3`` → 3；没有这个引用就是 ``None``。"""

    match = re.search(r"_(\d+)$", reference or "")
    return int(match.group(1)) if match else None


def _section_nodes(document: ET.Element) -> list[dict[str, object]]:
    """把 ``SectionInfo`` 摊平成记录（文档顺序即"参数相邻"的顺序）。"""

    nodes: list[dict[str, object]] = []
    for element in document.iter():
        if _local(element.tag) != "SectionInfo":
            continue
        nodes.append(
            {
                "name": _child_text(element, "Name"),
                "id": _child_text(element, "ID"),
                "value": _child_text(element, "Value"),
                "parentId": _child_text(element, "ParentID"),
                "parentName": _child_text(element, "ParentName"),
                "segment": _segment_index(_child_text(element, "RepeaterId2")),
            }
        )
    return nodes


def _children(
    nodes: list[dict[str, object]], parent_id: object
) -> list[dict[str, object]]:
    if not isinstance(parent_id, str) or not parent_id:
        return []
    return [node for node in nodes if node["parentId"] == parent_id]


def _numbers(
    parameters: dict[str, str], *keys: str
) -> float | None:
    for key in keys:
        value = _float(parameters.get(key))
        if value is not None:
            return value
    return None


def _source_parameters(nodes: list[dict[str, object]]) -> dict[str, object]:
    """把 ``Parameter/Id`` + ``Value`` 的**相邻两行**配成源参数。

    这两行是位置配对的（``Name`` 分别是 ``Parameter`` 与 ``Value``，``ID`` 分别是
    ``Id`` 与 ``Value``），所以按文档顺序扫描；按 ``ID`` 建字典会互相覆盖。
    """

    source: dict[str, object] = {}
    pending: str | None = None
    for node in nodes:
        if node["id"] == "Id" and node["value"]:
            pending = str(node["value"])
            continue
        if node["id"] == "Value" and pending is not None:
            key = _SOURCE_FIELDS.get(pending)
            if key:
                number = _float(node["value"])  # type: ignore[arg-type]
                source[key] = number if number is not None else node["value"]
            pending = None
    return source


def _scan_segment(
    nodes: list[dict[str, object]], segment: object
) -> dict[str, object] | None:
    for node in nodes:
        if node["name"] == "Scan Segments" and node["segment"] == segment:
            return node
    for node in nodes:
        if node["name"] == "Scan Segments":
            return node
    return None


def _collect_experiments(nodes: list[dict[str, object]]) -> list[dict[str, object]]:
    """一个 ``Acquisition Mode`` 一个实验：模式名 + 时间段 + 扫描段参数。

    模式内部有两套命名：单模式写 ``MinRange``/``MaxRange``/``ScanRate``，
    AutoMS2 写 ``MS1MinRange``/``MS2MinRange`` 之类。两套都认，认不出的不编。
    """

    experiments: list[dict[str, object]] = []
    for mode in nodes:
        name = mode["name"] or ""
        if not name.startswith("Acquisition Mode "):
            continue
        by_id: dict[str, str] = {}
        by_name: dict[str, str] = {}
        for child in _children(nodes, mode["id"]):
            if not isinstance(child["value"], str):
                continue
            if isinstance(child["id"], str):
                by_id[child["id"]] = child["value"]
            if isinstance(child["name"], str):
                by_name[child["name"]] = child["value"]

        experiment: dict[str, object] = {
            "mode": name[len("Acquisition Mode ") :],
            "timeSegment": mode["segment"],
        }
        segment = _scan_segment(nodes, mode["segment"])
        if segment:
            segment_parameters = {
                str(child["name"]): str(child["value"])
                for child in _children(nodes, segment["id"])
                if child["name"] and child["value"]
            }
            if segment_parameters.get("Ion Polarity"):
                experiment["polarity"] = segment_parameters["Ion Polarity"]
            collision = _float(segment_parameters.get("Collision Energy"))
            if collision is not None:
                experiment["collisionEnergyV"] = collision

        scan: dict[str, object] = {}
        low = _numbers(by_id, "MinRange", "MS1MinRange")
        high = _numbers(by_id, "MaxRange", "MS1MaxRange")
        if low is not None and high is not None:
            scan["rangeMz"] = [low, high]
        elif low is not None:
            scan["rangeMzMin"] = low
        elif high is not None:
            scan["rangeMzMax"] = high
        rate = _numbers(by_id, "ScanRate", "MS1ScanRate")
        if rate is not None:
            scan["scanRateHz"] = rate
        if scan:
            experiment["scan"] = scan

        msms: dict[str, object] = {}
        low = _numbers(by_id, "MS2MinRange")
        high = _numbers(by_id, "MS2MaxRange")
        if low is not None and high is not None:
            msms["rangeMz"] = [low, high]
        elif low is not None:
            msms["rangeMzMin"] = low
        elif high is not None:
            msms["rangeMzMax"] = high
        rate = _numbers(by_id, "MS2ScanRate")
        if rate is not None:
            msms["scanRateHz"] = rate
        isolation = by_id.get("IsolationWidthMS2")
        if isolation:
            msms["isolationWidth"] = isolation
        fixed = _float(by_name.get("Use Fixed Collision Energies"))
        if fixed is not None:
            msms["collisionEnergy"] = {"mode": "fixed", "eV": fixed}

        precursor: dict[str, object] = {}
        for entry in _children(nodes, mode["id"]):
            if entry["name"] == "Precursor Selection":
                for item in _children(nodes, entry["id"]):
                    key = _PRECURSOR_FIELDS.get(str(item["id"]))
                    if key is None or not isinstance(item["value"], str):
                        continue
                    number = _float(item["value"])
                    precursor[key] = number if number is not None else item["value"]
                break
        if precursor:
            msms["precursor"] = precursor
        if msms:
            experiment["msms"] = msms

        experiments.append(experiment)
    return experiments


def _centroid_thresholds(
    nodes: list[dict[str, object]]
) -> dict[str, float]:
    thresholds: dict[str, float] = {}
    for node in nodes:
        if node["id"] in (
            "MS1CentroidDataAbsThreshold",
            "MS1CentroidDataRELThreshold",
            "MS2CentroidDataAbsThreshold",
            "MS2CentroidDataRELThreshold",
        ):
            number = _float(node["value"])  # type: ignore[arg-type]
            if number is not None:
                thresholds[str(node["id"])] = number
    mapping = {
        "MS1CentroidDataAbsThreshold": "ms1Abs",
        "MS1CentroidDataRELThreshold": "ms1RelPercent",
        "MS2CentroidDataAbsThreshold": "ms2Abs",
        "MS2CentroidDataRELThreshold": "ms2RelPercent",
    }
    return {mapping[key]: value for key, value in thresholds.items()}


def _read_identity(report: ET.Element | None) -> dict[str, object]:
    identity: dict[str, object] = {}
    for tag, key in _IDENTITY_FIELDS:
        value = _child_text(report, tag)
        if value is None:
            continue
        if key == "estimatedRunTimeMin":
            number = _float(value)
            identity[key] = number if number is not None else value
        else:
            identity[key] = value
    return identity


def _read_acqmethod(
    path: Path,
) -> tuple[dict[str, object], dict[str, object], str, list[str]]:
    """读 ``AcqData/AcqMethod.xml``（方法报告，不是模块 XML）。

    :returns: ``(ms, identity, status, warnings)``。``status`` 的取值与 ``method.status``
        同一套；**缺这个文件不报警告**——GC 的那一代本来就没有它，喊一句只会变成噪音。
    """

    warnings: list[str] = []
    if not path.is_file():
        return {}, {}, "missing", warnings

    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as error:
        return {}, {}, "unparsed", [
            f"AcqMethod.xml 解析失败（{type(error).__name__}）：MS 参数与方法身份读不到。"
        ]

    report = next(
        (child for child in root if _local(child.tag) == "MethodReport"), None
    )
    identity = _read_identity(report)

    payload = _child_text(report, "SCICDevicesXml")
    if not payload:
        return {}, identity, "unsupported", [
            "AcqMethod.xml 里没有 SCICDevicesXml（扫描参数通常在这里），MS 参数读不到。"
        ]
    try:
        document = ET.fromstring(payload)
    except ET.ParseError as error:
        return {}, identity, "unsupported", [
            f"AcqMethod.xml 的内嵌扫描参数无法解析（{type(error).__name__}），MS 参数读不到。"
        ]

    nodes = _section_nodes(document)
    experiments = _collect_experiments(nodes)
    thresholds = _centroid_thresholds(nodes)
    source = _source_parameters(nodes)

    ms: dict[str, object] = {}
    for node in nodes:
        if node["name"] == "Expt. Type" and node["value"]:
            ms["experimentType"] = node["value"]
            break
    for node in nodes:
        if node["name"] == "Ion Mode" and node["value"]:
            ms["ionizationMode"] = node["value"]
            break
    if "ionizationMode" not in ms:
        for node in nodes:
            if node["name"] == "Ion Source" and node["value"]:
                ms["ionizationMode"] = node["value"]
                break
    if thresholds:
        ms["centroidThresholds"] = thresholds
    if source:
        ms["source"] = source
    if experiments:
        ms["experiments"] = experiments

    if experiments and (thresholds or source):
        status = "parsed"
    elif experiments or thresholds:
        status = "partial"
    else:
        status = "unsupported"
        warnings.append(
            "AcqMethod.xml 里没有可识别的扫描段参数（没有 Acquisition Mode / "
            "阈值），MS 参数读不到。"
        )
    return ms, identity, status, warnings


#: GC 的机器可读方法（``MSAcqMethod``）里能取的三项。
#: **不取** ``stopTime`` / ``solventDelay``：``stopTime=1``（ByChromatographTime）与 GC
#: 方法报告里的"运行时间 34 min"不是一回事，混进来会被当成运行时长读。
_GC_METHOD_FIELDS: tuple[tuple[str, str], ...] = (
    ("ionSource", "ionSource"),
    ("msInstrument", "msInstrument"),
    ("tuneFile", "tuneFile"),
)


def _read_gc_method(
    acq: Path,
) -> tuple[dict[str, object], str, dict[str, object], list[str]]:
    """读 GC 的 ``qqqacqmethod.xml``（``MSAcqMethod``）：离子源与质谱型号。

    GC 的 ``.d`` 没有 ``AcqMethod.xml``，方法参数是另一套文件（``acqmeth.txt`` /
    ``qqqacqmethod.xml`` / ``.macaml``）。按决策只取**离子源**这一侧的三个字段；
    柱箱程序与进样口留到单独一轮。

    :returns: ``(gc, gcStatus, provenance, warnings)``。文件不存在时 ``missing`` 且
        **不报警告**——LC 数据本来就没有它，喊一句只会变成噪音。
    """

    directory = _method_directory(acq)
    if directory is None:
        return {}, "missing", {}, []
    path = directory / "qqqacqmethod.xml"
    if not path.is_file():
        return {}, "missing", {}, []

    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as error:
        return {}, "unparsed", {}, [
            f"qqqacqmethod.xml 解析失败（{type(error).__name__}）：GC 的离子源读不到。"
        ]

    root_name = _local(root.tag)
    if root_name != "MSAcqMethod":
        return {}, "unsupported", {}, [
            f"{path.name} 的根元素是 {root_name!r}，不是 GC 的 MSAcqMethod；离子源读不到。"
        ]

    gc: dict[str, object] = {}
    for tag, key in _GC_METHOD_FIELDS:
        value = _child_text(root, tag)
        if value:
            gc[key] = value
    if not gc:
        return {}, "unsupported", {}, [
            "qqqacqmethod.xml 里没有 ionSource / msInstrument / tuneFile，离子源读不到。"
        ]
    return gc, "parsed", {path.name: _file_fingerprint(path)}, []


def read_method(acq_data: str | Path) -> tuple[dict[str, object], list[str]]:
    """读一个 ``.d`` 的方法参数与方法身份。

    两半分开记账：``status`` 只描述 LC 模块 XML（泵/柱温/进样器），``msStatus``
    描述 ``AcqMethod.xml``（MS 参数 + 方法身份）。这样"这一代没有 LC 模块 XML"
    （GC）与"这份数据没有方法报告"不会被混成一句话。

    :returns: ``(method, warnings)``。``method`` 至少带 ``status`` 与 ``msStatus``；
        能读到时另有 ``directory``、``lc``、``ms``、``identity``、``gc`` 与 ``provenance``。
    :raises: 不抛——方法读不到只是元数据不完整，不该让整次调查失败。
    """

    acq = Path(acq_data)
    warnings: list[str] = []
    method = _read_lc(acq, warnings)

    ms, identity, ms_status, ms_warnings = _read_acqmethod(acq / "AcqMethod.xml")
    warnings.extend(ms_warnings)
    method["msStatus"] = ms_status
    if identity:
        method["identity"] = identity
    if ms:
        method["ms"] = ms

    gc, gc_status, gc_provenance, gc_warnings = _read_gc_method(acq)
    warnings.extend(gc_warnings)
    method["gcStatus"] = gc_status
    if gc:
        method["gc"] = gc

    if method.get("status") == "unsupported":
        directory = method.get("directory")
        if gc_status == "parsed":
            # GC 的方法文件本来就不是 BinPump/TCC/ALS 那套。说"方法参数读不到"会与
            # 同一份结果里的 ``summary.ionSource`` 并排时读起来自相矛盾。
            # 也**不点名**那个文件：读成功了就不该在 warnings 里出现它的名字。
            warnings.append(
                f"方法目录 {directory!r} 里没有 LC 模块 XML（BinPump/TCC/ALS）——"
                "GC 的方法参数在另一套文件里，离子源已经读到。"
            )
        else:
            warnings.append(
                f"方法目录 {directory!r} 里没有 BinPump/TCC/ALS 这类模块 XML，"
                "方法参数读不到（这一代或这一类方法文件不是这套）。"
            )

    provenance = method.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}
    if ms_status in ("parsed", "partial"):
        provenance["AcqMethod.xml"] = _file_fingerprint(acq / "AcqMethod.xml")
    provenance.update(gc_provenance)
    if provenance:
        method["provenance"] = provenance
    return method, warnings
