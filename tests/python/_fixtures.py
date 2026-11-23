"""构造测试用的假数据：安捷伦 ``.d`` 目录，以及真实写出的小 mzML。

mzML 这一份是**真的写到磁盘上**、真的由 pymzML 解析的——因为这次要测的形状
（没有 ``spectrumList``、只有 ``chromatogramList``）用 mock 根本造不出来：它不是
"某个函数返回什么"，而是"文件里有哪些 XML 元素"。
"""

from __future__ import annotations

import base64
from html import escape
from pathlib import Path
import zlib
from typing import Sequence

import numpy as np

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
  <AcquiredTime>2000-01-01T00:00:00.0000000+00:00</AcquiredTime>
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
    <Value>P1-A1</Value>
    <DataType>8</DataType>
  </Field>
  <Field>
    <Name>Ignored Field</Name>
    <Value>not collected</Value>
    <DataType>8</DataType>
  </Field>
</SampleInfo>
"""


#: 方法目录里的三个模块文件。形状照真实 ``BinPump_1.xml`` / ``TCC_1.xml`` / ``ALS_1.xml``：
#: 都带一段转义后的 ``ConfigurationXml``（真实文件里那里有序列号与内网 IP），用来钉住
#: "只按白名单取值、不整块回传"这条边界。
_METHOD_PUMP = """<?xml version="1.0" encoding="utf-8"?>
<PumpMethod xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" ModuleType="G7112B">
  <ConfigurationXml>&lt;PumpConfig&gt;&lt;SerialNumber&gt;SN0000000&lt;/SerialNumber&gt;&lt;IPAddress&gt;10.0.0.1&lt;/IPAddress&gt;&lt;PressureUnit&gt;Unit_Bar&lt;/PressureUnit&gt;&lt;/PumpConfig&gt;</ConfigurationXml>
  <Timetable>
    <TimetableEntry xsi:type="ChangeSolventCompositionType">
      <Time>1</Time><PercentA>85</PercentA><PercentB>15</PercentB><PercentC>0</PercentC><PercentD>0</PercentD>
    </TimetableEntry>
    <TimetableEntry xsi:type="ChangeSolventCompositionType">
      <Time>9</Time><PercentA>10</PercentA><PercentB>90</PercentB><PercentC>0</PercentC><PercentD>0</PercentD>
    </TimetableEntry>
  </Timetable>
  <StopTime><StopTimeMode>StopTime_Set</StopTimeMode><StopTimeValue>13</StopTimeValue></StopTime>
  <PostTime><PostTimeMode>PostTime_Off</PostTimeMode></PostTime>
  <Flow>0.4</Flow>
  <SolventComposition>
    <SolventElement>
      <Channel>Channel_A</Channel>
      <Channel1SolventType><SolventName>H2O</SolventName></Channel1SolventType>
      <SelectedSolventChannel>Channel1</SelectedSolventChannel>
      <Percentage>85</Percentage>
    </SolventElement>
    <SolventElement>
      <Channel>Channel_B</Channel>
      <Channel1SolventType><SolventName>MeOH</SolventName></Channel1SolventType>
      <SelectedSolventChannel>Channel1</SelectedSolventChannel>
      <Percentage>15</Percentage>
    </SolventElement>
  </SolventComposition>
  <LowPressureLimit>0</LowPressureLimit>
  <HighPressureLimit>600</HighPressureLimit>
  <MaximumFlowRamp>100</MaximumFlowRamp>
</PumpMethod>
"""

_METHOD_COLUMN = """<?xml version="1.0" encoding="utf-8"?>
<ColumnCompMethod ModuleType="G7116A">
  <LeftTemperatureControl>
    <TemperatureControlMode>TemperatureSet</TemperatureControlMode>
    <Temperature>30</Temperature>
    <NotReadyLimit><EquilibrationTime>0</EquilibrationTime></NotReadyLimit>
  </LeftTemperatureControl>
  <RightTemperatureControl>
    <TemperatureControlMode>TemperatureSet</TemperatureControlMode>
    <Temperature>30</Temperature>
    <NotReadyLimit><EquilibrationTime>0</EquilibrationTime></NotReadyLimit>
  </RightTemperatureControl>
  <EnforceColumnInformation><ColumnType /></EnforceColumnInformation>
