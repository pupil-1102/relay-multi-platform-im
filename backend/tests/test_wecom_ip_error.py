"""WeCom IP-whitelist (60020) must produce an actionable message.

The raw errmsg is "not allow to access from your ip" — technically accurate and
useless to an operator. This pins the translation and the IP extraction.
"""
from __future__ import annotations

import httpx

from backend.app.platform.wecom import _extract_ip

RAW = (
    "not allow to access from your ip, hint: [1796694431609110393377184], "
    "from ip: 120.229.81.40, more info at "
    "https://open.work.weixin.qq.com/devtool/query?e=60020"
)


def test_extract_ip_from_the_60020_message():
    assert _extract_ip(RAW) == "120.229.81.40"


def test_extract_ip_is_empty_when_absent():
    assert _extract_ip("some other failure") == ""
    assert _extract_ip("") == ""


async def test_60020_becomes_an_actionable_error(tmp_path):
    """The message must name the fix, the console path and the offending IP."""
    from backend.app.config import Settings
    from backend.app.platform.base import PlatformError
    from backend.app.platform.wecom import WeComAdapter
    from backend.app.services.accounts import AccountContext

    settings = Settings()
    adapter = WeComAdapter(settings)
    ctx = AccountContext(
        platform="wecom",
        user_id="u1",
        platform_user_id="TestUserA",
        union_id=None,
        display_name="tester",
        access_token=None,
        refresh_token=None,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/gettoken"):
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok",
                                            "access_token": "t", "expires_in": 7200})
        if path.endswith("/department/list"):
            return httpx.Response(200, json={"errcode": 60020, "errmsg": RAW})
        return httpx.Response(200, json={"errcode": 0})

    real = httpx.AsyncClient

    def patched(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    import backend.app.platform.wecom as W

    original = W.httpx.AsyncClient
    W.httpx.AsyncClient = patched  # type: ignore[assignment]
    try:
        try:
            await adapter.list_directory_users(ctx)
        except PlatformError as exc:
            assert exc.code == "wecom_ip_not_allowed"
            assert "企业可信IP" in exc.message, "must name the console setting"
            assert "应用管理" in exc.message, "must name where to find it"
            assert "120.229.81.40" in exc.message, "must name the offending IP"
        else:  # pragma: no cover
            raise AssertionError("60020 must raise PlatformError")
    finally:
        W.httpx.AsyncClient = original  # type: ignore[assignment]
