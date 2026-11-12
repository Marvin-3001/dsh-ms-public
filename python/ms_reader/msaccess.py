"""用 ProteoWizard 的 ``msaccess`` 取厂商侧的谱图基准。

为什么需要它：转换完整性的判据必须来自**厂商自己**，而不是我们转出来的 mzML。
安捷伦有 ``MSTS.xml`` 可以直接读，但其他厂商没有等价物。``msaccess`` 是
ProteoWizard 自带的另一个工具，能直接读厂商原始数据并输出谱图清单，
因此它是**厂商无关**的基准来源。

在真实数据上验证过：

* ``run_summary`` 给出文件级信息：厂商、型号、序列号、采集时间戳、MS1 数、
  MS1 点数的均值/分位、RT 范围。
* ``spectrum_table`` 逐谱给出 index、nativeID、msLevel、RT、基峰、TIC。
  用它统计谱图数**按 ms level 完整**——这点很重要：``run_summary`` 只报 MS1 数，
  对含 MS2 的 DDA 数据会低估总谱数。
* 两者的 RT 都是**秒**；交叉验证时需按 60 换算为分钟，才能与 mzML 对照。

解析与执行是分开的：:func:`parse_run_summary` 与 :func:`parse_spectrum_table`
是纯函数，可以直接用真实输出文本做测试，不必每次都起子进程。
"""

from __future__ import annotations

import csv
import io
import subprocess
import tempfile
from pathlib import Path
import time

from .errors import MsError
from .proteowizard import DEFAULT_TIMEOUT_S, find_msaccess

# 同一份源数据在 worker 生命周期内只查一次：spectrum_table 在大文件上要数秒。
_CACHE: dict[tuple[str, float], dict[str, object]] = {}


def _run_msaccess(
    source: Path,
    expression: str,
    *,
    output_dir: Path | None,
    msaccess_path: str | Path | None,
    timeout_s: float,
) -> subprocess.CompletedProcess[str]:
    """执行一条 msaccess 分析命令。"""

    executable = find_msaccess(msaccess_path)
    command = [str(executable), str(source)]
    if output_dir is not None:
        command.extend(["-o", str(output_dir)])
    command.extend(["-x", expression])

    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise MsError(
            "MSACCESS_TIMEOUT",
            f"msaccess 执行 '{expression}' 超过 {timeout_s:g} 秒未结束。",
        ) from error
    except OSError as error:
        raise MsError("MSACCESS_FAILED", f"无法启动 msaccess：{error}") from error


def _log_tail(completed: subprocess.CompletedProcess[str], lines: int = 10) -> str:
    """取 msaccess 输出的尾部若干行。"""

    merged = "\n".join(
        part for part in (completed.stdout, completed.stderr) if part
    )
    stripped = [line for line in merged.splitlines() if line.strip()]
    return "\n".join(stripped[-lines:])


def _fingerprint(path: Path) -> tuple[str, float]:
    """缓存键：路径 + 修改时间。"""

    return (str(path.resolve()), path.stat().st_mtime)


def _rows(text: str, delimiter: str) -> list[list[str]]:
    """把一段分隔文本切成行；跳过空行、注释行与表头。"""

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return [
        row
        for row in reader
        if row and any(cell.strip() for cell in row) and not row[0].lstrip().startswith("#")
    ]