</ColumnCompMethod>
"""

_METHOD_ALS = """<?xml version="1.0" encoding="utf-8"?>
<VialSamplerMethod ModuleType="G7129A">
  <ConfigurationXml>&lt;VialSamplerConfig&gt;&lt;SerialNumber&gt;SN0000001&lt;/SerialNumber&gt;&lt;IPAddress&gt;10.0.0.2&lt;/IPAddress&gt;&lt;Syringe&gt;&lt;InjectionVolume&gt;100&lt;/InjectionVolume&gt;&lt;/Syringe&gt;&lt;LoopCapillary&gt;&lt;InjectionVolume&gt;100&lt;/InjectionVolume&gt;&lt;/LoopCapillary&gt;&lt;/VialSamplerConfig&gt;</ConfigurationXml>
  <Auxiliary><DrawSpeed>200</DrawSpeed><EjectSpeed>400</EjectSpeed><WaitTimeAfterDraw>1.2</WaitTimeAfterDraw></Auxiliary>
  <Injection>
    <InjectionMode>VialSamplerInjectionModeEnum_NeedleWash</InjectionMode>
    <InjectionVolume>2</InjectionVolume>
    <NeedleWash><NeedleWashLocation>VialSamplerNeedleWashLocationEnum_FlushPort</NeedleWashLocation><WashTime>3</WashTime></NeedleWash>
  </Injection>
