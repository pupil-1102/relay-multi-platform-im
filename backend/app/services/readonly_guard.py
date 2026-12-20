from __future__ import annotations

"""Read-only guard for judge / demo access.

Relay has no role model: every authenticated session can rewrite platform
credentials, unbind identities, change the password or delete conversations.
Handing a reviewer the operator account therefore also hands them the ability
to break the demo mid-review.

This middleware closes exactly that gap without introducing a permission
system: the account named in ``READONLY_MODE_ACCOUNT`` keeps full read access
and may still send messages (that is the capability being demonstrated), but
destructive and credential-changing endpoints are rejected with 403.
"""

import logging
from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ..config import Settings

logger = logging.getLogger(__name__)

# (method, path prefix) pairs that a read-only reviewer must not reach.
# Matched on the raw path so it does not depend on route registration order.
_BLOCKED: tuple[tuple[str, str], ...] = (
    ("PUT", "/api/platforms/"),      # rewrite platform credentials / disable a channel
    ("DELETE", "/api/platforms/"),   # reset config to environment defaults
    ("DELETE", "/api/auth/accounts/"),  # unbind a platform identity (drops tokens)
    ("POST", "/api/auth/password"),  # change the operator password
    ("POST", "/api/auth/logout"),    # dropping the shared session mid-review
    ("DELETE", "/api/conversations/"),  # delete conversations
    ("POST", "/api/auth/register"),
    ("POST", "/api/auth/dingtalk/dws/start"),   # rebind the dws login
    ("POST", "/api/auth/dingtalk/dws/cancel"),
    # Auto-reply rules (and their attachment upload) are deliberately NOT
    # blocked: the operator asked for the admin/demo account to be able to
    # create and edit auto-reply rules instead of being read-only there.
)


def _is_blocked(method: str, path: str) -> bool:
    for blocked_method, prefix in _BLOCKED:
        if method == blocked_method and path.startswith(prefix):
            return True
    return False


class ReadonlyGuardMiddleware(BaseHTTPMiddleware):
    """Reject destructive calls when the caller is the read-only account."""

    def __init__(self, app, settings: Settings) -> None:
        super().__init__(app)
        self.settings = settings

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable]
    ) -> object:
        if not self.settings.readonly_mode:
            return await call_next(request)

        target = (self.settings.readonly_mode_account or "").strip().lower()
        if not target:
            # Enabled without naming an account would silently lock everyone
            # out of platform config, so refuse to enforce it.
            return await call_next(request)

        if not _is_blocked(request.method, request.url.path):
            return await call_next(request)

        # Resolve the caller from the session cookie. Imported lazily to keep
        # this module free of a services -> api import cycle at module load.
        from ..services.auth import get_user_from_request

        try:
            user = await get_user_from_request(request)
        except Exception:  # noqa: BLE001 - never turn a guard into a 500
            logger.warning("readonly guard could not resolve the caller", exc_info=True)
            return await call_next(request)

        if user is None:
            return await call_next(request)

        email = (user.email or "").strip().lower()
        if email != target:
            return await call_next(request)

        logger.info(
            "readonly guard blocked %s %s for %s",
            request.method,
            request.url.path,
            email,
        )
        return JSONResponse(
            status_code=403,
            content={
                "detail": "演示账号处于受限评审演示模式：可以浏览、收发消息并创建待办，但不能修改平台配置、解绑身份或删除数据。"
            },
        )
