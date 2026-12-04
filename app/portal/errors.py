"""Portal 契约错误：HTTP 错误体统一为 {"error":{"code","message"}}。"""

from __future__ import annotations

from typing import Any, Dict


class PortalError(Exception):
    """携带契约错误码与 HTTP 状态码的业务异常。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = str(code or "E_INTERNAL")
        self.message = str(message or "请求失败")
        self.status = int(status or 400)

    def payload(self) -> Dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}


def not_found(message: str = "资源不存在", code: str = "E_NOT_FOUND") -> PortalError:
    """构造 404 错误。"""
    return PortalError(code, message, 404)