</VialSamplerMethod>
"""


#: ``AcqMethod.xml`` 里 ``SCICDevicesXml`` 的扫描段参数（一棵 ``SectionInfo`` 树）。
#: 形状照真实 QTOF 单模式方法：一个时间段的扫描段 + 一个 ``Acquisition Mode MS1``。
SCIC_MS1 = """<NewDataSet xmlns="http://tempuri.org/SCICDevices.xsd">
  <SectionInfo><Name>QTOF</Name><ID>QTOF_1</ID><Value></Value><ParentID></ParentID><ParentName></ParentName></SectionInfo>
  <SectionInfo><Name>Time Segments</Name><ID>TimeSegment</ID><Value></Value><ParentID>QTOF_1</ParentID><ParentName>QTOF</ParentName></SectionInfo>
  <SectionInfo><Name>Ion Mode</Name><ID>IonMode</ID><Value>Dual AJS ESI</Value><ParentID>TimeSegment</ParentID><ParentName>Time Segments</ParentName></SectionInfo>
  <SectionInfo><Name>Chromatograms</Name><ID>ChromatogramsTable</ID><Value></Value><ParentID>QTOF_1</ParentID><ParentName>QTOF</ParentName></SectionInfo>
  <SectionInfo><Name>Expt. Type</Name><ID>ExperimentType</ID><Value>MS</Value><ParentID>ChromatogramsTable</ParentID><ParentName>Chromatograms</ParentName></SectionInfo>
  <SectionInfo><Name>MS Abs. threshold</Name><ID>MS1CentroidDataAbsThreshold</ID><Value>200</Value><ParentID></ParentID><ParentName></ParentName></SectionInfo>
  <SectionInfo><Name>MS Rel. threshold(%)</Name><ID>MS1CentroidDataRELThreshold</ID><Value>0.010</Value><ParentID></ParentID><ParentName></ParentName></SectionInfo>
  <SectionInfo><Name>MS/MS Abs. threshold</Name><ID>MS2CentroidDataAbsThreshold</ID><Value>5</Value><ParentID></ParentID><ParentName></ParentName></SectionInfo>
  <SectionInfo><Name>MS/MS Rel. threshold(%)</Name><ID>MS2CentroidDataRELThreshold</ID><Value>0.010</Value><ParentID></ParentID><ParentName></ParentName></SectionInfo>
  <SectionInfo><Name>Time Segment 1</Name><ID>RepeaterTimeSegment_1</ID><Value></Value><ParentID>QTOF_1</ParentID><ParentName>QTOF</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Scan Segments</Name><ID>ScanSegment_1</ID><Value></Value><ParentID>RepeaterTimeSegment_1</ParentID><ParentName>Time Segment 1</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Scan Seg #</Name><ID>Index</ID><Value>1</Value><ParentID>ScanSegment_1</ParentID><ParentName>Scan Segments</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Ion Polarity</Name><ID>ionPolarity</ID><Value>Positive</Value><ParentID>ScanSegment_1</ParentID><ParentName>Scan Segments</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Collision Energy</Name><ID>CollisionEnergy</ID><Value>0</Value><ParentID>ScanSegment_1</ParentID><ParentName>Scan Segments</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Instrument Parameters</Name><ID>TimeSourceParameter_1</ID><Value></Value><ParentID>RepeaterTimeSegment_1</ParentID><ParentName>Time Segment 1</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Parameter</Name><ID>Id</ID><Value>Gas Temp (°C)</Value><ParentID>TimeSourceParameter_1</ParentID><ParentName>Instrument Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Value</Name><ID>Value</ID><Value>320</Value><ParentID>TimeSourceParameter_1</ParentID><ParentName>Instrument Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Parameter</Name><ID>Id</ID><Value>Gas Flow (l/min)</Value><ParentID>TimeSourceParameter_1</ParentID><ParentName>Instrument Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Value</Name><ID>Value</ID><Value>8</Value><ParentID>TimeSourceParameter_1</ParentID><ParentName>Instrument Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Scan Source Parameters</Name><ID>TS_1_ScanSourceParameter_1</ID><Value></Value><ParentID>RepeaterTimeSegment_1</ParentID><ParentName>Time Segment 1</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Parameter</Name><ID>Id</ID><Value>VCap</Value><ParentID>TS_1_ScanSourceParameter_1</ParentID><ParentName>Scan Source Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Value</Name><ID>Value</ID><Value>4000</Value><ParentID>TS_1_ScanSourceParameter_1</ParentID><ParentName>Scan Source Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Parameter</Name><ID>Id</ID><Value>Nozzle Voltage (V)</Value><ParentID>TS_1_ScanSourceParameter_1</ParentID><ParentName>Scan Source Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Value</Name><ID>Value</ID><Value>1000</Value><ParentID>TS_1_ScanSourceParameter_1</ParentID><ParentName>Scan Source Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Parameter</Name><ID>Id</ID><Value>Fragmentor</Value><ParentID>TS_1_ScanSourceParameter_1</ParentID><ParentName>Scan Source Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Value</Name><ID>Value</ID><Value>175</Value><ParentID>TS_1_ScanSourceParameter_1</ParentID><ParentName>Scan Source Parameters</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Acquisition Mode MS1</Name><ID>TS_1_AcqMS1</ID><Value></Value><ParentID>RepeaterTimeSegment_1</ParentID><ParentName>Time Segment 1</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Min Range (m/z)</Name><ID>MinRange</ID><Value>100</Value><ParentID>TS_1_AcqMS1</ParentID><ParentName>Acquisition Mode MS1</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Max Range (m/z)</Name><ID>MaxRange</ID><Value>1000</Value><ParentID>TS_1_AcqMS1</ParentID><ParentName>Acquisition Mode MS1</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
  <SectionInfo><Name>Scan Rate (spectra/sec)</Name><ID>ScanRate</ID><Value>1.00</Value><ParentID>TS_1_AcqMS1</ParentID><ParentName>Acquisition Mode MS1</ParentName><RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>
