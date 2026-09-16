"""输出目录与路径约定。

约定（与使用者的选择保持一致）：

* mzML 与派生 CSV 一律写到 ``<output_dir>``；未显式给出时用
  ``<当前工作目录>/output``。
* 每个源数据在 ``<output_dir>/<源名>/`` 下有自己的派生文件目录，
  避免不同样品互相覆盖。
"""

from __future__ import annotations

from pathlib import Path
import re

DEFAULT_OUTPUT_DIR_NAME = "output"

# Windows 文件名里不允许出现的字符；安捷伦样品名里常有空格与加号，一并压平。
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def resolve_output_dir(output_dir: str | Path | None) -> Path:
    """把输出目录参数解析成绝对路径。

    :param output_dir: 用户给的目录；None 表示用当前工作目录下的默认目录。
    :returns: 绝对路径（不保证已存在）。
    """

    if output_dir is None or str(output_dir).strip() == "":
        return (Path.cwd() / DEFAULT_OUTPUT_DIR_NAME).resolve()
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
    """给一个源数据（``.d`` 目录或 mzML 文件）取稳定的派生文件目录名。"""

    return safe_name(Path(source).stem or Path(source).name)


def derived_dir(output_dir: str | Path | None, source: str | Path) -> Path:
    """返回某个源数据存放派生 CSV 的目录（自动创建）。"""

    return ensure_dir(resolve_output_dir(output_dir) / source_key(source))
