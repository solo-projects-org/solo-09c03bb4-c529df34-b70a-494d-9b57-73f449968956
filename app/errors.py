"""业务异常与统一错误响应。"""

from __future__ import annotations

from typing import Any, Optional


class ApiError(Exception):
    """携带 HTTP 状态码与机器可读错误码的业务异常。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.extra = extra or {}