</NewDataSet>"""

#: AutoMS2 的形状：一个模式里同时有 MS 与 MS/MS 的范围，碰撞能是**固定值**。
SCIC_AUTO_MS2 = SCIC_MS1.replace(
    "<Name>Acquisition Mode MS1</Name><ID>TS_1_AcqMS1</ID>",
    "<Name>Acquisition Mode AutoMS2</Name><ID>TS_1_AcqAutoMS2</ID>",
).replace(
    "<ParentID>TS_1_AcqMS1</ParentID>", "<ParentID>TS_1_AcqAutoMS2</ParentID>"
).replace(
    # 真实的 AutoMS2 扫描段**没有** Collision Energy 那一行：碰撞能在 MS/MS 侧（固定值）。
    "<SectionInfo><Name>Collision Energy</Name><ID>CollisionEnergy</ID><Value>0</Value>"
    "<ParentID>ScanSegment_1</ParentID><ParentName>Scan Segments</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>",
    "",
).replace(
    "<ID>MinRange</ID>", "<ID>MS1MinRange</ID>"
).replace(
    "<ID>MaxRange</ID>", "<ID>MS1MaxRange</ID>"
).replace(
    "<ID>ScanRate</ID>", "<ID>MS1ScanRate</ID>"
).replace(
    "</NewDataSet>",
    "  <SectionInfo><Name>MS/MS Min Range (m/z)</Name><ID>MS2MinRange</ID><Value>20</Value>"
    "<ParentID>TS_1_AcqAutoMS2</ParentID><ParentName>Acquisition Mode AutoMS2</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>MS/MS Max Range (m/z)</Name><ID>MS2MaxRange</ID><Value>150</Value>"
    "<ParentID>TS_1_AcqAutoMS2</ParentID><ParentName>Acquisition Mode AutoMS2</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>MS/MS Scan Rate</Name><ID>MS2ScanRate</ID><Value>4.00</Value>"
    "<ParentID>TS_1_AcqAutoMS2</ParentID><ParentName>Acquisition Mode AutoMS2</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>Isolation Width MS/MS</Name><ID>IsolationWidthMS2</ID><Value>Narrow</Value>"
    "<ParentID>TS_1_AcqAutoMS2</ParentID><ParentName>Acquisition Mode AutoMS2</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>Use Fixed Collision Energies</Name><ID>CEFixed</ID><Value>10.00</Value>"
    "<ParentID>TS_1_AcqAutoMS2</ParentID><ParentName>Acquisition Mode AutoMS2</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>Precursor Selection</Name><ID>PrecursorSelection</ID><Value></Value>"
    "<ParentID>TS_1_AcqAutoMS2</ParentID><ParentName>Acquisition Mode AutoMS2</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>Max Precursors Per Cycle</Name><ID>MaxPrecursorPerCycle</ID><Value>3</Value>"
    "<ParentID>PrecursorSelection</ParentID><ParentName>Precursor Selection</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>Threshold (Abs)</Name><ID>PrecursorThresholdAbs</ID><Value>1000</Value>"
    "<ParentID>PrecursorSelection</ParentID><ParentName>Precursor Selection</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>Threshold (Rel)(%)</Name><ID>PrecursorThresholdRel</ID><Value>0.010</Value>"
    "<ParentID>PrecursorSelection</ParentID><ParentName>Precursor Selection</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "  <SectionInfo><Name>Mass error tolerance</Name><ID>MassErrorTol</ID><Value>20</Value>"
    "<ParentID>PrecursorSelection</ParentID><ParentName>Precursor Selection</ParentName>"
    "<RepeaterId2>RepeaterTimeSegment_1</RepeaterId2></SectionInfo>\n"
    "</NewDataSet>",
)

#: ``AcqMethod.xml`` 的外壳。``SCICDevicesXml`` 这一段在真实文件里是**转义后的 XML**，
#: 所以这里也用 ``escape`` 写进去，让解析器走与真实文件相同的路径。
_ACQMETHOD = """<?xml version="1.0" encoding="utf-8"?>
<DataFileMethodReport xmlns="http://tempuri.org/DataFileReport.xsd">
  <MethodReport>
    <Version>{version}</Version>
    <MethodName>{method_name}</MethodName>
    <MethodPath>C:\\data\\methods\\{method_name} (Version: NA)</MethodPath>
    <RCDevicesXml>&lt;DSRdlReport /&gt;</RCDevicesXml>
    <SCICDevicesXml>{scic}</SCICDevicesXml>
    <Operator>{operator}</Operator>
    <EstRunTime>{run_time}</EstRunTime>
    <CreatedBy>{operator}</CreatedBy>
    <LastModifiedBy>{operator}</LastModifiedBy>
    <CreationDate>2000-01-01 00:00:00+00:00</CreationDate>
    <LastModificationDate>2000-01-02 00:00:00+00:00</LastModificationDate>
  </MethodReport>
