"""直接读取安捷伦 ``.d`` 目录自带的元数据，无需任何转换。

``.d`` 是一个目录，``AcqData`` 子目录里的几个 XML 就写明了这次采集的
规模与状态：

* ``MSTS.xml``：时间段划分、每个时间段的起止保留时间与扫描数。
* ``Contents.xml``：采集时间、采集状态、机型、总时长、软件版本。
* ``sample_info.xml``：样品名、进样位置、方法路径等（**全量字段**，不再只取白名单）。
* ``Devices.xml``：设备清单 —— 序列号、固件、驱动、型号（LC-MS 数据里还带 LC 设备）。
* ``sequence.xml``：进样体积、样品类型、瓶位、方法名。
* ``AcqData/<方法名>.m/``：方法参数（``BinPump_1.xml`` / ``TCC_1.xml`` / ``ALS_1.xml``），
  由 :mod:`ms_reader.method_metadata` 读——梯度、流速、柱温、进样参数都在这里。

先读元数据再转换有两个直接好处：转换前就能回答「这个文件有什么」，
转换后又能拿扫描数核对 msconvert 是否静默截断。

**不读任何 ``.bin``**：二进制格式没有公开的字节布局（``MSScan.xsd`` 只声明字段
顺序，不含偏移），按 `README` 的边界，逐谱信息留给转换后的 mzML。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

from .errors import MsError
from .method_metadata import read_method

# Contents.xml 里几个枚举字段的取值含义。
_ACQ_STATUS = {0: "init", 1: "acquiring", 2: "complete"}
_MEASUREMENT_TYPE = {0: "unknown", 1: "infusion", 2: "chromatographic"}
_SEPARATION_TECHNIQUE = {0: "unspecified", 1: "none", 2: "gc", 3: "lc", 4: "ce"}

#: ``sample_info.xml`` 里做 ``sample`` 固定键的字段名。
#:
#: 这些是**真实文件里的写法**。曾经的名单写成 ``Instrument Name`` / ``Operator``，
#: 而安捷伦写的是 ``InstrumentName`` / ``OperatorName`` —— 那三条永远匹配不上，
#: 所以机型与操作员一直静默丢失（测试用的 fake ``.d`` 恰好只写了另外两个名字）。
_INTERESTING_SAMPLE_FIELDS = (
    "Sample Name",
    "Sample ID",
    "Sample Position",
    "InstrumentName",
    "Method",
    "OperatorName",
    "Data File",
)


#: ``sample_info.xml`` 里"进样体积"的几种真实写法。真实文件写的是 ``Inj Vol (µl)``
#: （带微符号），而部分版本/区域写成 ``Inj Vol (ul)``；同一个量不能因为拼写漏掉。
_INJECTION_VOLUME_FIELDS = ("Inj Vol (µl)", "Inj Vol (ul)", "Injection Volume")


def _text(element: ET.Element | None) -> str | None:
    """取元素的文本并去掉首尾空白；空文本按缺失处理。"""

    if element is None or element.text is None:
        return None
    stripped = element.text.strip()
    return stripped or None


def _float_or_none(value: str | None) -> float | None:
    """把可能为 None 或非数值的文本转成 float。"""

    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _int_or_none(value: str | None) -> int | None:
    """把可能为 None 或非数值的文本转成 int。"""

    if value is None:
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def _number_or_text(value: str) -> float | str:
    """能转成数字就给数字（归一化键要能直接被计算/比较），否则原样保留。"""

    try:
        return float(value)
    except ValueError:
        return value


def _basename(value: str) -> str:
    """取文件名，``\\`` 与 ``/`` 都当分隔符（路径可能来自另一台机器）。"""

    return value.replace("\\", "/").rsplit("/", 1)[-1]


def _parse_xml(path: Path) -> ET.Element | None:
    """解析一个 XML；文件缺失或损坏时返回 None 而不是抛错。

    元数据只用于提示与校验，任何一个文件坏掉都不该让整个调查失败。
    """

    if not path.is_file():
        return None
    try:
        return ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None


def _read_time_segments(acq_data: Path) -> tuple[list[dict[str, object]], int | None]:
    """读取 ``MSTS.xml`` 的时间段列表与 ``IRMStatus``。"""

    root = _parse_xml(acq_data / "MSTS.xml")
    if root is None:
        return [], None

    segments: list[dict[str, object]] = []
    for element in root.iter("TimeSegment"):
        start = _float_or_none(_text(element.find("StartTime")))
        end = _float_or_none(_text(element.find("EndTime")))
        scans = _int_or_none(_text(element.find("NumOfScans")))
        if start is None and end is None and scans is None:
            continue
        segments.append(
            {
                "startMin": start,
                "endMin": end,
                "scans": scans,
                "fixedCycleLength": _int_or_none(
                    _text(element.find("FixedCycleLength"))
                ),
            }
        )
    return segments, _int_or_none(_text(root.find("IRMStatus")))


def _read_contents(acq_data: Path) -> dict[str, object]:
    """读取 ``Contents.xml`` 里采集层面的字段。

    ``hasTotalRunDuration`` 单列出来：``TotalRunDuration`` 只有 v4 文件写，
    v3 文件整条元素都不存在。区分"元素缺失"与"元素在但值读不出来"，
    才能给出准确的提示（前者是文件版本，后者才是解析问题）。
    """

    root = _parse_xml(acq_data / "Contents.xml")
    if root is None:
        return {}

    status_code = _int_or_none(_text(root.find("AcqStatus")))
    measurement_code = _int_or_none(_text(root.find("MeasurementType")))
    separation_code = _int_or_none(_text(root.find("SeparationTechnique")))
    locked_code = _int_or_none(_text(root.find("LockedMode")))
    medical_code = _int_or_none(_text(root.find("MedicalDevice")))
    duration_element = root.find("TotalRunDuration")

    return {
        "acquiredTime": _text(root.find("AcquiredTime")),
        "acqStatusCode": status_code,
        "acqStatus": _ACQ_STATUS.get(status_code, "unknown"),
        "instrument": _text(root.find("InstrumentName")),
        "runDurationS": _float_or_none(_text(duration_element)),
        "hasTotalRunDuration": duration_element is not None,
        "measurementType": _MEASUREMENT_TYPE.get(measurement_code, "unknown"),
        # 原始枚举值单独留着：`unknown` 既可能是"文件写了 0（Unknown）"，也可能是
        # "没有这个元素"，只有 code 能分开。
        "measurementTypeCode": measurement_code,
        "separationTechnique": _SEPARATION_TECHNIQUE.get(separation_code, "unknown"),
        "lockedMode": bool(locked_code),
        "medicalDevice": bool(medical_code),
        "softwareVersion": _text(root.find("AcqSoftwareVersion")),
    }


def _read_sample_fields(acq_data: Path) -> dict[str, str]:
    """读取 ``sample_info.xml`` 的**全部**非空字段。

    白名单只用来挑 ``sample`` 的固定键；整份字段表另存 ``sampleFields``，
    这样"没在白名单里"的信息不会静默消失（操作员、进样体积、样品类型都在里面）。
    """

    root = _parse_xml(acq_data / "sample_info.xml")
    if root is None:
        return {}

    fields: dict[str, str] = {}
    for field in root.iter("Field"):
        name = _text(field.find("Name"))
        value = _text(field.find("Value"))
        if name is None or value is None:
            continue
        fields[name] = value
    return fields


def _read_devices(acq_data: Path) -> list[dict[str, object]]:
    """读取 ``Devices.xml`` 的设备清单。

    ``role`` 只区分"质谱主机 / 其它"：本机三份真实数据都把质谱主机写成
    ``DeviceID="1"``，其余（QTOF 数据里的 ``BinPump``/``TCC``）标 ``auxiliary``。
    **不进一步猜**某台 auxiliary 是泵还是柱温箱——那是设备名，不是元数据字段。
    """

    root = _parse_xml(acq_data / "Devices.xml")
    if root is None:
        return []

    devices: list[dict[str, object]] = []
    for element in root.iter("Device"):
        device_id = element.get("DeviceID")
        item: dict[str, object] = {}
        for key, tag in (
            ("name", "Name"),
            ("model", "ModelNumber"),
            ("serial", "SerialNumber"),
            ("firmware", "FirmwareVersion"),
            ("driver", "DriverVersion"),
            ("type", "Type"),
        ):
            value = _text(element.find(tag))
            if value is not None:
                item[key] = value
        if not item:
            continue
        if device_id is not None:
            item["deviceId"] = device_id
            item["role"] = "ms" if device_id == "1" else "auxiliary"
        devices.append(item)
    return devices


def _read_sequence(acq_data: Path) -> tuple[dict[str, object], str]:
    """读取 ``sequence.xml``，并给出**序列状态**。

    状态必须显式给出：文件缺失与"解析出空字典"在调用方看来都是 ``{}``，
    而前者是正常缺失、后者说明文件在但读不出内容——两者不能混成一句"没有"。
    返回的状态是 ``absent`` / ``empty`` / ``parsed`` / ``unparsable``。
    """

    path = acq_data / "sequence.xml"
    if not path.is_file():
        return {}, "absent"
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return {}, "unparsable"
    element = root.find(".//Sequence")
    if element is None:
        return {}, "empty"

    result: dict[str, object] = {}
    for key, tag in (
        ("sampleName", "SampleName"),
        ("sampleType", "SampleType"),
        ("method", "AcqMethodFileName"),
        ("injectionVolume", "InjectorVolume"),
        ("vial", "Vial"),
        ("platePosition", "PlatePosition"),
        ("dilution", "Dilution"),
    ):
        value = _text(element.find(tag))
        if value is not None:
            result[key] = value
    return result, ("parsed" if result else "empty")


def _directory_size_mb(path: Path) -> float:
    """统计目录下所有文件的总大小（MB）。"""

    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return round(total / (1024 * 1024), 2)


def _iso_time(timestamp: float) -> str:
    """把 POSIX 时间戳转成本地时区的 ISO 字符串。"""

    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )


#: 方法里进样体积的来源标签（与 ``devices.xml`` / ``msaccess:metadata`` 同一套写法）。
_METHOD_INJECTION_SOURCE = "method.lc.autosampler"


def _method_injection_volume(method: dict[str, object] | None) -> float | None:
    """方法块里进样器的进样体积（``method.lc.autosampler.injectionVolumeUl``）。"""

    if not isinstance(method, dict):
        return None
    lc = method.get("lc")
    if not isinstance(lc, dict):
        return None
    sampler = lc.get("autosampler")
    if not isinstance(sampler, dict):
        return None
    value = sampler.get("injectionVolumeUl")
    return float(value) if isinstance(value, (int, float)) else None


def _build_acquisition(
    *,
    contents: dict[str, object],
    devices: list[dict[str, object]],
    sample_fields: dict[str, str],
    sequence: dict[str, object],
    method: dict[str, object] | None = None,
) -> dict[str, object]:
    """把旁挂 XML 的字段归并成一个 ``acquisition`` 块（缺的键不出现）。"""

    acquisition: dict[str, object] = {"source": "agilent-d", "vendor": "Agilent"}
    provenance: dict[str, str] = {}

    primary = next((item for item in devices if item.get("role") == "ms"), None)
    if primary is None and len(devices) == 1:
        primary = devices[0]

    model = (primary or {}).get("name") or contents.get("instrument")
    if model:
        acquisition["instrumentModel"] = model
        provenance["instrumentModel"] = (
            "devices.xml" if (primary or {}).get("name") else "contents.xml"
        )

    if primary:
        for field, key in (
            ("instrumentSerial", "serial"),
            ("firmware", "firmware"),
        ):
            value = primary.get(key)
            if value:
                acquisition[field] = value
                provenance[field] = "devices.xml"

    if devices:
        acquisition["devices"] = devices
        provenance["devices"] = "devices.xml"

    software = contents.get("softwareVersion")
    if software:
        acquisition["software"] = [{"name": str(software)}]
        provenance["software"] = "contents.xml"

    acquired = contents.get("acquiredTime")
    if acquired:
        acquisition["acquiredAt"] = acquired
        provenance["acquiredAt"] = "contents.xml"

    sample: dict[str, object] = {}
    sample_source = "sample_info.xml"
    name = sample_fields.get("Sample Name")
    if not name and sequence.get("sampleName"):
        name = str(sequence["sampleName"])
        sample_source = "sequence.xml"
    if name:
        sample["name"] = name
    if sample_fields.get("Sample Position"):
        sample["position"] = sample_fields["Sample Position"]
    if sample_fields.get("OperatorName"):
        sample["operator"] = sample_fields["OperatorName"]
    if sequence.get("injectionVolume"):
        sample["injectionVolume"] = sequence["injectionVolume"]
    if sequence.get("sampleType"):
        sample["sampleType"] = sequence["sampleType"]

    # -- 归一化键：供应商标的字段名随语言/版本变，这里固定成英文键 + 单位 ----------
    # 进样体积有三个可能的来源：序列、样品信息、方法（自动进样器的设置）。三者
    # 都可能缺、也都可能互相不一致；**不挑一个装作没看见**，不一致时把三源都报出来。
    injection_sources: dict[str, float | str] = {}
    if sequence.get("injectionVolume"):
        injection_sources["sequence.xml"] = _number_or_text(
            str(sequence["injectionVolume"])
        )
    for field in _INJECTION_VOLUME_FIELDS:
        if sample_fields.get(field):
            injection_sources["sample_info.xml"] = _number_or_text(
                sample_fields[field]
            )
            break
    method_injection = _method_injection_volume(method)
    if method_injection is not None:
        injection_sources[_METHOD_INJECTION_SOURCE] = method_injection

    for source in ("sequence.xml", "sample_info.xml", _METHOD_INJECTION_SOURCE):
        if source in injection_sources:
            sample["injectionVolumeUl"] = injection_sources[source]
            provenance["sample.injectionVolumeUl"] = source
            break
    distinct = {str(value) for value in injection_sources.values()}
    if len(distinct) > 1:
        sample["injectionVolumeConflict"] = injection_sources

    dilution = sequence.get("dilution") or sample_fields.get("Dilution")
    if dilution:
        sample["dilution"] = _number_or_text(str(dilution))
        provenance["sample.dilution"] = (
            "sequence.xml" if sequence.get("dilution") else "sample_info.xml"
        )

    sample_type = sequence.get("sampleType") or sample_fields.get("Sample Type")
    if sample_type:
        sample["sampleType"] = sample_type
        provenance["sample.sampleType"] = (
            "sequence.xml" if sequence.get("sampleType") else "sample_info.xml"
        )

    # 方法名与数据文件名只留**文件名**：完整路径属于内部信息，要留也由调用方显式要。
    if sample_fields.get("Method"):
        sample["methodName"] = _basename(sample_fields["Method"])
        provenance["sample.methodName"] = "sample_info.xml"
    if sample_fields.get("Data File"):
        sample["dataFileName"] = _basename(sample_fields["Data File"])
        provenance["sample.dataFileName"] = "sample_info.xml"
    if sample:
        acquisition["sample"] = sample
        provenance["sample"] = sample_source

    if provenance:
        acquisition["provenance"] = provenance
    return acquisition


def read_d_metadata(d_directory: str | Path) -> dict[str, object]:
    """读取一个安捷伦 ``.d`` 目录的元数据。

    :param d_directory: ``.d`` 目录路径。
    :returns: 可直接 JSON 序列化的元数据字典。原有平铺键（``scans`` / ``instrument`` /
        ``sample`` …）保持不动，另加 ``acquisition`` 与 ``sampleFields``。
    :raises MsError: 路径不存在、不是目录，或缺少 ``AcqData``。
    """

    path = Path(d_directory)
    if not path.exists():
        raise MsError("PATH_NOT_FOUND", f"找不到路径：{path}")
    if not path.is_dir():
        raise MsError(
            "NOT_A_D_DIRECTORY",
            f"{path} 不是目录；安捷伦原始数据应为以 .d 结尾的文件夹。",
        )

    acq_data = path / "AcqData"
    if not acq_data.is_dir():
        raise MsError(
            "NOT_AGILENT_D",
            f"{path} 下没有 AcqData 子目录，看起来不是安捷伦 .d 原始数据。",
        )

    warnings: list[str] = []
    segments, irm_status = _read_time_segments(acq_data)
    contents = _read_contents(acq_data)
    sample_fields = _read_sample_fields(acq_data)
    devices = _read_devices(acq_data)
    sequence, sequence_status = _read_sequence(acq_data)
    method, method_warnings = read_method(acq_data)
    warnings.extend(method_warnings)

    if not segments:
        warnings.append("MSTS.xml 缺失或不可解析，无法从文件本身获得扫描数。")
    if not contents:
        warnings.append("Contents.xml 缺失或不可解析，采集状态未知。")
    if sequence_status == "unparsable":
        warnings.append(
            "sequence.xml 存在但无法解析：进样体积/样品类型只能退回 sample_info.xml。"
        )
    elif sequence_status == "empty":
        warnings.append(
            "sequence.xml 里没有可用的 Sequence 记录：进样上下文退回 sample_info.xml。"
        )
    if contents and contents.get("measurementType") == "unknown":
        # `unknown` 有两种来源，必须分开说：文件自己写的 0，还是根本没有这个元素。
        if contents.get("measurementTypeCode") == 0:
            warnings.append(
                "Contents.xml 的 MeasurementType 写的是 0：按 Agilent 的枚举这就是 "
                "Unknown，是文件自报的，不是没读到。"
            )
        elif contents.get("measurementTypeCode") is None:
            warnings.append("Contents.xml 里没有 MeasurementType 元素，采集类型未知。")
    if contents and not contents.get("hasTotalRunDuration"):
        # v3 文件没有这个元素。**不拿 RT 跨度顶替**：那是扫描覆盖范围，不是采集时长。
        warnings.append(
            "本文件的 Contents.xml 是 v3 格式，没有 TotalRunDuration 元素，"
            "因此不给 runDurationS；保留时间跨度（rtStartMin..rtEndMin）不是采集时长。"
        )

    total_scans = None
    if segments:
        scan_values = [segment["scans"] for segment in segments]
        if all(isinstance(value, int) for value in scan_values):
            total_scans = int(sum(scan_values))  # type: ignore[arg-type]

    start_times = [
        segment["startMin"] for segment in segments if segment["startMin"] is not None
    ]
    end_times = [
        segment["endMin"] for segment in segments if segment["endMin"] is not None
    ]

    acq_status = str(contents.get("acqStatus", "unknown"))
    if acq_status == "acquiring":
        warnings.append("采集状态为 acquiring：文件可能仍在写入，转换结果可能不完整。")
    elif acq_status == "init":
        warnings.append("采集状态为 init：该数据可能没有正常开始采集。")

    has_profile = (acq_data / "MSProfile.bin").is_file()
    has_peak = (acq_data / "MSPeak.bin").is_file()
    if not has_profile and not has_peak:
        warnings.append("AcqData 下既没有 MSProfile.bin 也没有 MSPeak.bin，可能不是质谱数据。")

    try:
        last_write = max(
            (item.stat().st_mtime for item in acq_data.iterdir() if item.is_file()),
            default=None,
        )
    except OSError:
        last_write = None

    sample = {
        name: sample_fields[name]
        for name in _INTERESTING_SAMPLE_FIELDS
        if name in sample_fields
    }

    return {
        "kind": "agilent-d",
        "path": str(path.resolve()),
        "name": path.name,
        "scans": total_scans,
        "rtStartMin": min(start_times) if start_times else None,
        "rtEndMin": max(end_times) if end_times else None,
        "timeSegments": segments,
        "runDurationS": contents.get("runDurationS"),
        "acqStatus": acq_status,
        "instrument": contents.get("instrument"),
        "softwareVersion": contents.get("softwareVersion"),
        "acquiredTime": contents.get("acquiredTime"),
        "measurementType": contents.get("measurementType"),
        "measurementTypeCode": contents.get("measurementTypeCode"),
        "separationTechnique": contents.get("separationTechnique"),
        "lockedMode": contents.get("lockedMode"),
        "medicalDevice": contents.get("medicalDevice"),
        "irmStatus": irm_status,
        "sample": sample,
        "sampleFields": sample_fields,
        # 设备清单只放在 ``acquisition`` 里：``ms_probe`` 的 ``metadataDepth=summary``
        # 会把 ``acquisition.devices`` 换成计数，顶层再留一份完整清单会让"摘要"名不副实。
        "sequence": sequence,
        # 显式状态：`{}` 本身分不清"没有这个文件"与"文件在但读不出"。
        "sequenceStatus": sequence_status,
        # 方法参数（LC 泵/柱温箱/进样器）。方法文件不在 ``sourceFiles`` 里，
        # 所以身份（哈希）由这里自己记；读不到时只有 ``status``。
        "method": method,
        "acquisition": _build_acquisition(
            contents=contents,
            devices=devices,
            sample_fields=sample_fields,
            sequence=sequence,
            method=method,
        ),
        "hasProfileData": has_profile,
        "hasPeakData": has_peak,
        "sizeMb": _directory_size_mb(path),
        "lastWriteTime": _iso_time(last_write) if last_write else None,
        "warnings": warnings,
    }
