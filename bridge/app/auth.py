"""``X-Relay-Token`` authentication and request-body size enforcement.

Two independent layers:

1. **ASGI middleware** (``install_v1_guard``) runs before the router — and
   therefore before request-body parsing. It rejects a missing/wrong token with
   the contract envelope, and pre-checks ``Content-Length`` so an oversized
   upload is answered with 413 without reading the body. This also means a
   malformed body plus a bad token always yields 401, not 400.
2. **Router dependency** (``require_relay_token``) is the second line of defence
   for every ``/v1`` route, in case a future route is mounted outside the
   middleware's path prefix.

``BodySizeLimitMiddleware`` closes the ``Content-Length`` hole (R6/F5): the
middleware wraps the downstream ``receive`` callable, so **every body byte the
application actually reads** is counted (chunked, no ``Content-Length``, or a
lying one) and reading stops with ``413 file_too_large`` the moment the budget
is exceeded. A request whose route never reads a body (e.g. a GET) is not
counted here and therefore not rejected by this middleware: the leftover body is
bounded by the ASGI server's high-water mark (uvicorn/h11 pauses at ~64 KiB) and
closed with the connection, not buffered by the bridge (G2 pins this contract
with a GET+large-body test). Mounted **inside** the auth guard so a missing
token still gets 401 before any body byte is read.

The comparison uses ``hmac.compare_digest`` on bytes so a wrong token cannot be
recovered through timing, and a missing header is treated exactly like a wrong
one.
"""
from __future__ import annotations

import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Settings
from .errors import BridgeError, error_envelope
from .service import constant_time_token_matches, upload_content_length_limit

TOKEN_HEADER = "X-Relay-Token"


async def require_relay_token(request: Request) -> None:
    settings = request.app.state.settings
    provided = request.headers.get(TOKEN_HEADER) or ""
    if not constant_time_token_matches(provided, settings.token):
        raise BridgeError.unauthorized()


def _reject(error: BridgeError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        content=error_envelope(error),
        headers={"Cache-Control": "no-store"},
    )


class BodySizeLimitMiddleware:
    """Count the request-body bytes the app reads; abort on overflow (R6/F5/G2).

    The ``Content-Length`` pre-check in ``install_v1_guard`` is a **fast fail**
    only: a malformed/chunked client can declare nothing, declare too little, or
    lie outright. This middleware wraps the downstream ``receive`` callable for
    every ``/v1`` request, adds each ASGI ``http.request`` body chunk the app
    pulls to a running total, and the first chunk that pushes the total past
    ``BRIDGE_MAX_FILE_BYTES + multipart margin`` aborts the read.

    Scope of the guarantee (G2): only bytes the application actually reads are
    counted. A handler that never consumes the body (for example a GET) is not
    turned into a 413 here; the unread body stays bounded by the ASGI server's
    high-water mark and is discarded with the connection. This is why a GET with
    a large body still returns its normal 200 (pinned by a test) instead of the
    bridge claiming a body-size check it never performs.

    Nothing is buffered: the wrapper is pass-through on the happy path (no
    second copy of a multipart upload in memory), and the body is simply no
    longer pulled once the limit is crossed. The HTTP layer still answers the
    contract `413 file_too_large` envelope after the downstream body-parse error
    unwinds; the downstream error response is swallowed so the client only sees
    the 413.

    Mount it **before** (i.e. inside) the auth guard: a request with a bad token
    then gets 401 without a single body byte being pulled.
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self._settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if not (path.startswith("/v1/") or path == "/v1"):
            await self.app(scope, receive, send)
            return

        limit = upload_content_length_limit(self._settings)
        received = 0
        overflow = False
        response_started = False

        async def counted_receive() -> Message:
            nonlocal received, overflow
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    overflow = True
                    raise BridgeError.file_too_large(
                        f"请求体超过上限（{limit} 字节，含 multipart 余量）"
                    )
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if overflow:
                # Downstream turned the aborted body read into an error
                # response (FastAPI maps body-parse failures to 400). Swallow it
                # and answer the contract 413 below instead.
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except BridgeError:
            if not overflow:
                raise
        if overflow and not response_started:
            await self._send_too_large(
                send,
                f"请求体超过上限（{limit} 字节，含 multipart 余量）",
            )

    @staticmethod
    async def _send_too_large(send: Send, message: str) -> None:
        body = json.dumps(
            error_envelope(BridgeError.file_too_large(message)),
            ensure_ascii=False,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send(
            {"type": "http.response.body", "body": body, "more_body": False}
        )


def install_v1_guard(app: FastAPI, settings: Settings) -> None:
    """Register the /v1-only auth + upload-size guard middleware."""

    @app.middleware("http")
    async def _v1_guard(request: Request, call_next):  # noqa: ANN001
        if request.url.path.startswith("/v1/") or request.url.path == "/v1":
            provided = request.headers.get(TOKEN_HEADER) or ""
            if not constant_time_token_matches(provided, settings.token):
                return _reject(BridgeError.unauthorized())
            declared = request.headers.get("content-length")
            if declared:
                try:
                    length = int(declared)
                except ValueError:
                    length = 0
                limit = upload_content_length_limit(settings)
                if length > limit:
                    return _reject(
                        BridgeError.file_too_large(
                            f"请求体超过上限（{limit} 字节，含 multipart 余量）"
                        )
                    )
        return await call_next(request)


__all__ = [
    "TOKEN_HEADER",
    "BodySizeLimitMiddleware",
    "install_v1_guard",
    "require_relay_token",
]
