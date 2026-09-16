"""直接读取安捷伦 ``.d`` 目录自带的元数据，无需任何转换。

``.d`` 是一个目录，``AcqData`` 子目录里的几个 XML 就写明了这次采集的
规模与状态：

* ``MSTS.xml``：时间段划分、每个时间段的起止保留时间与扫描数。
* ``Contents.xml``：采集时间、采集状态、机型、总时长、软件版本。
* ``sample_info.xml``：样品名、进样位置、方法路径等。

先读元数据再转换有两个直接好处：转换前就能回答「这个文件有什么」，
转换后又能拿扫描数核对 msconvert 是否静默截断。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

from .errors import MsError

# Contents.xml 里几个枚举字段的取值含义。
_ACQ_STATUS = {0: "init", 1: "acquiring", 2: "complete"}
_MEASUREMENT_TYPE = {0: "unknown", 1: "infusion", 2: "chromatographic"}
_SEPARATION_TECHNIQUE = {0: "unspecified", 1: "none", 2: "gc", 3: "lc", 4: "ce"}

# sample_info.xml 里我们关心的字段名（中文名一并覆盖，便于不同版本）。
_INTERESTING_SAMPLE_FIELDS = (
    "Sample Name",
    "Sample ID",
    "Sample Position",
    "Instrument Name",
    "Method",
    "Acquisition Method",
    "Operator",
    "Data File",
)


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


def _read_time_segments(acq_data: Path) -> list[dict[str, object]]:
    """读取 ``MSTS.xml`` 的时间段列表。"""

    root = _parse_xml(acq_data / "MSTS.xml")
    if root is None:
        return []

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
    return segments


def _read_contents(acq_data: Path) -> dict[str, object]:
    """读取 ``Contents.xml`` 里采集层面的字段。"""

    root = _parse_xml(acq_data / "Contents.xml")
    if root is None:
        return {}

    status_code = _int_or_none(_text(root.find("AcqStatus")))
    measurement_code = _int_or_none(_text(root.find("MeasurementType")))
    separation_code = _int_or_none(_text(root.find("SeparationTechnique")))
    locked_code = _int_or_none(_text(root.find("LockedMode")))

    return {
        "acquiredTime": _text(root.find("AcquiredTime")),
        "acqStatusCode": status_code,
        "acqStatus": _ACQ_STATUS.get(status_code, "unknown"),
        "instrument": _text(root.find("InstrumentName")),
        "runDurationS": _float_or_none(_text(root.find("TotalRunDuration"))),
        "measurementType": _MEASUREMENT_TYPE.get(measurement_code, "unknown"),
        "separationTechnique": _SEPARATION_TECHNIQUE.get(separation_code, "unknown"),
        "lockedMode": bool(locked_code),
        "softwareVersion": _text(root.find("AcqSoftwareVersion")),
    }


def _read_sample_info(acq_data: Path) -> dict[str, str]:
    """读取 ``sample_info.xml`` 中我们关心的命名字段。"""

    root = _parse_xml(acq_data / "sample_info.xml")
    if root is None:
        return {}

    fields: dict[str, str] = {}
    for field in root.iter("Field"):
        name = _text(field.find("Name"))
        value = _text(field.find("Value"))
        if name is None or value is None:
            continue
        if name in _INTERESTING_SAMPLE_FIELDS:
            fields[name] = value
    return fields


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


def read_d_metadata(d_directory: str | Path) -> dict[str, object]:
    """读取一个安捷伦 ``.d`` 目录的元数据。

    :param d_directory: ``.d`` 目录路径。
    :returns: 可直接 JSON 序列化的元数据字典。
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
    segments = _read_time_segments(acq_data)
    contents = _read_contents(acq_data)
    sample_fields = _read_sample_info(acq_data)

    if not segments:
        warnings.append("MSTS.xml 缺失或不可解析，无法从文件本身获得扫描数。")
    if not contents:
        warnings.append("Contents.xml 缺失或不可解析，采集状态未知。")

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
        "separationTechnique": contents.get("separationTechnique"),
        "sample": sample_fields,
        "hasProfileData": has_profile,
        "hasPeakData": has_peak,
        "sizeMb": _directory_size_mb(path),
        "lastWriteTime": _iso_time(last_write) if last_write else None,
        "warnings": warnings,
    }
