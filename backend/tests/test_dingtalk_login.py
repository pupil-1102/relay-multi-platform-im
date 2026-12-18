"""The two QR login entries: contract §2.

DingTalk account login reuses the existing OAuth state + code exchange; the dws
flow is started by Relay itself because dws never renders a QR code. Both
require a signed-in Relay user: starting a dws login can add or replace a
profile on this host.
"""
from __future__ import annotations

from urllib.parse import unquote

import httpx
import pytest

from backend.app.services.dws_auth import parse_device_url, render_qr_svg, strip_ansi


# --- DingTalk account QR ---------------------------------------------------


async def test_qr_start_is_open_to_a_signed_out_visitor(client: httpx.AsyncClient, app):
    """This IS the first-login entry: a 401 would make QR login useless.

    Mirrors the redirect flow's ``oauth_start``, whose signature carries no
    ``CurrentUser``.
    """
    app.state.settings.dingtalk_client_id = "ding_app"
    app.state.settings.dingtalk_client_secret = "secret"
    response = await client.get("/api/auth/dingtalk/qr-start")
    assert response.status_code == 200, response.text
    assert response.json()["state"]


async def test_qr_callback_is_open_to_a_signed_out_visitor(client: httpx.AsyncClient):
    """The callback creates the session, so it must not 401 either.

    An unknown state is still rejected (B-1d): opening the endpoint does not
    relax the state check.
    """
    response = await client.post(
        "/api/auth/dingtalk/qr-callback",
        json={"auth_code": "code-1", "state": "never-issued"},
    )
    assert response.status_code == 400
    assert "state" in response.json()["detail"]


async def test_qr_start_returns_the_dtframelogin_parameters(
    auth_client: httpx.AsyncClient, app, monkeypatch
):
    app.state.settings.dingtalk_client_id = "ding_app"
    app.state.settings.dingtalk_client_secret = "secret"
    response = await auth_client.get("/api/auth/dingtalk/qr-start")
    assert response.status_code == 200, response.text
    body = response.json()
    # Same parameters as the redirect flow's authorize_url.
    assert body["client_id"] == "ding_app"
    assert body["scope"] == "openid"
    assert body["response_type"] == "code"
    assert body["prompt"] == "consent"
    assert body["redirect_uri"] == app.state.settings.dingtalk_redirect_uri
    assert body["state"]


async def test_qr_callback_rejects_an_unknown_state(auth_client: httpx.AsyncClient):
    response = await auth_client.post(
        "/api/auth/dingtalk/qr-callback",
        json={"auth_code": "code-1", "state": "never-issued"},
    )
    assert response.status_code == 400
    assert "state" in response.json()["detail"]


async def test_qr_callback_rejects_an_expired_state(
    auth_client: httpx.AsyncClient, app, monkeypatch
):
    """B-1d: opening the endpoint must not weaken the state check."""
    from datetime import UTC, datetime, timedelta

    from backend.app.models import OAuthState

    app.state.settings.dingtalk_client_id = "ding_app"
    app.state.settings.dingtalk_client_secret = "secret"
    started = await auth_client.get("/api/auth/dingtalk/qr-start")
    state = started.json()["state"]

    async with app.state.db.session() as session:
        row = await session.get(OAuthState, state)
        assert row is not None
        row.created_at = datetime.now(UTC) - timedelta(minutes=11)
        await session.commit()

    response = await auth_client.post(
        "/api/auth/dingtalk/qr-callback", json={"auth_code": "c", "state": state}
    )
    assert response.status_code == 400
    assert "过期" in response.json()["detail"]


async def test_qr_callback_is_post_only(auth_client: httpx.AsyncClient):
    """The authCode is a credential and must never travel in a URL query."""
    response = await auth_client.get(
        "/api/auth/dingtalk/qr-callback", params={"auth_code": "c", "state": "s"}
    )
    # No GET route exists for this path at all, so an authCode in a query
    # string can never be accepted.
    assert response.status_code in (404, 405)


# --- dws authorization -----------------------------------------------------


async def test_dws_start_requires_login(client: httpx.AsyncClient):
    response = await client.post("/api/auth/dingtalk/dws/start")
    assert response.status_code == 401


async def test_dws_status_requires_login(client: httpx.AsyncClient):
    response = await client.get("/api/auth/dingtalk/dws/status", params={"flow_id": "x"})
    assert response.status_code == 401