</DataFileMethodReport>
"""


def acqmethod_xml(
    scic: str = SCIC_MS1,
    *,
    method_name: str = "test method.m",
    version: str = "5.0",
    run_time: str = "13.00",
    operator: str = "user",
) -> str:
    """拼一份 ``AcqMethod.xml``；``scic`` 是**未转义**的内嵌文档。"""

    return _ACQMETHOD.format(
        scic=escape(scic),
        method_name=escape(method_name),
        version=version,
        run_time=run_time,
        operator=escape(operator),
    )


#: GC 的机器可读方法（``MSAcqMethod``）。真实文件里还有 ``stopTime`` / ``solventDelay``
#: 与柱箱区段——这里**故意留着**，用来钉住"不把这些塞进 ``method.gc``"。
_GC_METHOD = """<?xml version="1.0"?>
<MSAcqMethod xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <msInstrument>QQQ</msInstrument>
  <ionSource>EI</ionSource>
  <tuneFile>atunes.eiex.jtune.xml</tuneFile>
  <stopMode>ByChromatographTime</stopMode>
  <stopTime>1</stopTime>
  <solventDelay>2</solventDelay>
</MSAcqMethod>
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
    sample: str = "sample",
    with_profile: bool = True,
    with_peak: bool = True,
    with_msts: bool = True,
    with_contents: bool = True,
    with_sample_info: bool = True,
    with_method: bool = True,
    method_name: str = "test method.m",
    with_acqmethod: bool = True,
    acqmethod_body: str | None = None,
    with_gc_method: bool = False,
    gc_method_body: str | None = None,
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
    :param with_method: 是否生成方法目录（``AcqData/<方法名>.m/`` 与三个模块 XML）。
    :param method_name: 方法目录名；真实文件里它等于方法名（含空格、大小写不一）。
    :param with_acqmethod: 是否生成 ``AcqData/AcqMethod.xml``（方法报告）。
    :param acqmethod_body: 直接指定 ``AcqMethod.xml`` 内容（用于构造损坏/异形的方法报告）。
    :param with_gc_method: 是否生成 GC 的 ``qqqacqmethod.xml``（放在方法目录里）。
    :param gc_method_body: 直接指定 ``qqqacqmethod.xml`` 内容。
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
    if with_method:
        method_dir = acq / method_name
        method_dir.mkdir(parents=True, exist_ok=True)
        (method_dir / "BinPump_1.xml").write_text(_METHOD_PUMP, encoding="utf-8")
        (method_dir / "TCC_1.xml").write_text(_METHOD_COLUMN, encoding="utf-8")
        (method_dir / "ALS_1.xml").write_text(_METHOD_ALS, encoding="utf-8")
    if acqmethod_body is not None:
        (acq / "AcqMethod.xml").write_text(acqmethod_body, encoding="utf-8")
    elif with_acqmethod:
        (acq / "AcqMethod.xml").write_text(acqmethod_xml(), encoding="utf-8")
    if gc_method_body is not None or with_gc_method:
        gc_dir = acq / method_name
        gc_dir.mkdir(parents=True, exist_ok=True)
        (gc_dir / "qqqacqmethod.xml").write_text(
            gc_method_body if gc_method_body is not None else _GC_METHOD,
            encoding="utf-8",
        )
    if with_profile:
        (acq / "MSProfile.bin").write_bytes(b"\x00" * 1024)
    if with_peak:
        (acq / "MSPeak.bin").write_bytes(b"\x00" * 512)
    return d_dir


