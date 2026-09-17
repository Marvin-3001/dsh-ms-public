"""识别一个输入路径到底是什么厂商的什么格式。

**按内容判断，不按扩展名。** 这不是洁癖，是被真实文件逼出来的：

* Thermo 的 ``.raw`` 是**单文件**，Waters 的 MassLynx ``.raw`` 是**目录**——
  两者扩展名完全相同。
* Agilent 的 ``.d`` 与 Bruker 的 ``.d`` **都是目录**，但内部结构毫无重合
  （``AcqData/`` 对比 ``analysis.baf``/``acqu``/``fid``）。
* Sciex 的 ``.wiff`` 依赖同目录的 ``.wiff.scan`` 伴随文件。

所以这里返回的是「布局 + 厂商 + 是否可转换」，让上层据此选路，
而不是让各处零散地判断后缀。

当前**实际支持转换**的是安捷伦 ``.d`` 与 Thermo ``.raw``。
其余厂商只做到「认出来并明确说明暂不支持」——报一个准确的名字，
比笼统的 unsupported 有用得多。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# Thermo RAW 的文件头特征：0x01 0xA1 之后紧跟 UTF-16LE 的 "Finnigan"
# （Finnigan 是 Thermo 质谱业务的前身，这个魔数一直保留至今）。
THERMO_MAGIC = b"\x01\xa1"
THERMO_BRAND = "Finnigan"

# gzip 魔数，用于识别 .mzML.gz。
_GZIP_MAGIC = b"\x1f\x8b"
# 注意这些标记统一按小写比较（文件头也要先 lower），否则 "<mzML" 永远匹配不上。
_MZML_MARKERS = (b"<?xml", b"<mzml", b"<indexedmzml")

# 给用户看的支持范围说明，出现在所有「认出来了但做不了」的消息末尾。
SUPPORTED_SUMMARY = "当前支持：安捷伦 .d 目录、Thermo .raw 文件、mzML 文件。"

# 各厂商目录的判别性标志文件/子目录。
_AGILENT_MARKERS = ("AcqData",)
_BRUKER_MARKERS = ("analysis.baf", "acqu", "fid", "analysis.tsf")
_WATERS_MARKERS = ("_FUNC001.DAT", "_func001.dat", "_extern.inf")


@dataclass(frozen=True)
class SourceFormat:
    """一个输入路径被识别成的格式。

    :param vendor: 机器可读的厂商标识，如 ``thermo``/``agilent``/``mzml``。
    :param layout: ``file`` 或 ``directory``。
    :param label: 面向人的格式名。
    :param convertible: 本插件当前能否把它转成 mzML。
    :param detail: 识别依据或补充说明。
    :param warnings: 需要提醒调用方的问题。
    """

    vendor: str
    layout: str
    label: str
    convertible: bool
    detail: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def supported(self) -> bool:
        """是否属于本插件当前支持的输入。"""

        return self.convertible


def _read_head(path: Path, size: int = 512) -> bytes:
    """读文件开头若干字节；读不到就返回空。"""

    try:
        with path.open("rb") as handle:
            return handle.read(size)
    except OSError:
        return b""


def looks_like_thermo_raw(path: Path) -> bool:
    """判断一个文件是不是 Thermo RAW。

    同时要求魔数与品牌串：只靠两字节魔数容易误判，
    而 ``Finnigan`` 是 UTF-16LE 编码、位于紧跟魔数之后的位置，判别力很强。
    """

    if not path.is_file():
        return False
    head = _read_head(path, 64)
    if len(head) < 10 or not head.startswith(THERMO_MAGIC):
        return False
    return THERMO_BRAND in head[2:].decode("utf-16-le", errors="ignore")


def looks_like_mzml_file(path: Path) -> bool:
    """判断一个文件是不是（可能是 gzip 压缩的）mzML。"""

    if not path.is_file():
        return False
    head = _read_head(path, 4096)
    if not head:
        return False
    if head.startswith(_GZIP_MAGIC):
        return True
    return any(marker in head.lower() for marker in _MZML_MARKERS)

def _directory_vendor(path: Path) -> tuple[str, str] | None:
    """按目录内的标志物判断厂商，返回 ``(vendor, detail)``。"""

    names = {item.name for item in path.iterdir()}
    lowered = {name.lower() for name in names}

    if any(marker in names for marker in _AGILENT_MARKERS):
        return "agilent", "目录内含 AcqData/"
    if any(marker.lower() in lowered for marker in _BRUKER_MARKERS):
        return "bruker", "目录内含 Bruker Compass 标志文件"
    if any(marker.lower() in lowered for marker in _WATERS_MARKERS):
        return "waters", "目录内含 MassLynx 数据文件"
    return None


def detect_source_format(source: str | Path) -> SourceFormat:
    """识别输入路径的格式。

    :param source: 文件或目录路径。
    :returns: 识别结果；无法识别时 ``vendor`` 为 ``unknown``、``convertible`` 为 False。
    :raises FileNotFoundError: 路径不存在。
    """

    path = Path(source).expanduser()
    if not path.exists():
        raise FileNotFoundError(str(path))

    if path.is_dir():
        identified = _directory_vendor(path)
        if identified is None:
            return SourceFormat(
                vendor="unknown",
                layout="directory",
                label="未知目录",
                convertible=False,
                detail="目录内没有识别出已知厂商的标志文件",
                warnings=["无法判断这是哪种厂商数据；如果是 Waters .raw，应包含 _FUNC001.DAT。"],
            )
        vendor, detail = identified
        label = {
            "agilent": "Agilent MassHunter .d",
            "bruker": "Bruker Compass .d",
            "waters": "Waters MassLynx .raw（目录）",
        }.get(vendor, vendor)
        convertible = vendor == "agilent"
        warnings = [] if convertible else [f"{label} 的转换尚未实现，当前只支持安捷伦 .d 与 Thermo .raw。"]
        return SourceFormat(
            vendor=vendor,
            layout="directory",
            label=label,
            convertible=convertible,
            detail=detail,
            warnings=warnings,
        )

    # 以下都是单文件。
    if looks_like_thermo_raw(path):
        return SourceFormat(
            vendor="thermo",
            layout="file",
            label="Thermo RAW",
            convertible=True,
            detail="文件头为 0x01A1 + UTF-16LE \"Finnigan\"",
        )

    if looks_like_mzml_file(path):
        return SourceFormat(
            vendor="mzml",
            layout="file",
            label="mzML",
            convertible=False,  # 不需要转换，直接可读
            detail="文件头是 XML / gzip(mzML)",
        )

    suffix = path.suffix.lower()
    if suffix == ".d":
        # 常见误用：把 .d 当成文件传进来。安捷伦/Bruker 的 .d 都是目录。
        return SourceFormat(
            vendor="unknown",
            layout="file",
            label="名为 .d 的文件",
            convertible=False,
            detail="扩展名是 .d，但它是一个文件；厂商的 .d 原始数据是目录",
            warnings=[
                "安捷伦与 Bruker 的 .d 都是**目录**，请把路径指向那个目录。"
                "如果这份数据其实已经转成了 mzML，请直接给 .mzML 文件。",
            ],
        )
    if suffix == ".wiff":
        return SourceFormat(
            vendor="sciex",
            layout="file",
            label="Sciex WIFF",
            convertible=False,
            detail="按扩展名识别",
            warnings=["Sciex WIFF 的转换尚未实现，当前只支持安捷伦 .d 与 Thermo .raw。"],
        )
    if suffix == ".raw":
        return SourceFormat(
            vendor="unknown",
            layout="file",
            label="未知 .raw",
            convertible=False,
            detail="扩展名是 .raw，但文件头不是 Thermo RAW 的魔数",
            warnings=[
                "这个 .raw 文件不是 Thermo RAW。若它来自 Waters，MassLynx 的 .raw 是"
                "**目录**而不是文件，请确认路径指向那个目录。",
            ],
        )

    return SourceFormat(
        vendor="unknown",
        layout="file",
        label="未知文件",
        convertible=False,
        detail=f"扩展名 {suffix or '(无)'}，且内容不匹配已知格式",
        warnings=["无法判断这是哪种厂商数据。"],
    )


def unsupported_message(
    source: str | Path, source_format: SourceFormat, action: str = "转换"
) -> str:
    """拼出「认出来了但做不了」的完整说明。

    把识别依据与 warnings 一并带上：调用方最需要知道的就是
    **它到底是什么**，以及下一步该怎么做。
    """

    parts = [f"{source} 被识别为「{source_format.label}」，当前不支持{action}。"]
    if source_format.detail:
        parts.append(f"识别依据：{source_format.detail}。")
    parts.extend(str(item) for item in source_format.warnings)
    parts.append(SUPPORTED_SUMMARY)
    return "".join(parts)
