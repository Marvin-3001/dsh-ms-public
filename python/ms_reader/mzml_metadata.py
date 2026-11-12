"""从 mzML 文件头读取采集元数据（机型、序列号、电离、分析器、软件、样品、时间戳）。

只读到 ``<run>`` 为止：这些元素都在 ``<spectrumList>`` 之前，所以再大的文件也只付一次
开头的解析代价，不读任何谱。

两条与实现直接相关的边界：

* **不联网。** 机型判定要用 PSI-MS 本体判断 ``is_a``（Thermo 把机型写成
  ``cvParam name="Test Orbitrap"``，名字里没有 "instrument model"）。pymzML 的
  ``OboTranslator`` 在缓存缺失时会下载 obo 文件，所以这里**先查缓存文件存在**再构造它；
  查不到就只按名称匹配，并留一条 warning。
* **缺的键不出现。** 文件没写的字段不填 ``None``——``null`` 会被读成"测出来是空"。
"""

from __future__ import annotations

from pathlib import Path
import xml.etree.ElementTree as ET
from typing import Any

#: pymzML 判定机型时用的本体根（``run.py`` 的 ``term_is_a_member(acc, "MS:1000494")``）。
_MODEL_ROOT = "MS:1000494"
#: 仪器序列号。
_SERIAL = "MS:1000529"

#: ``fileContent`` 里认得出的几何关键词。按 **name** 匹配，不按 accession：
#: 这两个词在本机所有真实文件里都带 name，而 accession 属于本体细节。
_CENTROID = "centroid spectrum"
_PROFILE = "profile spectrum"
_TIC_CHROMATOGRAM = "total ion current chromatogram"

#: 名称里出现这些词的 source 项才是电离方式。"electrospray inlet" 是进样口，不是电离，
#: 所以先按 `_INLET_MARKER` 排除。**必须包含 `electrospray`/`nanospray`**：
#: 真实文件的 source 常写成 `microelectrospray`（QTOF），它不含 "ioniz"/"ionis"。
_IONIZATION_MARKERS = ("ioniz", "ionis", "electrospray", "nanospray", "apci")
_INLET_MARKER = "inlet"


def _local(tag: Any) -> str:
    """去掉 XML 命名空间后的标签名。"""

    text = str(tag)
    return text.rsplit("}", 1)[-1]


def _text(value: Any) -> str | None:
    """取字符串并去掉首尾空白；空串按缺失处理。"""

    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def _normalized_version(version: str) -> str:
    """把 ``4.1`` 这样的版本补成三段（与 pymzML 的文件命名规则一致）。"""

    parts = version.split(".")
    if len(parts) < 3:
        parts = parts + ["0"] * (3 - len(parts))
    return ".".join(parts)


def _resolved_obo_version(version: str | None) -> str | None:
    """挑一个**本机缓存里有**的本体版本。

    真实文件会写 ``4.1.197`` 这类缓存里没有的版本号；而 pymzML 实际读谱时用的
    往往是它的默认 ``4.1.79``（``_init_obo_translator`` 在 ``
    "``_init_iter`` 解析文件头之前就构造了本体，所以文件声明的版本对它不生效）。
    因此这里按"文件声明的版本 → pymzML 默认版本"的顺序取第一个**已缓存**的，
    两个都没有就返回 ``None``，由调用方退回名称匹配 —— 任何情况下都不下载。
    """

    candidates: list[str] = []
    if version:
        candidates.append(_normalized_version(version))
    candidates.append("4.1.79")
    for candidate in candidates:
        if _cached_obo(candidate) is not None:
            return candidate
    return None