# --------------------------------------------------------------------------
# 真实的小 mzML：spectrumList / chromatogramList 都能按需造
# --------------------------------------------------------------------------

_MZML_HEADER = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<mzML xmlns="http://psi.hupo.org/ms/mzml" version="1.1.0">\n'
    '<run id="run1">\n'
)

#: mzML 里"强度"这个数组的单位随通道而变：MS 色谱是计数值，泵压是 pascal。
#: 夹具默认用计数值，需要别的单位时由调用方传 ``unit``。
DETECTOR_COUNTS = ("MS", "MS:1000131", "number of detector counts")
PASCAL = ("UO", "UO:0000110", "pascal")


def _encode(values: Sequence[float]) -> str:
    """64 位浮点 + zlib + base64：msconvert 的默认写法，也是 pymzML 能解的写法。"""

    raw = np.asarray(values, dtype="<f8").tobytes()
    return base64.b64encode(zlib.compress(raw)).decode("ascii")


def _binary_array(
    name: str,
    accession: str,
    values: Sequence[float],
    unit: tuple[str, str, str] | None = None,
) -> str:
    encoded = _encode(values)
    unit_attr = ""
    if unit is not None:
        cv_ref, unit_accession, unit_name = unit
        unit_attr = (
            f' unitCvRef="{cv_ref}" unitAccession="{unit_accession}" unitName="{unit_name}"'
        )
    return (
        f'<binaryDataArray encodedLength="{len(encoded)}">'
        '<cvParam cvRef="MS" accession="MS:1000523" name="64-bit float" value=""/>'
        '<cvParam cvRef="MS" accession="MS:1000574" name="zlib compression" value=""/>'
        f'<cvParam cvRef="MS" accession="{accession}" name="{name}" value=""{unit_attr}/>'
        f"<binary>{encoded}</binary>"
        "</binaryDataArray>"
    )


def _normalise_spectrum(spec: object) -> dict[str, object]:
    """把 ``(rt, mz, intensity)`` 三元组或字典统一成一种形状。

    三元组是"单峰 MS1"的简写，既有测试都这么写；字典形式用来造 MS2（多峰 + 母离子），
    R3 要验的 ``transitionId`` 正需要那种谱。字典里的 ``scan_window`` 是可选的
    ``(low, high)``：给了才写 ``<scanList>``，用于测"扫描范围从文件里读出来"的那条路。
    """

    if isinstance(spec, dict):
        return {
            "rt": float(spec["rt"]),
            "peaks": [(float(mz), float(i)) for mz, i in spec["peaks"]],
            "ms_level": int(spec.get("ms_level", 1)),
            "precursor": spec.get("precursor"),
            "scan_window": spec.get("scan_window"),
            "centroid": spec.get("centroid"),
        }
    retention_time, mz, intensity = spec  # type: ignore[misc]
    return {
        "rt": float(retention_time),
        "peaks": [(float(mz), float(intensity))],
        "ms_level": 1,
        "precursor": None,
        "scan_window": None,
        "centroid": None,
    }


