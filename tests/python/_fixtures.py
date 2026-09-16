"""构造测试用的假安捷伦 ``.d`` 目录，让元数据相关的测试不依赖真实数据。"""

from __future__ import annotations

from pathlib import Path

_MSTS = """<?xml version="1.0" encoding="utf-8"?>
<TimeSegments>
    <Version>3</Version>
    <TimeSegment TimeSegmentID="1">
        <!--start time in minutes-->
        <StartTime>{start}</StartTime>
        <EndTime>{end}</EndTime>
        <NumOfScans>{scans}</NumOfScans>
        <FixedCycleLength>0</FixedCycleLength>
    </TimeSegment>
    <IRMStatus>0</IRMStatus>
</TimeSegments>
"""

_CONTENTS = """<?xml version="1.0" encoding="UTF-8"?>
<Contents>
  <Version>4</Version>
  <AcquiredTime>2000-01-01T00:00:00.4962379+08:00</AcquiredTime>
  <AcqStatus>{status}</AcqStatus>
  <InstrumentName>{instrument}</InstrumentName>
  <LockedMode>0</LockedMode>
  <MeasurementType>2</MeasurementType>
  <SeparationTechnique>3</SeparationTechnique>
  <TotalRunDuration>{duration}</TotalRunDuration>
  <AcqSoftwareVersion>6200 series TOF/6500 series Q-TOF (11.0.221.1)</AcqSoftwareVersion>
</Contents>
"""

_SAMPLE_INFO = """<?xml version="1.0"?>
<SampleInfo>
  <Version>1.0</Version>
  <Field>
    <Name>Sample Name</Name>
    <Value>{sample}</Value>
    <DataType>8</DataType>
  </Field>
  <Field>
    <Name>Sample Position</Name>
    <Value>P2-A3</Value>
    <DataType>8</DataType>
  </Field>
  <Field>
    <Name>Ignored Field</Name>
    <Value>not collected</Value>
    <DataType>8</DataType>
  </Field>
</SampleInfo>
"""


def make_fake_d(
    root: Path,
    *,
    name: str = "fake sample.d",
    scans: int = 3,
    start: float = 0.0462666666666667,
    end: float = 1.4885,
    acq_status: int = 2,
    duration: float = 129.73,
    instrument: str = "QTOF",
    sample: str = "Sample3",
    with_profile: bool = True,
    with_peak: bool = True,
    with_msts: bool = True,
    with_contents: bool = True,
    with_sample_info: bool = True,
    msts_body: str | None = None,
) -> Path:
    """生成一个最小的安捷伦 ``.d`` 目录。

    :param root: 父目录。
    :param name: ``.d`` 目录名。
    :param scans: ``MSTS.xml`` 里声明的扫描数。
    :param start: 起始保留时间（分钟）。
    :param end: 结束保留时间（分钟）。
    :param acq_status: ``Contents.xml`` 的采集状态码（0/1/2）。
    :param duration: 总时长（秒）。
    :param instrument: 仪器名。
    :param sample: 样品名。
    :param with_profile: 是否生成 ``MSProfile.bin``。
    :param with_peak: 是否生成 ``MSPeak.bin``。
    :param with_msts: 是否生成 ``MSTS.xml``。
    :param with_contents: 是否生成 ``Contents.xml``。
    :param with_sample_info: 是否生成 ``sample_info.xml``。
    :param msts_body: 直接指定 ``MSTS.xml`` 内容（用于构造损坏的 XML）。
    :returns: 生成的 ``.d`` 目录路径。
    """

    d_dir = root / name
    acq = d_dir / "AcqData"
    acq.mkdir(parents=True, exist_ok=True)

    if with_msts:
        body = msts_body if msts_body is not None else _MSTS.format(
            start=start, end=end, scans=scans
        )
        (acq / "MSTS.xml").write_text(body, encoding="utf-8")
    if with_contents:
        (acq / "Contents.xml").write_text(
            _CONTENTS.format(status=acq_status, instrument=instrument, duration=duration),
            encoding="utf-8",
        )
    if with_sample_info:
        (acq / "sample_info.xml").write_text(
            _SAMPLE_INFO.format(sample=sample), encoding="utf-8"
        )
    if with_profile:
        (acq / "MSProfile.bin").write_bytes(b"\x00" * 1024)
    if with_peak:
        (acq / "MSPeak.bin").write_bytes(b"\x00" * 512)
    return d_dir