def _number(value: str | None) -> float | None:
    """把单元格转成 float；空或非数值返回 None。"""

    if value is None or value.strip() == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def parse_run_summary(text: str) -> dict[str, object]:
    """解析 ``msaccess -x "run_summary delimiter=tab"`` 的输出。

    :param text: 命令的标准输出。
    :returns: 含厂商、型号、序列号、采集时间、MS1 数、RT（秒与分钟）的字典。
    :raises MsError: 输出里没有可用的表头与数据行。
    """

    rows = _rows(text, "\t")
    if len(rows) < 2:
        raise MsError(
            "MSACCESS_BAD_OUTPUT",
            f"msaccess run_summary 的输出无法解析：{text[:200]!r}",
        )

    header = [cell.strip() for cell in rows[0]]
    record = dict(zip(header, [cell.strip() for cell in rows[1]]))
    min_rt_s = _number(record.get("MinRT"))
    max_rt_s = _number(record.get("MaxRT"))
    ms1 = _number(record.get("MS1s"))

    return {
        "vendor": record.get("Vendor") or None,
        "model": record.get("Model") or None,
        "serialNumber": record.get("Serial#") or None,
        "acquiredTime": record.get("Timestamp") or None,
        "filename": record.get("Filename") or None,
        "ms1Count": int(ms1) if ms1 is not None else None,
        "zoomCount": int(_number(record.get("Zooms")) or 0),
        "chargeCount": int(_number(record.get("Charges")) or 0),
        "ms1PointsMean": _number(record.get("MS1 PtsMean")),
        "ms1PointsMin": _number(record.get("MS1 PtsMin")),
        "ms1PointsQ1": _number(record.get("MS1 PtsQ1")),
        "ms1PointsQ2": _number(record.get("MS1 PtsQ2")),
        "ms1PointsQ3": _number(record.get("MS1 PtsQ3")),
        "ms1PointsMax": _number(record.get("MS1 PtsMax")),
        # msaccess 的 RT 单位是秒；同时给出分钟，避免调用方自己换算。
        "rtStartS": min_rt_s,
        "rtEndS": max_rt_s,
        "rtStartMin": None if min_rt_s is None else min_rt_s / 60.0,
        "rtEndMin": None if max_rt_s is None else max_rt_s / 60.0,
        # BPI 的时间分位：告诉调用方"基线电流最强的那一段落在哪"。
        "rtAt25PercentBpiS": _number(record.get("RT@25%BPI")),
        "rtAt50PercentBpiS": _number(record.get("RT@50%BPI")),
        "rtAt75PercentBpiS": _number(record.get("RT@75%BPI")),
    }


def parse_spectrum_table(text: str) -> dict[str, object]:
    """解析 ``msaccess -x "spectrum_table delimiter=tab"`` 的输出。

    :param text: 表格文件的内容（首行通常是 ``# <文件名>`` 注释）。
    :returns: ``{spectrumCount, byMsLevel, analyzers, rtStartS, rtEndS, ...}``。
    :raises MsError: 输出里没有可用的表头与数据行。
    """

    rows = _rows(text, "\t")
    if len(rows) < 2:
        raise MsError(
            "MSACCESS_BAD_OUTPUT",
            "msaccess spectrum_table 没有产出可解析的数据行。",
        )

    header = [cell.strip() for cell in rows[0]]
    level_column = header.index("msLevel") if "msLevel" in header else None
    rt_column = header.index("rt") if "rt" in header else None
    analyzer_column = header.index("analyzer") if "analyzer" in header else None

    by_ms_level: dict[str, int] = {}
    analyzers: set[str] = set()
    retentions: list[float] = []

    for row in rows[1:]:
        if level_column is not None and level_column < len(row):
            # 单元格形如 "ms1"；去掉前缀只留数字，便于分组。
            level = row[level_column].strip().lower().removeprefix("ms") or "?"
            by_ms_level[level] = by_ms_level.get(level, 0) + 1
        if analyzer_column is not None and analyzer_column < len(row):
            analyzer = row[analyzer_column].strip()
            if analyzer:
                analyzers.add(analyzer)
        if rt_column is not None and rt_column < len(row):
            retention = _number(row[rt_column])
            if retention is not None:
                retentions.append(retention)

    return {
        "spectrumCount": len(rows) - 1,
        "byMsLevel": dict(sorted(by_ms_level.items())),
        "analyzers": sorted(analyzers),
        "rtStartS": min(retentions) if retentions else None,
        "rtEndS": max(retentions) if retentions else None,
        "rtStartMin": min(retentions) / 60.0 if retentions else None,
        "rtEndMin": max(retentions) / 60.0 if retentions else None,
    }