def _spectrum_xml(index: int, spec: dict[str, object]) -> str:
    peaks: list[tuple[float, float]] = spec["peaks"]  # type: ignore[assignment]
    ms_level = int(spec["ms_level"])  # type: ignore[arg-type]
    retention_time = float(spec["rt"])  # type: ignore[arg-type]

    precursor_xml = ""
    precursor = spec.get("precursor")
    if isinstance(precursor, dict):
        q1 = float(precursor["mz"])
        energy = precursor.get("ce")
        inner = (
            '<isolationWindow><cvParam cvRef="MS" accession="MS:1000827" '
            f'name="isolation window target m/z" value="{q1}"/></isolationWindow>'
            '<selectedIonList count="1"><selectedIon>'
            '<cvParam cvRef="MS" accession="MS:1000744" name="selected ion m/z" '
            f'value="{q1}"/></selectedIon></selectedIonList>'
        )
        if energy is not None:
            inner += (
                '<activation><cvParam cvRef="MS" accession="MS:1000045" '
                f'name="collision energy" value="{float(energy)}"/></activation>'
            )
        precursor_xml = f'<precursorList count="1"><precursor>{inner}</precursor></precursorList>'

    scan_xml = ""
    window = spec.get("scan_window")
    if isinstance(window, (tuple, list)) and len(window) == 2:
        low, high = float(window[0]), float(window[1])
        scan_xml = (
            '<scanList count="1"><scan>'
            '<cvParam cvRef="MS" accession="MS:1000016" name="scan start time" '
            f'value="{retention_time}" unitCvRef="UO" unitAccession="UO:0000031" unitName="minute"/>'
            '<scanWindowList count="1"><scanWindow>'
            '<cvParam cvRef="MS" accession="MS:1000501" name="scan window lower limit" '
            f'value="{low}" unitCvRef="MS" unitAccession="MS:1000040" unitName="m/z"/>'
            '<cvParam cvRef="MS" accession="MS:1000500" name="scan window upper limit" '
            f'value="{high}" unitCvRef="MS" unitAccession="MS:1000040" unitName="m/z"/>'
            "</scanWindow></scanWindowList></scan></scanList>"
        )

    centroid = spec.get("centroid")
    if centroid is True:
        centroid_xml = (
            '<cvParam cvRef="MS" accession="MS:1000127" name="centroid spectrum" value=""/>'
        )
    elif centroid is False:
        centroid_xml = (
            '<cvParam cvRef="MS" accession="MS:1000128" name="profile spectrum" value=""/>'
        )
    else:
        centroid_xml = ""

    return (
        f'<spectrum index="{index}" id="scan={index + 1}" defaultArrayLength="{len(peaks)}">'
        f'<cvParam cvRef="MS" accession="MS:1000511" name="ms level" value="{ms_level}"/>'
        f"{centroid_xml}"
        f'<cvParam cvRef="MS" accession="MS:1000016" name="scan start time" '
        f'value="{retention_time}" unitCvRef="UO" unitAccession="UO:0000031" unitName="minute"/>'
        f"{precursor_xml}"
        f"{scan_xml}"
        '<binaryDataArrayList count="2">'
        f'{_binary_array("m/z array", "MS:1000514", [mz for mz, _ in peaks])}'
        f'{_binary_array("intensity array", "MS:1000515", [i for _, i in peaks], DETECTOR_COUNTS)}'
        "</binaryDataArrayList>"
        "</spectrum>"
    )