async def test_dws_cancel_requires_login(client: httpx.AsyncClient):
    response = await client.post(
        "/api/auth/dingtalk/dws/cancel", json={"flow_id": "x"}
    )
    assert response.status_code == 401


async def test_dws_status_unknown_flow_is_404(auth_client: httpx.AsyncClient):
    response = await auth_client.get(
        "/api/auth/dingtalk/dws/status", params={"flow_id": "no-such-flow"}
    )
    assert response.status_code == 404


async def test_dws_start_returns_a_qr_and_no_user_code(
    auth_client: httpx.AsyncClient, app, monkeypatch
):
    """``user_code`` rides inside the QR URL only; it is never sent on its own."""
    from backend.app.services import dws_auth as module

    async def fake_start(self, owner_id):  # noqa: ANN001
        return module.DwsFlow(
            flow_id="opaque-handle",
            owner_id=owner_id,
            process=None,  # type: ignore[arg-type]
            qr_svg="<svg/>",
            expires_in=900,
            poll_interval=2,
            deadline=0.0,
        )

    monkeypatch.setattr(module.DwsAuthManager, "start", fake_start)
    response = await auth_client.post("/api/auth/dingtalk/dws/start")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["flow_id"] == "opaque-handle"
    assert body["qr_svg"].startswith("<svg")
    assert body["expires_in"] == 900
    assert body["poll_interval"] == 2
    assert body["user_code_hint"] is None
    assert "user_code" not in body


async def test_dws_start_conflict_when_a_flow_is_running(
    auth_client: httpx.AsyncClient, monkeypatch
):
    from backend.app.platform.base import PlatformError
    from backend.app.services import dws_auth as module

    async def fake_start(self, owner_id):  # noqa: ANN001
        raise PlatformError("已有进行中的 dws 授权流程。", code="dws_flow_already_running")

    monkeypatch.setattr(module.DwsAuthManager, "start", fake_start)
    response = await auth_client.post("/api/auth/dingtalk/dws/start")
    assert response.status_code == 409