def _put(parent: dict[str, object], key: str, value: object) -> None:
    """往一层里放一个键；同名键出现多次时收成列表。"""

    if key not in parent:
        parent[key] = value
        return
    existing = parent[key]
    if isinstance(existing, list):
        existing.append(value)
    else:
        parent[key] = [existing, value]


def parse_indented(text: str) -> dict[str, object]:
    """把 ``msaccess -x "metadata"`` 的缩进文本解析成嵌套字典。

    ``-x metadata`` **不是**分隔符表格，而是按 XML 层级缩进的文本（见
    :func:`parse_metadata`）。同名键（``cvParam``、``sourceFile``、``analyzer``）
    会出现多次，因此重复键收成列表；没有冒号的裸行（真实的输出末尾有一行
    ``dataProcessingList``）按"这一节没有内容"跳过。
    """

    root: dict[str, object] = {}
    stack: list[tuple[int, dict[str, object]]] = [(-1, root)]
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        indent = len(line) - len(line.lstrip())
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if value:
            _put(parent, key, value)
        else:
            child: dict[str, object] = {}
            _put(parent, key, child)
            stack.append((indent, child))
    return root


def _many(value: object) -> list[object]:
    """把一个可能重复的键取成列表。"""

    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _label(param: object) -> str | None:
    """一条 ``cvParam: <name>`` 行里的名字。"""

    if isinstance(param, dict):
        param = param.get("cvParam")
    if isinstance(param, str):
        text = param.strip()
        return text or None
    return None