def _cached_obo(version: str | None) -> Path | None:
    """本机 pymzML 缓存里该版本的 psi-ms.obo 路径；没有就是 ``None``。

    **这个函数不触发任何下载**：只 ``os.path.isfile``。``OboTranslator`` 的构造函数
    会在缓存缺失时联网，所以是否构造它必须先由这里决定。
    """

    if not version:
        return None
    try:
        import pymzml.obo as obo_module
    except Exception:  # noqa: BLE001 - 缺 pymzML 时按"无本体"处理，不中断元数据读取
        return None
    root = Path(obo_module.__file__).parent / "obo"
    normalized = _normalized_version(version)
    for name in (f"psi-ms-{normalized}.obo", f"psi-ms-{normalized}.obo.gz"):
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def _model_accessions(
    accessions: list[str], version: str | None
) -> tuple[set[str], str | None]:
    """用本地本体判断哪些 accession 属于"仪器机型"。

    :returns: ``(属于机型子树的 accession 集合, 本体不可用时的说明)``。
        说明只在**最终一个机型都没认出来**时才值得报出来，所以由调用方决定是否落 warning。
    """

    if not accessions:
        return set(), None
    resolved = _resolved_obo_version(version)
    if resolved is None:
        return set(), (
            f"本机 pymzML 的 obo 缓存里既没有文件声明的 psi-ms "
            f"{version or '(未声明版本)'}，也没有它的默认版本，"
            "机型只按名称匹配（不会联网下载本体）。"
        )
    try:
        from pymzml.obo import OboTranslator

        translator = OboTranslator.from_cache(version=resolved)
        found: set[str] = set()
        for accession in accessions:
            translator[accession]  # 触发懒解析；取不到时返回 None
            entry = translator.id.get(accession) or {}
            is_a = entry.get("is_a") or ""
            if isinstance(is_a, (list, tuple)):
                is_a = " ".join(str(item) for item in is_a)
            if str(is_a).startswith(_MODEL_ROOT):
                found.add(accession)
        return found, None
    except Exception as error:  # noqa: BLE001 - 本体坏了不该让整次读取失败
        return set(), (
            f"本体解析失败（{type(error).__name__}: {error}），机型只按名称匹配。"
        )


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _scan_header(path: Path) -> dict[str, Any]:
    """一次 iterparse 收集文件头里的相关元素，读到 ``<run>`` 即停。"""

    versions: dict[str, str] = {}
    file_content: list[dict[str, str]] = []
    source_files: list[dict[str, str]] = []
    samples: list[dict[str, Any]] = []
    software: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, str]]] = {}
    ic_order: list[str] = []
    ic_params: dict[str, list[dict[str, str]]] = {}
    ic_refs: dict[str, list[str]] = {}
    components: list[dict[str, Any]] = []
    processing: list[dict[str, str]] = []
    file_formats: list[dict[str, str]] = []
    run_attrib: dict[str, str] = {}

    stack: list[str] = []
    current_group: str | None = None
    current_ic: str | None = None
    current_component: dict[str, Any] | None = None
    current_source: dict[str, str] | None = None
    current_sample: dict[str, Any] | None = None
    current_software: dict[str, Any] | None = None

    with path.open("rb") as handle:
        for event, element in ET.iterparse(handle, events=("start", "end")):
            name = _local(element.tag)
            if event == "start":
                stack.append(name)
                if name == "run":
                    run_attrib = dict(element.attrib)
                    break
                if name == "cv":
                    versions[_text(element.get("id")) or ""] = (
                        _text(element.get("version")) or ""
                    )
                elif name == "sourceFile":
                    current_source = {
                        "id": _text(element.get("id")) or "",
                        "name": _text(element.get("name")) or "",
                        "location": _text(element.get("location")) or "",
                    }
                elif name == "sample":
                    current_sample = {
                        "id": _text(element.get("id")) or "",
                        "name": _text(element.get("name")) or "",
                        "params": [],
                    }
                elif name == "software":
                    current_software = {
                        "id": _text(element.get("id")) or "",
                        "version": _text(element.get("version")) or "",
                        "name": None,
                    }
                elif name == "referenceableParamGroup":
                    current_group = _text(element.get("id"))
                    if current_group:
                        groups.setdefault(current_group, [])
                elif name == "instrumentConfiguration":
                    current_ic = _text(element.get("id"))
                    if current_ic:
                        ic_order.append(current_ic)
                        ic_params.setdefault(current_ic, [])
                        ic_refs.setdefault(current_ic, [])
                elif name in ("source", "analyzer", "detector"):
                    current_component = {"role": name, "params": []}
                    components.append(current_component)
                elif name == "referenceableParamGroupRef" and current_ic:
                    reference = _text(element.get("ref"))
                    if reference:
                        ic_refs[current_ic].append(reference)
                continue

            # -- end 事件：子元素先结束，父级上下文此时仍然有效 ------------
            if name in ("cvParam", "userParam"):
                param = {
                    "accession": _text(element.get("accession")) or "",
                    "name": _text(element.get("name")) or "",
                    "value": _text(element.get("value")) or "",
                }
                parent = stack[-2] if len(stack) >= 2 else ""
                if parent == "fileContent":
                    file_content.append(param)
                elif parent == "sourceFile":
                    file_formats.append(param)
                elif current_group:
                    groups[current_group].append(param)
                elif current_component is not None:
                    current_component["params"].append(param)
                elif parent == "processingMethod":
                    processing.append(param)
                elif current_ic:
                    ic_params[current_ic].append(param)
                elif current_software is not None:
                    if current_software.get("name") is None:
                        current_software["name"] = param["name"] or None
                elif current_sample is not None:
                    current_sample["params"].append(param)
            elif name == "sourceFile" and current_source is not None:
                source_files.append(current_source)
                current_source = None
            elif name == "sample" and current_sample is not None:
                samples.append(current_sample)
                current_sample = None
            elif name == "software" and current_software is not None:
                software.append(current_software)
                current_software = None
            elif name == "referenceableParamGroup":
                current_group = None
            elif name == "instrumentConfiguration":
                current_ic = None
            elif name in ("source", "analyzer", "detector"):
                current_component = None

            if stack and stack[-1] == name:
                stack.pop()

    return {
        "versions": versions,
        "fileContent": file_content,
        "sourceFiles": source_files,
        "samples": samples,
        "software": software,
        "groups": groups,
        "icOrder": ic_order,
        "icParams": ic_params,
        "icRefs": ic_refs,
        "components": components,
        "processing": processing,
        "fileFormats": file_formats,
        "run": run_attrib,
    }


