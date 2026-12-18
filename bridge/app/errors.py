"""One error envelope for every failure path.

The contract fixes the shape::

    {"error": {"code": "...", "message": "...", "retryable": true|false}}

The six codes in ``docs/wecom-p0-taskboard.md`` section 1.3 are the contract
vocabulary. A few transport-level codes are added on top (``unauthorized``,
``bad_request``, ``not_found``, ``resource_missing``, ``file_too_large``,
``internal_error``) because the bridge must also answer for malformed requests
and unknown routes without inventing a different body shape. Every code is
listed in ``bridge/README.md``.

Nothing here may leak a traceback or a driver's internal exception text to the
caller: unexpected failures are logged server-side and answered with a short,
generic message.
"""
from __future__ import annotations

import logging
from typing import Any, Sequence

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("bridge")

#: code -> (http status, retryable). Kept as documentation + a single source of
#: truth for the envelope and for tests.
ERROR_CODES: dict[str, tuple[int, bool]] = {
    # frozen contract v1 (taskboard 1.3)
    "logged_out": (401, False),
    "client_not_running": (503, True),
    "ui_not_found": (500, True),
    "send_failed": (502, False),
    "capability_unsupported": (400, False),
    "rate_limited": (429, True),
    # transport / request-level extensions
    "unauthorized": (401, False),
    # ``bad_request`` is normally 400; it is also used with HTTP 409 when a
    # ``client_msg_id`` is reused across /v1/send and /v1/send-file.
    "bad_request": (400, False),
    "not_found": (404, False),
    "resource_missing": (404, False),
    "file_too_large": (413, False),
    "internal_error": (500, True),
}


class BridgeError(Exception):
    """A contract error: code, message, HTTP status and retryability."""

    __slots__ = ("code", "message", "status_code", "retryable", "retry_after")

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int,
        retryable: bool,
        *,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after

    # ------------------------------------------------------------ factories
    @classmethod
    def unauthorized(cls, message: str = "X-Relay-Token 缺失或不匹配") -> "BridgeError":
        return cls("unauthorized", message, 401, False)

    @classmethod
    def logged_out(
        cls, message: str = "企微客户端未登录（需要在通道机上扫码）"
    ) -> "BridgeError":
        return cls("logged_out", message, 401, False)

    @classmethod
    def client_not_running(
        cls, message: str = "企微客户端未运行或不可达"
    ) -> "BridgeError":
        return cls("client_not_running", message, 503, True)

    @classmethod
    def ui_not_found(cls, message: str = "客户端界面元素未找到") -> "BridgeError":
        return cls("ui_not_found", message, 500, True)

    @classmethod
    def send_failed(cls, message: str = "发送失败") -> "BridgeError":
        return cls("send_failed", message, 502, False)

    @classmethod
    def capability_unsupported(
        cls, message: str = "当前 driver 不支持该能力"
    ) -> "BridgeError":
        return cls("capability_unsupported", message, 400, False)

    @classmethod
    def rate_limited(
        cls, message: str = "触发限速，请稍后重试", *, retry_after: int = 1
    ) -> "BridgeError":
        return cls("rate_limited", message, 429, True, retry_after=retry_after)

    @classmethod
    def bad_request(cls, message: str = "请求参数不合法") -> "BridgeError":
        return cls("bad_request", message, 400, False)

    @classmethod
    def conflict(
        cls, message: str = "client_msg_id 已用于另一种发送端点"
    ) -> "BridgeError":
        """409: the same ``client_msg_id`` was used for ``/v1/send`` vs ``/v1/send-file``."""
        return cls("bad_request", message, 409, False)

    @classmethod
    def not_found(cls, message: str = "接口不存在") -> "BridgeError":
        return cls("not_found", message, 404, False)

    @classmethod
    def resource_missing(
        cls, message: str = "消息或资源不存在"
    ) -> "BridgeError":
        return cls("resource_missing", message, 404, False)

    @classmethod
    def file_too_large(cls, message: str = "文件超过大小上限") -> "BridgeError":
        return cls("file_too_large", message, 413, False)

    @classmethod
    def internal_error(
        cls, message: str = "bridge 内部错误（详情见通道机日志）"
    ) -> "BridgeError":
        return cls("internal_error", message, 500, True)


def error_envelope(error: BridgeError) -> dict[str, Any]:
    return {
        "error": {
            "code": error.code,
            "message": error.message,
            "retryable": bool(error.retryable),
        }
    }


def _json_error(error: BridgeError, *, headers: dict[str, str] | None = None) -> JSONResponse:
    response_headers: dict[str, str] = {"Cache-Control": "no-store"}
    if error.retry_after is not None:
        response_headers["Retry-After"] = str(int(error.retry_after))
    if headers:
        response_headers.update(headers)
    return JSONResponse(
        status_code=error.status_code,
        content=error_envelope(error),
        headers=response_headers,
    )


def install_exception_handlers(app: FastAPI) -> None:
    """Register the envelope for every exception class FastAPI may raise."""

    @app.exception_handler(BridgeError)
    async def _handle_bridge_error(_: Request, exc: BridgeError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.warning("bridge error %s: %s", exc.code, exc.message)
        return _json_error(exc)

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # FastAPI 0.116's RequestValidationError.errors() takes no
        # include_input/include_url kwargs, so project only type/loc here:
        # input values and URLs never reach the response or the logs.
        message = _validation_message(exc.errors())
        return _json_error(BridgeError.bad_request(message))

    @app.exception_handler(ValidationError)
    async def _handle_validation(_: Request, exc: ValidationError) -> JSONResponse:
        # A payload produced by a driver did not match the frozen schema: that
        # is a bridge defect, not a client error, and must not leak internals.
        # Log only type/loc, never the offending input value.
        logger.error(
            "bridge produced an invalid payload: %s", _validation_message(exc.errors())
        )
        return _json_error(BridgeError.internal_error("bridge 返回了不符合契约的数据"))

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        _: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        if exc.status_code == 404:
            error = BridgeError.not_found()
        elif exc.status_code < 500:
            error = BridgeError.bad_request(str(exc.detail or "请求不合法"))
        else:
            error = BridgeError.internal_error()
        return _json_error(error, headers=dict(exc.headers or {}))

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "bridge unhandled exception on %s: %r", request.url.path, exc, exc_info=exc
        )
        return _json_error(BridgeError.internal_error())


def _validation_message(errors: Sequence[Any]) -> str:
    """A short, secret-free summary of the first few validation failures.

    Deliberately keeps only ``loc`` and ``type``: no input value, no pydantic
    message (which can echo an enum value), no documentation URL.
    """
    if not errors:
        return "请求参数不合法"
    parts: list[str] = []
    for error in list(errors)[:3]:
        if not isinstance(error, dict):
            continue
        location = ".".join(str(part) for part in error.get("loc") or ())[:120]
        kind = str(error.get("type") or "invalid")[:64]
        parts.append(f"{location or 'body'}: {kind}")
    if not parts:
        return "请求参数不合法"
    return ("请求参数不合法: " + "; ".join(parts))[:300]


__all__ = [
    "BridgeError",
    "ERROR_CODES",
    "error_envelope",
    "install_exception_handlers",
]