def parse_metadata(text: str) -> dict[str, object]:
    """解析 ``msaccess -x "metadata"`` 的输出。

    这份输出是 msconvert 写出 mzML 的 ``fileDescription`` / ``sampleList`` /
    ``instrumentConfigurationList`` / ``softwareList``，**但不含**
    ``referenceableParamGroup`` 的内容——所以机型与序列号仍要 ``run_summary``。

    返回的是"能填进 ``acquisition`` 的字段"，不是一个独立的元数据模型：
    调用方按字段合并，并保留这里的 ``provenance``。

    :raises MsError: 输出对不上这套层级（例如拿错了文件）。
    """

    root = parse_indented(text)
    if not root:
        raise MsError(
            "MSACCESS_BAD_OUTPUT",
            f"msaccess metadata 的输出无法解析：{text[:200]!r}",
        )

    provenance: dict[str, str] = {}
    result: dict[str, object] = {}

    description = root.get("fileDescription")
    description = description if isinstance(description, dict) else {}

    content = description.get("fileContent")
    content = content if isinstance(content, dict) else {}
    content_names = [
        name
        for name in (_label(item) for item in _many(content.get("cvParam")))
        if name
    ]
    if content_names:
        flags: dict[str, object] = {}
        lowered = [name.lower() for name in content_names]
        if any("centroid spectrum" in name for name in lowered):
            flags["centroid"] = True
        if any("profile spectrum" in name for name in lowered):
            flags["profile"] = True
        if any("total ion current chromatogram" in name for name in lowered):
            flags["hasTicChromatogram"] = True
        # 文件自报的级数：`MS1 spectrum` 是 1，`MSn spectrum` 只说"≥2 级"、没说几级，
        # 这里记成 2 并在文档里注明；具体级数由转换后的逐谱 msLevel 给出。
        levels: list[int] = []
        if any("ms1 spectrum" in name for name in lowered):
            levels.append(1)
        if any("msn spectrum" in name for name in lowered):
            levels.append(2)
        if levels:
            flags["msLevelsDeclared"] = levels
        if flags:
            result["fileContent"] = flags
            provenance["fileContent"] = "msaccess:metadata"

    source_files: list[dict[str, str]] = []
    source_root = description.get("sourceFileList")
    source_root = source_root if isinstance(source_root, dict) else {}
    for entry in _many(source_root.get("sourceFile")):
        if not isinstance(entry, dict):
            continue
        item = {
            key: str(entry[key])
            for key in ("id", "name", "location")
            if isinstance(entry.get(key), str) and entry.get(key)
        }
        if item:
            source_files.append(item)
    if source_files:
        result["sourceFiles"] = source_files
        provenance["sourceFiles"] = "msaccess:metadata"

    sample_root = root.get("sampleList")
    sample_root = sample_root if isinstance(sample_root, dict) else {}
    sample = sample_root.get("sample")
    sample_name: str | None = None
    for entry in _many(sample):
        if not isinstance(entry, dict):
            continue
        if not sample_name and isinstance(entry.get("name"), str):
            sample_name = entry.get("name") or None
        for param in _many(entry.get("cvParam")):
            text_value = _label(param)
            if text_value and text_value.lower().startswith("sample name"):
                _, _, tail = text_value.partition(",")
                if tail.strip():
                    sample_name = tail.strip()
    if sample_name:
        result["sampleName"] = sample_name
        provenance["sampleName"] = "msaccess:metadata"

    ionization: list[str] = []
    analyzers: list[str] = []
    detector: str | None = None
    ic_root = root.get("instrumentConfigurationList")
    ic_root = ic_root if isinstance(ic_root, dict) else {}
    for configuration in _many(ic_root.get("instrumentConfiguration")):
        if not isinstance(configuration, dict):
            continue
        components = configuration.get("componentList")
        components = components if isinstance(components, dict) else {}
        for role in ("source", "analyzer", "detector"):
            for component in _many(components.get(role)):
                if not isinstance(component, dict):
                    continue
                for param in _many(component.get("cvParam")):
                    label = _label(param)
                    if not label:
                        continue
                    lowered = label.lower()
                    if role == "source":
                        if "inlet" in lowered:
                            continue
                        # `microelectrospray`（QTOF）不含 "ioniz"/"ionis"，但它是电离方式。
                        if (
                            "ioniz" in lowered
                            or "ionis" in lowered
                            or "electrospray" in lowered
                            or "nanospray" in lowered
                            or "apci" in lowered
                        ) and label not in ionization:
                            ionization.append(label)
                    elif role == "analyzer":
                        if label not in analyzers:
                            analyzers.append(label)
                    elif role == "detector" and detector is None:
                        detector = label
    if ionization:
        result["ionization"] = ionization
        provenance["ionization"] = "msaccess:metadata"
    if analyzers:
        result["analyzers"] = analyzers
        provenance["analyzers"] = "msaccess:metadata"
    if detector:
        result["detector"] = detector
        provenance["detector"] = "msaccess:metadata"

    software: list[dict[str, str]] = []
    software_root = root.get("softwareList")
    software_root = software_root if isinstance(software_root, dict) else {}
    for entry in _many(software_root.get("software")):
        if not isinstance(entry, dict):
            continue
        cv_name = next(
            (name for name in (_label(item) for item in _many(entry.get("cvParam"))) if name),
            None,
        )
        identifier = entry.get("id") if isinstance(entry.get("id"), str) else None
        label = cv_name or identifier
        if not label:
            continue
        item: dict[str, str] = {"name": label}
        if isinstance(entry.get("version"), str) and entry["version"]:
            item["version"] = str(entry["version"])
        software.append(item)
    if software:
        result["software"] = software
        provenance["software"] = "msaccess:metadata"

    result["provenance"] = provenance
    return result