def _pick_format(formats: list[dict[str, str]]) -> str | None:
    """在 ``sourceFile`` 的 cvParam 里挑一条描述**文件格式**的。

    ``sourceFile`` 下同时写着 nativeID 格式、文件格式与 SHA-1；取第一条会把
    "Thermo nativeID format" 当成格式报出来。所以优先要名字里带 ``format``
    且不是 nativeID / 校验和的；都挑不出才退回第一条。
    """

    names = [param["name"] for param in formats if param["name"]]
    for name in names:
        lowered = name.lower()
        if "nativeid" in lowered or "sha-1" in lowered:
            continue
        if "format" in lowered:
            return name
    for name in names:
        if "nativeid" not in name.lower():
            return name
    return names[0] if names else None


def _software_name(entry: dict[str, Any]) -> dict[str, str] | None:
    """一条 ``<software>`` 记录；名称取它自己的 cvParam name。"""

    name = _text(entry.get("name"))
    identifier = _text(entry.get("id"))
    version = _text(entry.get("version"))
    label = name or identifier
    if not label:
        return None
    item: dict[str, str] = {"name": label}
    if version:
        item["version"] = version
    return item


#: 头里能说明"文件写了什么"的元素。空 ``acquisition`` 的提示必须按**实际存在哪些**来说，
#: 否则会把"元素在、但一项都没认出来"说成"文件没写"（实测踩点：两者同时出现过）。
_HEADER_PARTS: tuple[tuple[str, str], ...] = (
    ("icOrder", "instrumentConfiguration"),
    ("sourceFiles", "sourceFileList"),
    ("software", "softwareList"),
    ("samples", "sampleList"),
    ("fileContent", "fileContent"),
    ("processing", "dataProcessingList"),
)


def _present_header_parts(facts: dict[str, Any]) -> list[str]:
    """头里实际出现了哪些能承载采集元数据的元素。"""

    return [label for key, label in _HEADER_PARTS if facts.get(key)]


