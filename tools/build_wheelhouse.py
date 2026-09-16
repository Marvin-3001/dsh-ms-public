"""从 pip 的 HTTP 缓存还原 wheel，并重建符合 PEP 427 的文件名。

缓存里的 blob 只按哈希存放，原始文件名已丢失，但 wheel 内部的
``<dist>.dist-info/WHEEL`` 记录了它自己的 Tag，据此可以重建文件名，
并把不匹配当前解释器（cp311 / win_amd64）的轮子过滤掉。
"""
import io
import sys
import zipfile
from pathlib import Path

WANTED = ("pymzml", "regex", "numpy")
PY_TAGS = ("cp311", "py3", "py2.py3")
ABI_OK = ("cp311", "abi3", "none")
PLATFORM_OK = ("win_amd64", "any")

cache = Path.home() / "AppData" / "Local" / "pip" / "cache"
wheelhouse = Path(sys.argv[1])
wheelhouse.mkdir(parents=True, exist_ok=True)


def compatible(tag: str) -> bool:
    parts = tag.split("-")
    if len(parts) != 3:
        return False
    py, abi, plat = parts
    return (
        any(py.startswith(t) for t in PY_TAGS)
        and abi in ABI_OK
        and plat in PLATFORM_OK
    )


saved = []
skipped = []
for path in cache.rglob("*"):
    if not path.is_file() or path.stat().st_size < 50_000:
        continue
    try:
        blob = path.read_bytes()
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            names = zf.namelist()
            meta = [n for n in names if n.endswith(".dist-info/METADATA")]
            if not meta:
                continue
            stem = meta[0].split(".dist-info")[0].split("/")[0]  # 例如 numpy-2.4.3
            if not any(stem.lower().startswith(w) for w in WANTED):
                continue
            wheel_meta = f"{stem}.dist-info/WHEEL"
            tags = []
            if wheel_meta in names:
                for line in zf.read(wheel_meta).decode("utf-8", "replace").splitlines():
                    if line.startswith("Tag:"):
                        tags.append(line.split(":", 1)[1].strip())
    except (zipfile.BadZipFile, OSError, KeyError):
        continue

    chosen = next((t for t in tags if compatible(t)), None)
    if chosen is None:
        skipped.append((stem, tags[:2]))
        continue

    if "-" not in stem:
        continue
    name, version = stem.rsplit("-", 1)
    filename = f"{name.replace('-', '_')}-{version}-{chosen}.whl"
    target = wheelhouse / filename
    if not target.exists():
        target.write_bytes(blob)
    saved.append((stem, chosen, round(len(blob) / 1024 / 1024, 2), filename))

for stem, tag, size, filename in sorted(saved):
    print(f"{stem:<22} {tag:<24} {size:>6} MB -> {filename}")
print(f"saved {len(saved)} compatible wheels")
for stem, tags in skipped:
    print(f"  skipped (incompatible): {stem} tags={tags}")
