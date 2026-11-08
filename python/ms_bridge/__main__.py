"""逐行 JSON worker：从 stdin 读一个请求对象，向 stdout 写一个响应对象。

协议（与 dsh-chem 的 bridge 保持一致）：

请求 ``{"id": <any>, "op": "<name>", "args": {...}}``
响应 ``{"id": <any>, "ok": true, "value": {...}}``
或   ``{"id": <any>, "ok": false, "error": {"code": ..., "message": ...}}``

任何一行的处理失败都只影响该行，worker 不会因为一次坏请求而退出。
"""

from __future__ import annotations

import contextlib
import json
import sys
from typing import Any

from .ops import OPERATIONS


def _emit(payload: dict[str, Any]) -> None:
    """写出一帧响应并立即 flush。"""

    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=_json_default) + "\n")
    sys.stdout.flush()


def _json_default(value: Any) -> Any:
    """兜底序列化：numpy 标量、数组等。"""

    item = getattr(value, "item", None)
    if callable(item):
        return item()
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def _dispatch(request: Any) -> dict[str, Any]:
    """执行一个已解码的请求并构造响应帧。"""

    if not isinstance(request, dict):
        return {
            "id": None,
            "ok": False,
            "error": {"code": "BAD_FRAME", "message": "请求必须是一个 JSON 对象。"},
        }

    request_id = request.get("id")
    operation = request.get("op")
    args = request.get("args")
    if not isinstance(args, dict):
        args = {}

    handler = OPERATIONS.get(operation) if isinstance(operation, str) else None
    if handler is None:
        return {
            "id": request_id,
            "ok": False,
            "error": {
                "code": "UNKNOWN_OP",
                "message": f"未知操作：{operation!r}；可用操作：{sorted(OPERATIONS)}",
            },
        }

    try:
        return {"id": request_id, "ok": True, "value": handler(args)}
    except Exception as error:  # noqa: BLE001 - 单个缺陷不该终止整个 worker
        code = getattr(error, "code", None) or "INTERNAL"
        message = getattr(error, "message", None) or f"{type(error).__name__}: {error}"
        return {"id": request_id, "ok": False, "error": {"code": code, "message": message}}


def main() -> int:
    """持续服务直到 stdin 关闭。"""

    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            request = json.loads(stripped)
        except json.JSONDecodeError as error:
            _emit(
                {
                    "id": None,
                    "ok": False,
                    "error": {"code": "BAD_JSON", "message": str(error)},
                }
            )
            continue
        # **stdout 是本协议的唯一通道**：第三方库的 print 会把帧打坏，而上游只能看到
        # "worker 写了一行不是 JSON 的东西"——真实的告警内容反而丢了。
        # 实测：pymzML 对没有 index 的 mzML 会 print("[Warning] Not index found …")，
        # 一次打开能打两条（构造时一次、迭代结束重开时一次），足以让 worker 被判协议违约并重启。
        # 所以把处理过程里的一切 stdout 都改道 stderr；只有 _emit 恢复原样。
        with contextlib.redirect_stdout(sys.stderr):
            response = _dispatch(request)
        _emit(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