def _model_missing_note(ontology_note: str | None) -> str:
    """``instrumentConfiguration`` 在、但一个机型都没认出来时，说明是"读不出"。

    ``ontology_note`` 非空时不能断言"不属于机型子树"——那时根本没做成本体判定，
    只能报"按名称匹配没命中"，否则会与本体的提示互相矛盾。
    """

    if ontology_note:
        return (
            "机型没有读出来：instrumentConfiguration 在文件里，"
            "但按名称匹配没有命中；" + ontology_note
        )
    return (
        "机型没有读出来：instrumentConfiguration 在文件里，但其中没有可识别的机型参数"
        "（既不属于 MS:1000494 子树，也没有名为 instrument model 的参数）。"
    )


def _no_instrument_configuration_note() -> str:
    return (
        "文件头里没有 instrumentConfiguration，所以机型/电离/分析器这些键不出现——"
        "是文件没写这个元素，不是没读。"
    )


def _empty_acquisition_note(facts: dict[str, Any], ontology_note: str | None) -> str:
    """``acquisition`` 为空时的唯一一条提示：区分"元素在但没认出来"与"文件没写"。"""

    parts = _present_header_parts(facts)
    if parts:
        note = (
            f"文件头里确实有 {'、'.join(parts)}，但没有一项能识别成可用的采集元数据；"
            "这不是文件没写，是这些元素里没有可识别的字段。"
        )
        if ontology_note and facts.get("icOrder"):
            note = note + " 机型那一项：" + ontology_note
        return note
    return (
        "文件头里没有 instrumentConfiguration / sourceFileList / softwareList 这些元素，"
        "所以采集元数据是文件本身没写，不是读取失败。"
    )


