"""本插件所有可预期失败的统一异常类型。"""

from __future__ import annotations


class MsError(Exception):
    """带机器可读错误码的插件异常。

    错误码用于让上层（bridge / 工具层）区分「用户输入不对」和「环境缺东西」，
    从而给出不同的修复建议，而不是把 traceback 直接抛给模型。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        """转成 JSON 可序列化的响应体。"""

        return {"code": self.code, "message": self.message}
