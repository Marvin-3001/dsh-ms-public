"""输出目录与路径约定。

约定（三个插件共用一套布局）：

* 一律写到 ``<会话工作区>/output/<插件名>/``：``output/`` 是一个工作区里所有插件产物的
  总根，每个插件在它下面有自己的同名子目录，``dsh-ms`` 用 ``output/dsh-ms``。
  会话工作区由 JS 层解析并作为 ``outputDir`` 显式传下来，所以本模块把拿到的值**当作最终目录**，
  不再往下加任何一层。
* 未显式给出 ``outputDir`` 时（只可能发生在"这次调用不属于任何会话"），用
  ``<当前工作目录>/output/dsh-ms``。
* 每个源数据在 ``<output_dir>/<源名>_<路径摘要>/`` 下有自己的派生文件目录。
  目录名里的摘要不是装饰：**它才是身份**，见 :func:`derived_dir`。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re

#: 工作区里所有插件产物的总根名。三个插件共用，各自在它下面占一个子目录。
DEFAULT_OUTPUT_ROOT_NAME = "output"

#: 本插件在输出根下的目录名，与插件包名、工具名前缀一致。
PLUGIN_OUTPUT_SUBDIR = "dsh-ms"

# Windows 文件名里不允许出现的字符；安捷伦样品名里常有空格与加号，一并压平。
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def default_output_dir() -> Path:
    """无 ``outputDir`` 时的默认位置：``<当前工作目录>/output/dsh-ms``。

    只覆盖"这次调用不属于任何会话"这一档（例如直接用 CLI 驱动 worker）。
    会话内调用时 JS 层总会把 ``<会话工作区>/output/dsh-ms`` 显式传下来。
    """

    return (Path.cwd() / DEFAULT_OUTPUT_ROOT_NAME / PLUGIN_OUTPUT_SUBDIR).resolve()


def resolve_output_dir(output_dir: str | Path | None) -> Path:
    """把输出目录参数解析成绝对路径。

    传进来的值就是**本插件的产物根**，原样使用，不再追加插件名或其他层级。

    :param output_dir: 用户/JS 层给的目录；None 或空表示用 :func:`default_output_dir`。
    :returns: 绝对路径（不保证已存在）。
    """

    if output_dir is None or str(output_dir).strip() == "":
        return default_output_dir()
    return Path(output_dir).expanduser().resolve()


def ensure_dir(path: str | Path) -> Path:
    """创建目录（含父目录）并返回它。"""

    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def safe_name(value: str) -> str:
    """把任意字符串压成可用作文件名/目录名的形式。"""

    cleaned = _UNSAFE_NAME.sub("_", value).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "unnamed"


def source_key(source: str | Path) -> str:
    """给一个源数据（``.d`` 目录或 mzML 文件）取**可读**的派生文件目录名前缀。"""

    return safe_name(Path(source).stem or Path(source).name)


def path_digest(path: str | Path) -> str:
    """路径的短摘要（sha1 前 8 位十六进制）。

    与 :func:`ms_reader.converter.mzml_output_path` 在撞名时用的后缀同一套命名法，
    便于两处产物互相对照。**传入前请自行规范化**（通常是已 ``resolve()` 的绝对路径）：
    本函数刻意不做 ``resolve()``，一次 208 µs，比摘要本身贵两个数量级。
    """

    return hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:8]


def derived_dir(output_dir: str | Path | None, source: str | Path) -> Path:
    """返回某个源数据存放派生 CSV 的目录（自动创建）。

    目录名是 ``<stem>_<路径摘要>``。**摘要不能省，它才是身份。**

    ``source`` 是 mzML 路径，而 mzML 的命名只由「源数据上一级目录名 + 文件名」
    决定（见 :func:`ms_reader.converter.mzml_output_path`），所以**同一个源转两次
    到不同 outputDir**（例如分别用 vendor / cwt 峰检测）会得到**完全同名**的 mzML。
    派生目录若只按名字归并，这两份数据的 CSV 就会互相覆盖——实测发生过：
    一份质心化的 ``scans.csv`` 被 profile 版覆盖。

    为什么用"绝对路径的摘要"，而不是文件名或内容指纹：

    * **文件名**不唯一（见上），且 ``safe_name`` 还会把不同字符压成同一个名字；
    * **内容指纹**（size/mtime）会在每次重转后换目录，路径碎片化；
    * **绝对路径**是入参的纯函数，且对重转稳定：同一份 mzML 永远得到同一个目录，
      删掉目录再算也还是它。
    """

    source_path = Path(source).expanduser()
    if not source_path.is_absolute():
        source_path = source_path.resolve()
    stem = source_key(source_path)
    return ensure_dir(resolve_output_dir(output_dir) / f"{stem}_{path_digest(source_path)}")
