"""把输出里的本机路径换成 ``<redacted:文件名>``。

**边界（刻意的取舍）**：

* **脱敏"数据描述"字段**：``sample`` / ``sampleFields`` 里的路径、
  ``acquisition.sourceFilesLocation`` 与 ``sourceFiles[].location``、以及方法快照
  ``.method.json`` 的 ``source``。这些是数据内容，会被抄进论文与图表。
* **工作流路径不动**：``path`` / ``outputDir`` / ``cachedMzml.path`` / ``csvPath`` /
  ``methodJsonPath`` 等是"下一步把哪个文件交给哪个工具"的句柄；脱掉会让链断掉，
  而且它们本来就是调用方自己给的。
* **只换目录、保留文件名**：``C:\\data\\Methods\\method.m`` → ``<redacted:method.m>``。
  方法名/数据文件名是审计要用的信息，目录（以及里面的用户名、客户名）才是要脱的。

**不猜**：只有**整值**看起来就是一条绝对路径时才替换。值里嵌着路径（例如
"见 D:\\x\\y"）不硬改——那会把一句话改成半句。
"""

from __future__ import annotations

import re

#: 绝对路径的几种真实写法：Windows 盘符、UNC、POSIX 绝对、以及 ``file://`` URI。
_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/|file://)", re.IGNORECASE)


def looks_like_path(value: str) -> bool:
    """整值是一条绝对路径吗（盘符 / UNC / POSIX / ``file://``）。"""

    return bool(_ABSOLUTE.match(value.strip()))


def redact_path(value: str) -> str:
    """``C:\\data\\methods\\method.m`` → ``<redacted:method.m>``；``file:///E:/x/AcqData`` → ``<redacted:AcqData>``。"""

    text = value.strip()
    if text.lower().startswith("file://"):
        text = text[7:]
    name = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return f"<redacted:{name}>" if name else "<redacted>"


def _redact_mapping(container: dict[str, object]) -> None:
    for field, value in list(container.items()):
        if isinstance(value, str) and looks_like_path(value):
            container[field] = redact_path(value)


def redact_metadata(result: dict[str, object]) -> dict[str, object]:
    """就地把一份 probe 结果里的数据路径脱敏（工作流路径不动）。"""

    for key in ("sample", "sampleFields"):
        container = result.get(key)
        if isinstance(container, dict):
            _redact_mapping(container)

    acquisition = result.get("acquisition")
    if isinstance(acquisition, dict):
        location = acquisition.get("sourceFilesLocation")
        if isinstance(location, str) and looks_like_path(location):
            acquisition["sourceFilesLocation"] = redact_path(location)
        source_files = acquisition.get("sourceFiles")
        if isinstance(source_files, list):
            for item in source_files:
                if not isinstance(item, dict):
                    continue
                item_location = item.get("location")
                if isinstance(item_location, str) and looks_like_path(item_location):
                    item["location"] = redact_path(item_location)
    return result