async def test_dws_status_reports_the_full_profile_on_success(
    auth_client: httpx.AsyncClient, monkeypatch
):
    from backend.app.services import dws_auth as module

    async def fake_status(self, owner_id, flow_id):  # noqa: ANN001
        flow = module.DwsFlow(
            flow_id=flow_id,
            owner_id=owner_id,
            process=None,  # type: ignore[arg-type]
            qr_svg="<svg/>",
            expires_in=900,
            state=module.STATE_SUCCESS,
            detail="授权成功",
            profile="dingTestCorp0000000000000000000000:00000000000000000001",
            deadline=0.0,
        )
        flow.finished = True
        return flow

    monkeypatch.setattr(module.DwsAuthManager, "status", fake_status)
    response = await auth_client.get(
        "/api/auth/dingtalk/dws/status", params={"flow_id": "handle"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "success"
    profile = body["profile"]
    assert ":" in profile, "the profile must be the full corpId:userId form"


async def test_dws_login_success_invalidates_the_profile_cache(monkeypatch):
    """A fresh login must be visible to the very next resolution."""
    from backend.app.platform import dingtalk as platform_module
    from backend.app.services import dws_auth as module

    platform_module.invalidate_dws_profile_cache()

    class _DoneProc:
        returncode = 0
        stderr = None

    flow = module.DwsFlow(
        flow_id="h",
        owner_id="o",
        process=_DoneProc(),  # type: ignore[arg-type]
        qr_svg="<svg/>",
        expires_in=900,
        deadline=0.0,
    )
    manager = module.DwsAuthManager(
        __import__("backend.app.config", fromlist=["Settings"]).Settings(
            _env_file=None, dingtalk_dws_command="dws-test"
        )
    )
    manager._flows["o"] = flow

    async def _no_profiles(settings):  # noqa: ANN001
        return {"current": "corp:user", "rows": []}

    monkeypatch.setattr(module, "_list_profiles", _no_profiles)

    # Warm the cache first so invalidation is observable.
    platform_module._profile_list_cache[""] = (0.0, [])
    assert platform_module._profile_list_cache

    result = await manager.status("o", "h")
    assert result.state == module.STATE_SUCCESS
    assert platform_module._profile_list_cache == {}


# --- device-flow parsing and QR rendering ----------------------------------


def test_strip_ansi_removes_colour_codes():
    coloured = "\x1b[1m\x1b[33m授权码: ABCD-EFGH\x1b[0m"
    assert strip_ansi(coloured) == "授权码: ABCD-EFGH"


def test_parse_device_url_prefers_the_labelled_line():
    text = (
        "  授权码: ABCD-EFGH\n"
        "  授权码将在 900 秒后过期。\n"
        "\n"
        "  授权链接（已填入授权码）：\n"
        "https://login.dingtalk.com/oauth2/device/verify.htm?user_code=ABCD-EFGH\n"
        "\n"
        "  手动输入授权码的链接：\n"
        "https://login.dingtalk.com/oauth2/device/verify.htm\n"
    )
    url = parse_device_url(text)
    assert url.endswith("user_code=ABCD-EFGH")


def test_parse_device_url_handles_ansi_and_falls_back_to_a_bare_url():
    text = (
        "\x1b[1m\x1b[33m  授权码: ABCD-EFGH\x1b[0m\n"
        "https://login.dingtalk.com/oauth2/device/verify.htm?user_code=ABCD-EFGH\n"
    )
    url = parse_device_url(text)
    assert url.startswith("https://login.dingtalk.com/oauth2/device/verify.htm")


def test_parse_device_url_returns_empty_when_absent():
    assert parse_device_url("nothing here") == ""
    assert parse_device_url("") == ""


def test_render_qr_svg_is_a_namespace_bearing_data_uri():
    """A data-URI SVG is parsed as a standalone XML document.

    ``segno.svg_inline(omitsize=True)`` emits ``<svg viewBox=… class="segno">``
    with NO ``xmlns``. That is fine inline in HTML (the parser supplies the
    namespace) but renders nothing through ``<img src="data:…">`` — which is
    exactly how the front-end shows this QR code. The fix is ``svg_data_uri``,
    which already carries the namespace.
    """
    svg = render_qr_svg("https://login.dingtalk.com/x?user_code=ABCD-EFGH")
    assert svg.startswith("data:image/svg+xml"), svg[:80]
    decoded = unquote(svg.split(",", 1)[1])
    assert decoded.lstrip().startswith("<svg")
    assert decoded.rstrip().endswith("</svg>")
    # The namespace is what makes a standalone SVG document renderable.
    assert 'xmlns="http://www.w3.org/2000/svg"' in decoded or (
        "xmlns='http://www.w3.org/2000/svg'" in decoded
    ), decoded[:160]
    # The URL itself must not be echoed into the markup as text.
    assert "user_code=ABCD-EFGH" not in decoded


def test_render_qr_svg_rejects_the_namespace_less_inline_form():
    """Guard the regression: the old ``svg_inline`` output has no ``xmlns``.

    This asserts the property that actually broke the QR code on screen, so a
    later switch back to ``svg_inline`` fails here instead of in the browser.
    """
    import segno

    url = "https://login.dingtalk.com/x?user_code=ABCD-EFGH"
    inline = segno.make(url, error="m").svg_inline(scale=4, border=2, omitsize=True)
    # The defect this test pins: the inline form is NOT usable as an image.
    assert "xmlns" not in inline
    # And what we ship does carry it.
    assert "xmlns" in unquote(render_qr_svg(url).split(",", 1)[1])


def test_device_flow_constants_match_the_cli():
    from backend.app.services import dws_auth as module

    assert module.DEFAULT_POLL_INTERVAL == 2
    assert module.MAX_POLL_INTERVAL == 30
    assert module.DEFAULT_EXPIRES_IN == 900
    assert module.MAX_POLL_TOTAL_WAIT == 10 * 60


def test_dws_start_rate_limit_is_enforced():
    from backend.app.platform.base import PlatformError
    from backend.app.services import dws_auth as module

    manager = module.DwsAuthManager(
        __import__("backend.app.config", fromlist=["Settings"]).Settings(
            _env_file=None, dingtalk_dws_command="dws-test"
        )
    )
    for _ in range(module.START_RATE_LIMIT):
        manager._check_rate("owner-1")
    with pytest.raises(PlatformError) as exc:
        manager._check_rate("owner-1")
    assert exc.value.code == "dws_flow_rate_limited"
    # A different user has their own bucket.
    manager._check_rate("owner-2")