def read_metadata(
    source: str | Path,
    *,
    msaccess_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, object]:
    """读厂商原始数据的文件头元数据（``-x "metadata"``）。

    只解析文件头，**不读谱**：实测 337 MB 的 Thermo ``.raw`` 用时 0.46 s
    （同一文件的 ``run_summary`` 要 5.36 s）。

    :returns: :func:`parse_metadata` 的结果，外加 ``elapsedS``。
    :raises MsError: msaccess 缺失、执行失败或没有产出文件。
    """

    path = Path(source).expanduser()
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="dsh-ms-msaccess-md-") as tmp:
        output_dir = Path(tmp)
        completed = _run_msaccess(
            path,
            "metadata",
            output_dir=output_dir,
            msaccess_path=msaccess_path,
            timeout_s=timeout_s,
        )
        produced = sorted(item for item in output_dir.iterdir() if item.is_file())
        if completed.returncode != 0 or not produced:
            raise MsError(
                "MSACCESS_FAILED",
                f"msaccess metadata 读取 {path.name} 失败"
                f"（退出码 {completed.returncode}）：{_log_tail(completed)}",
            )
        # 产物名形如 <文件名>.metadata.txt；只有一个文件，直接取。
        raw_text = produced[0].read_text(encoding="utf-8", errors="replace")

    result = parse_metadata(raw_text)
    result["elapsedS"] = round(time.perf_counter() - started, 2)
    return result


def read_run_summary(
    source: str | Path,
    *,
    msaccess_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, object]:
    """读厂商侧的文件级摘要。

    :param source: 厂商原始数据（目录或文件）。
    :param msaccess_path: 显式指定 msaccess。
    :param timeout_s: 超时（秒）。
    :returns: :func:`parse_run_summary` 的结果。
    :raises MsError: msaccess 缺失、执行失败或输出无法解析。
    """

    path = Path(source).expanduser()
    completed = _run_msaccess(
        path,
        "run_summary delimiter=tab",
        output_dir=None,
        msaccess_path=msaccess_path,
        timeout_s=timeout_s,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        raise MsError(
            "MSACCESS_FAILED",
            f"msaccess run_summary 读取 {path.name} 失败"
            f"（退出码 {completed.returncode}）：{_log_tail(completed)}",
        )
    return parse_run_summary(completed.stdout)


def read_spectrum_table(
    source: str | Path,
    *,
    msaccess_path: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    use_cache: bool = True,
) -> dict[str, object]:
    """读厂商侧的逐谱清单，并汇总出可作基准的谱图数。

    用 ``spectrum_table`` 而不是 ``run_summary``，是因为前者逐谱带 ``msLevel``，
    对含 MS2 的数据也能给出**总**谱数；后者只报 MS1 数。

    :param source: 厂商原始数据（目录或文件）。
    :param msaccess_path: 显式指定 msaccess。
    :param timeout_s: 超时（秒）。
    :param use_cache: 同一文件在 worker 内是否复用上次结果。
    :returns: :func:`parse_spectrum_table` 的结果，外加 ``elapsedS`` 与 ``source``。
    :raises MsError: msaccess 缺失、执行失败或没有产出表格。
    """

    path = Path(source).expanduser()
    key = _fingerprint(path)
    if use_cache and key in _CACHE:
        return _CACHE[key]

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="dsh-ms-msaccess-") as tmp:
        output_dir = Path(tmp)
        completed = _run_msaccess(
            path,
            "spectrum_table delimiter=tab",
            output_dir=output_dir,
            msaccess_path=msaccess_path,
            timeout_s=timeout_s,
        )
        # 产物扩展名随命令而变（spectrum_table 实测是 .tsv），而这是我们自己
        # 刚建的临时目录，所以直接取它写出的任何文件。
        produced = sorted(item for item in output_dir.iterdir() if item.is_file())
        if completed.returncode != 0 or not produced:
            raise MsError(
                "MSACCESS_FAILED",
                f"msaccess spectrum_table 读取 {path.name} 失败"
                f"（退出码 {completed.returncode}）：{_log_tail(completed)}",
            )
        raw_text = produced[0].read_text(encoding="utf-8", errors="replace")

    result = parse_spectrum_table(raw_text)
    result["elapsedS"] = round(time.perf_counter() - started, 2)
    result["source"] = "msaccess spectrum_table"

    if use_cache:
        _CACHE[key] = result
    return result


def clear_cache() -> None:
    """清空进程内缓存（测试用）。"""

    _CACHE.clear()