def _chromatogram_xml(index: int, spec: dict[str, object]) -> str:
    identifier = spec.get("id")
    id_attr = "" if identifier is None else f' id="{identifier}"'
    time_axis = spec["time"]  # type: ignore[index]
    intensity = spec["intensity"]  # type: ignore[index]
    type_accession = str(spec.get("type_accession", "MS:1001473"))
    type_name = str(spec.get("type_name", "selected reaction monitoring chromatogram"))

    precursor = ""
    q1 = spec.get("q1")
    ce = spec.get("ce")
    if q1 is not None or ce is not None:
        inner = ""
        if q1 is not None:
            inner += (
                '<isolationWindow><cvParam cvRef="MS" accession="MS:1000827" '
                f'name="isolation window target m/z" value="{q1}"/></isolationWindow>'
            )
        if ce is not None:
            inner += (
                '<activation><cvParam cvRef="MS" accession="MS:1000045" '
                f'name="collision energy" value="{ce}"/></activation>'
            )
        precursor = f"<precursor>{inner}</precursor>"

    product = ""
    q3 = spec.get("q3")
    if q3 is not None:
        product = (
            '<product><isolationWindow><cvParam cvRef="MS" accession="MS:1000827" '
            f'name="isolation window target m/z" value="{q3}"/></isolationWindow></product>'
        )

    unit = spec.get("unit", DETECTOR_COUNTS)
    return (
        f'<chromatogram index="{index}"{id_attr} defaultArrayLength="{len(intensity)}">'  # type: ignore[arg-type]
        f'<cvParam cvRef="MS" accession="{type_accession}" name="{type_name}" value=""/>'
        f"{precursor}{product}"
        '<binaryDataArrayList count="2">'
        f'{_binary_array("time array", "MS:1000595", time_axis, ("UO", "UO:0000031", "minute"))}'  # type: ignore[arg-type]
        f'{_binary_array("intensity array", "MS:1000515", intensity, unit)}'  # type: ignore[arg-type]
        "</binaryDataArrayList>"
        "</chromatogram>"
    )


def make_mzml(
    path: Path,
    *,
    spectra: Sequence[tuple[float, float, float] | dict[str, object]] = (),
    chromatograms: Sequence[dict[str, object]] = (),
    with_empty_spectrum_list: bool = False,
    chromatogram_list_count: int | None = None,
) -> Path:
    """写一份真实的小 mzML。

    :param path: 目标文件。
    :param spectra: 每项要么是 ``(retention_time, mz, intensity)`` 三元组（单峰 MS1 的简写），
        要么是字典 ``{"rt", "peaks": [(mz, intensity), …], "ms_level"?, "precursor"?,
        "centroid"?}``，其中 ``precursor`` 是 ``{"mz", "ce"}``。字典形式用来造 MS2 与多峰谱；
        ``centroid=True`` 写逐谱 ``MS:1000127``，``False`` 写 ``MS:1000128``，缺省两条都不写
        （即"文件没声明"，用来测 unknown）。
    :param chromatograms: 每项是 ``{id, time, intensity, q1?, q3?, ce?, type_accession?,
        type_name?, unit?}``；``id=None`` 表示故意漏掉 id（测"坏条目"分支）。
    :param with_empty_spectrum_list: 写出 ``<spectrumList count="0"/>``。这一档与"根本没有
        spectrumList 元素"不同：pymzML 会停在 spectrumList 上，于是它**报不出**色谱图数，
        只能靠插件自己扫文件字节——正是要靠测试钉住的那条分支。
    :param chromatogram_list_count: 改掉 ``chromatogramList`` 声明里的 count（测"声明的数
        与解析出的条数不一致"时哪个被采信）。
    :returns: 写出的路径。
    """

    parts: list[str] = [_MZML_HEADER]

    if spectra or with_empty_spectrum_list:
        entries = "".join(
            _spectrum_xml(index, _normalise_spectrum(spec))
            for index, spec in enumerate(spectra)
        )
        parts.append(f'<spectrumList count="{len(spectra)}">{entries}</spectrumList>\n')

    if chromatograms or chromatogram_list_count is not None:
        declared = (
            len(chromatograms)
            if chromatogram_list_count is None
            else chromatogram_list_count
        )
        body = "".join(
            _chromatogram_xml(index, spec)
            for index, spec in enumerate(chromatograms)
        )
        parts.append(
            f'<chromatogramList count="{declared}">{body}</chromatogramList>\n'
        )

    parts.append("</run>\n</mzML>\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(parts), encoding="utf-8")
    return path