def read_mzml_metadata(path: str | Path) -> dict[str, object]:
    """读一个 mzML 的文件头，返回 ``{acquisition, warnings}``。

    ``acquisition`` 只含文件里确实写了的字段；一个字段都读不到时它仍是空字典，
    并带一条说明原因的 warning —— "文件没写"与"我们没读"必须可区分。
    """

    target = Path(path)
    warnings: list[str] = []
    try:
        facts = _scan_header(target)
    except (ET.ParseError, OSError) as error:
        return {
            "acquisition": {},
            "warnings": [
                f"mzML 文件头无法解析（{type(error).__name__}: {error}），"
                "本文件的机型/电离方式等采集元数据没有读出来。",
            ],
        }

    provenance: dict[str, str] = {}
    acquisition: dict[str, object] = {}

    # -- 机型 / 序列号：IC 自己的 cvParam + 被引用的 param group -----------
    ic_param_sets: list[list[dict[str, str]]] = []
    for ic_id in facts["icOrder"]:
        params = list(facts["icParams"].get(ic_id, []))
        for reference in facts["icRefs"].get(ic_id, []):
            params.extend(facts["groups"].get(reference, []))
        ic_param_sets.append(params)
    all_ic_params = [param for params in ic_param_sets for param in params]

    candidate_accessions = [
        param["accession"]
        for param in all_ic_params
        if param["accession"].startswith("MS:")
        and param["name"].lower() != "instrument model"
    ]
    model_accessions, ontology_note = _model_accessions(
        candidate_accessions, facts["versions"].get("MS")
    )

    models: list[str] = []
    for param in all_ic_params:
        label = None
        if param["accession"] in model_accessions:
            label = param["name"]
        elif param["name"].lower() == "instrument model":
            label = param["value"] or param["name"]
        if label and label not in models:
            models.append(label)
    if models:
        acquisition["instrumentModel"] = models[0]
        if len(models) > 1:
            acquisition["instrumentModels"] = models
        provenance["instrumentModel"] = "mzml:instrumentConfiguration"

    serials = [
        param["value"]
        for param in all_ic_params
        if param["accession"] == _SERIAL and param["value"]
    ]
    if serials:
        acquisition["instrumentSerial"] = serials[0]
        provenance["instrumentSerial"] = "mzml:referenceableParamGroup"

    # -- 电离 / 分析器 / 检测器 ------------------------------------------
    ionization: list[str] = []
    analyzers: list[str] = []
    detectors: list[str] = []
    for component in facts["components"]:
        role = component["role"]
        for param in component["params"]:
            label = param["name"]
            lowered = label.lower()
            if role == "source":
                if _INLET_MARKER in lowered:
                    continue
                if any(marker in lowered for marker in _IONIZATION_MARKERS):
                    if label not in ionization:
                        ionization.append(label)
            elif role == "analyzer":
                if label and label not in analyzers:
                    analyzers.append(label)
            elif role == "detector":
                if label and label not in detectors:
                    detectors.append(label)
    if ionization:
        acquisition["ionization"] = ionization
        provenance["ionization"] = "mzml:instrumentConfiguration"
    if analyzers:
        acquisition["analyzers"] = analyzers
        provenance["analyzers"] = "mzml:instrumentConfiguration"
    if detectors:
        acquisition["detector"] = detectors[0]
        provenance["detector"] = "mzml:instrumentConfiguration"

    # -- 样品 / 软件 / 采集时间 / 文件内容 --------------------------------
    sample_names: list[str] = []
    for sample in facts["samples"]:
        if sample["name"]:
            sample_names.append(sample["name"])
        for param in sample["params"]:
            if param["name"].lower() == "sample name" and param["value"]:
                sample_names.append(param["value"])
    if sample_names:
        acquisition["sample"] = {"name": sample_names[0]}
        provenance["sample"] = "mzml:sampleList"

    software = [
        item for item in (_software_name(entry) for entry in facts["software"]) if item
    ]
    if software:
        acquisition["software"] = software
        provenance["software"] = "mzml:softwareList"

    acquired = _text(facts["run"].get("startTimeStamp"))
    if acquired:
        acquisition["acquiredAt"] = acquired
        provenance["acquiredAt"] = "mzml:run@startTimeStamp"

    content_names = [param["name"].lower() for param in facts["fileContent"]]
    if content_names:
        content: dict[str, object] = {}
        if any(_CENTROID in name for name in content_names):
            content["centroid"] = True
        if any(_PROFILE in name for name in content_names):
            content["profile"] = True
        if any(_TIC_CHROMATOGRAM in name for name in content_names):
            content["hasTicChromatogram"] = True
        # 文件自报的级数：`MS1 spectrum` 是 1；`MSn spectrum` 只说"≥2 级"、没说几级，
        # 记成 2 并在文档里注明；逐谱的真实级数由 `msLevels` 给出。
        levels: list[int] = []
        if any("ms1 spectrum" in name for name in content_names):
            levels.append(1)
        if any("msn spectrum" in name for name in content_names):
            levels.append(2)
        if levels:
            content["msLevelsDeclared"] = levels
        if content:
            acquisition["fileContent"] = content
            provenance["fileContent"] = "mzml:fileContent"

    source_files = [
        {key: entry[key] for key in ("name", "location") if entry[key]}
        for entry in facts["sourceFiles"]
    ]
    if source_files:
        acquisition["sourceFiles"] = source_files
        provenance["sourceFiles"] = "mzml:sourceFileList"
    default_ref = _text(facts["run"].get("defaultSourceFileRef"))
    if default_ref:
        for entry in facts["sourceFiles"]:
            if entry["id"] == default_ref:
                acquisition["defaultSourceFile"] = entry["name"]
                provenance["defaultSourceFile"] = "mzml:run@defaultSourceFileRef"
                break

    file_format = _pick_format(facts["fileFormats"])
    if file_format:
        acquisition["sourceFileFormat"] = file_format
        provenance["sourceFileFormat"] = "mzml:sourceFileList"

    processing = []
    for param in facts["processing"]:
        label = param["name"] or param["value"]
        if label and label not in processing:
            processing.append(label)
    if processing:
        acquisition["dataProcessing"] = processing
        provenance["dataProcessing"] = "mzml:dataProcessingList"

    if provenance:
        # `source` 只在真的读到东西时出现：一份什么元数据都没有的文件头，
        # 返回 `{}` 比返回一个只有 "source" 的空壳更能说明"什么都没读到"。
        acquisition = {"source": "mzml", **acquisition}
        acquisition["provenance"] = provenance
        # 机型这一项要单独交代：把"文件写了 IC 但没认出来"与"文件根本没写 IC"分开。
        if not models:
            if facts["icOrder"]:
                warnings.append(_model_missing_note(ontology_note))
            else:
                warnings.append(_no_instrument_configuration_note())
    else:
        warnings.append(_empty_acquisition_note(facts, ontology_note))
    return {"acquisition": acquisition, "warnings": warnings}
