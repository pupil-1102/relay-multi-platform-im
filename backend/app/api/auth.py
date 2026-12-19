from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from ..deps import CurrentUser, SessionDep, SettingsDep
from ..models import PlatformAccount
from ..platform.base import PlatformError
from ..schemas import (
    DingTalkQrCallbackRequest,
    DwsFlowRequest,
    LoginRequest,
    PasswordRequest,
    RegisterRequest,
    SendRequest,  # noqa: F401
)
from ..services.auth import (
    AuthError,
    authenticate_user,
    authorize_url,
    consume_oauth_state,
    create_oauth_state,
    dev_login,
    exchange_oauth_code,
    get_user_from_request,
    register_user,
    set_session_cookie,
    set_user_password,
    user_auth_payload,
)
from ..services.dws_auth import DwsAuthManager
from ..services.auth import clear_session_cookie
router = APIRouter(prefix="/api/auth", tags=["auth"])
OAUTH_NEXT_COOKIE = "relay_oauth_next"
logger = logging.getLogger(__name__)


def _safe_next(value: str | None) -> str:
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


def _error_redirect(next_url: str, message: str) -> RedirectResponse:
    separator = "&" if "?" in next_url else "?"
    response = RedirectResponse(f"{next_url}{separator}auth_error={quote(message)}")
    response.delete_cookie(OAUTH_NEXT_COOKIE, path="/")
    return response


@router.get("/config")
async def auth_config(settings: SettingsDep) -> dict:
    # Demo credentials are optional and come from the deployment's .env, never
    # from the repository. They are shown whenever a deployment provides them
    # (a production deployment runs with demo_mode=false and still wants the
    # reviewer login hint).
    show_hint = bool(settings.demo_login_password)
    return {
        "demo_mode": settings.demo_mode,
        "dev_login": settings.dev_login,
        "allow_registration": settings.allow_registration,
        "demo_login": (
            {
                "email": settings.demo_login_email,
                "password": settings.demo_login_password,
            }
            if show_hint
            else None
        ),
        "configured": {
            "feishu": bool(settings.feishu_app_id and settings.feishu_app_secret),
            "dingtalk": bool(settings.dingtalk_client_id and settings.dingtalk_client_secret),
            "wecom": bool(settings.wecom_corp_id and settings.wecom_secret),
        },
    }


async def _start_channels(request: Request, user_id: str, settings: Settings) -> None:
    """Bring real-time channels up for the owner that just signed in."""
    if not (settings.enable_real_channels and not settings.demo_mode):
        return
    try:
        await request.app.state.realtime.start(user_id)
        await request.app.state.runners.start(user_id)
    except Exception:  # noqa: BLE001
        logger.debug("channel start after login failed", exc_info=True)


async def _backfill_after_bind(session) -> None:
    """Repair historical attribution after an OAuth login bound an identity.

    Login is the main way a PlatformAccount appears, and messages ingested
    before the binding kept ``sender_user_id = NULL``. The same repair also
    runs inside ``services.auth._upsert_identity``; this call is a safety net
    for any future login path that bypasses it. Best effort: a failure must
    neither turn a successful login into an error nor expire the caller's
    ``user`` / ``linked`` ORM instances (reviewer T1: a plain rollback would
    make the following ``user.id`` / ``linked.id`` reads raise
    MissingGreenlet). The shared helper uses a savepoint and logs.
    """
    from ..services.people import backfill_all_sender_attribution_best_effort

    await backfill_all_sender_attribution_best_effort(session, context="oauth login")


@router.post("/register")
async def register(
    body: RegisterRequest,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> JSONResponse:
    try:
        user = await register_user(
            session,
            settings,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
        )
    except AuthError as exc:
        raise HTTPException(
            status_code=403 if not settings.allow_registration else 400,
            detail=str(exc),
        ) from exc
    response = JSONResponse(await user_auth_payload(session, user, settings), status_code=201)
    set_session_cookie(response, user.id, settings)
    await _start_channels(request, user.id, settings)
    return response


@router.post("/login")
async def login(
    body: LoginRequest,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> JSONResponse:
    try:
        user = await authenticate_user(session, email=body.email, password=body.password)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    response = JSONResponse(await user_auth_payload(session, user, settings))
    set_session_cookie(response, user.id, settings)
    await _start_channels(request, user.id, settings)
    return response


@router.post("/password")
async def change_password(
    body: PasswordRequest,
    session: SessionDep,
    user: CurrentUser,
    settings: SettingsDep,
) -> dict:
    try:
        updated = await set_user_password(
            session,
            user,
            password=body.password,
            current_password=body.current_password,
        )
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await user_auth_payload(session, updated, settings)


@router.get("/me")
async def me(request: Request, session: SessionDep, settings: SettingsDep):
    user = await get_user_from_request(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    return await user_auth_payload(session, user, settings)


@router.post("/dev-login")
async def dev_login_endpoint(session: SessionDep, settings: SettingsDep) -> JSONResponse:
    try:
        user_id = await dev_login(session, settings)
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from ..models import User

    user = await session.get(User, user_id)
    assert user is not None
    response = JSONResponse(await user_auth_payload(session, user, settings))
    set_session_cookie(response, user.id, settings)
    return response


@router.post("/logout")
async def logout(settings: SettingsDep) -> Response:
    response = JSONResponse({"ok": True})
    clear_session_cookie(response, settings)
    return response


@router.delete("/accounts/{platform}")
async def unbind_account(
    platform: str,
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    settings: SettingsDep,
) -> dict:
    """Remove one platform identity from the current account.

    The row (and its encrypted tokens) is deleted so the identity can be bound
    to another Relay account later. Messages/tasks already ingested stay under
    this account.
    """
    if platform not in {"feishu", "dingtalk", "wecom"}:
        raise HTTPException(status_code=404, detail="不支持的平台")
    account = await session.scalar(
        select(PlatformAccount).where(
            PlatformAccount.user_id == user.id,
            PlatformAccount.platform == platform,
        )
    )
    if account is None:
        raise HTTPException(status_code=404, detail="当前账号没有绑定该平台身份")
    await session.delete(account)
    await session.commit()
    logger.info("unbound %s identity for user %s", platform, user.id)
    # Stop the mirrors that would otherwise keep polling a removed identity.
    from ..services.channels import reload_channels

    try:
        await reload_channels(request.app)
    except Exception:  # noqa: BLE001 - unbinding must succeed regardless
        logger.warning("channel reload after unbind failed", exc_info=True)
    return await user_auth_payload(session, user, settings)


@router.get("/{platform}/start")
async def oauth_start(
    platform: str, request: Request, session: SessionDep, settings: SettingsDep
) -> RedirectResponse:
    if platform not in {"feishu", "dingtalk", "wecom"}:
        raise HTTPException(status_code=404, detail="不支持的平台")
    configured = {
        "feishu": bool(settings.feishu_app_id and settings.feishu_app_secret),
        "dingtalk": bool(settings.dingtalk_client_id and settings.dingtalk_client_secret),
        "wecom": bool(settings.wecom_corp_id and settings.wecom_secret),
    }[platform]
    if not configured:
        raise HTTPException(status_code=400, detail=f"{platform} OAuth 未配置，请先填写环境变量")
    redirect_uri = {
        "feishu": settings.feishu_redirect_uri,
        "dingtalk": settings.dingtalk_redirect_uri,
        "wecom": settings.wecom_redirect_uri,
    }[platform]
    state = await create_oauth_state(session, platform, redirect_uri)
    response = RedirectResponse(authorize_url(settings, platform, state, redirect_uri))
    response.set_cookie(
        OAUTH_NEXT_COOKIE,
        _safe_next(request.query_params.get("next")),
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    return response


@router.get("/{platform}/callback")
async def oauth_callback(
    platform: str,
    code: str,
    state: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> RedirectResponse:
    next_url = _safe_next(request.cookies.get(OAUTH_NEXT_COOKIE))
    current_user = await get_user_from_request(request)
    try:
        await consume_oauth_state(session, state, platform)
        user = await exchange_oauth_code(
            session,
            settings,
            platform,
            code,
            link_user_id=current_user.id if current_user else None,
        )
    except AuthError as exc:
        logger.warning("OAuth callback rejected for %s: %s", platform, exc)
        return _error_redirect(next_url, str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("OAuth callback crashed for %s", platform)
        return _error_redirect(next_url, f"登录失败: {exc}")
    await _backfill_after_bind(session)
    response = RedirectResponse(next_url)
    response.delete_cookie(OAUTH_NEXT_COOKIE, path="/")
    set_session_cookie(response, user.id, settings)
    if settings.enable_real_channels and not settings.demo_mode:
        try:
            await request.app.state.realtime.start(user.id)
            await request.app.state.runners.start(user.id)
        except Exception:  # noqa: BLE001
            pass
    return response


# --- DingTalk QR login (embedded DTFrameLogin) -------------------------------
#
# The official SDK renders the QR inside an iframe on login.dingtalk.com and
# postMessages the authCode back to THIS page, so the desktop session is built
# here — a phone browser never receives the callback.


@router.get("/dingtalk/qr-start")
async def dingtalk_qr_start(
    session: SessionDep,
    settings: SettingsDep,
) -> dict:
    """Everything the front-end needs to call ``window.DTFrameLogin``.

    Deliberately does NOT require a signed-in Relay user: this IS the first
    login entry, exactly like the redirect flow's ``oauth_start`` (whose
    signature carries no ``CurrentUser``). A 401 here would make QR login
    useless for a new user.
    """
    if not (settings.dingtalk_client_id and settings.dingtalk_client_secret):
        raise HTTPException(status_code=400, detail="钉钉 OAuth 未配置，请先填写环境变量")
    redirect_uri = settings.dingtalk_redirect_uri
    state = await create_oauth_state(session, "dingtalk", redirect_uri)
    # Same parameters as ``authorize_url`` for dingtalk (auth.py:227-238), so
    # the embedded flow and the redirect flow stay in sync.
    return {
        "state": state,
        "redirect_uri": redirect_uri,
        "client_id": settings.dingtalk_client_id,
        "scope": "openid",
        "response_type": "code",
        "prompt": "consent",
    }


@router.post("/dingtalk/qr-callback")
async def dingtalk_qr_callback(
    body: DingTalkQrCallbackRequest,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> JSONResponse:
    """Exchange the authCode from ``DTFrameLogin`` for a Relay session.

    Also open to a signed-out visitor — it is the step that creates the
    session. The signed-in case links the identity to the current user via
    ``link_user_id``; the signed-out case passes ``None`` and lets
    ``_upsert_identity`` reuse an existing user by email / single-operator
    rule, or create one.

    POST on purpose: the authCode is a credential and must not appear in a URL
    query (browser history, Referer, access logs). Nothing here is logged.
    Opening this endpoint does NOT relax the ``state`` check.
    """
    current_user = await get_user_from_request(request)
    try:
        await consume_oauth_state(session, body.state, "dingtalk")
        linked = await exchange_oauth_code(
            session,
            settings,
            "dingtalk",
            body.auth_code,
            link_user_id=current_user.id if current_user else None,
        )
    except AuthError as exc:
        # The message is the operator-facing reason; it never contains the code.
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("DingTalk QR callback failed: %s", exc.__class__.__name__)
        raise HTTPException(status_code=502, detail=f"钉钉扫码登录失败：{exc}") from exc
    await _backfill_after_bind(session)
    response = JSONResponse(await user_auth_payload(session, linked, settings))
    set_session_cookie(response, linked.id, settings)
    await _start_channels(request, linked.id, settings)
    return response


# --- dws authorization (device flow rendered by Relay) ------------------------


def _dws_manager(request: Request, settings: SettingsDep) -> DwsAuthManager:
    manager = getattr(request.app.state, "dws_auth", None)
    if manager is None:
        manager = DwsAuthManager(settings)
        request.app.state.dws_auth = manager
    return manager


def _flow_payload(flow) -> dict:
    return {
        "state": flow.state,
        "detail": flow.detail,
        "profile": flow.profile,
        "expires_in": flow.remaining_seconds(),
        "poll_interval": flow.poll_interval,
    }


@router.post("/dingtalk/dws/start")
async def dws_flow_start(request: Request, user: CurrentUser, settings: SettingsDep) -> dict:
    """Start a dws device flow and return its QR code."""
    manager = _dws_manager(request, settings)
    try:
        flow = await manager.start(user.id)
    except PlatformError as exc:
        status_code = 409 if exc.code == "dws_flow_already_running" else 400
        raise HTTPException(status_code=status_code, detail=exc.message) from exc
    return {
        "flow_id": flow.flow_id,
        "qr_svg": flow.qr_svg,
        "expires_in": flow.expires_in,
        "poll_interval": flow.poll_interval,
        # The user_code rides inside the QR URL only; never sent on its own.
        "user_code_hint": None,
    }


@router.get("/dingtalk/dws/status")
async def dws_flow_status(
    flow_id: str, request: Request, user: CurrentUser, settings: SettingsDep
) -> dict:
    manager = _dws_manager(request, settings)
    try:
        flow = await manager.status(user.id, flow_id)
    except PlatformError as exc:
        status_code = 404 if exc.code == "dws_flow_not_found" else 400
        raise HTTPException(status_code=status_code, detail=exc.message) from exc
    return _flow_payload(flow)


@router.post("/dingtalk/dws/cancel")
async def dws_flow_cancel(
    body: DwsFlowRequest, request: Request, user: CurrentUser, settings: SettingsDep
) -> dict:
    manager = _dws_manager(request, settings)
    try:
        await manager.cancel(user.id, body.flow_id)
    except PlatformError as exc:
        status_code = 404 if exc.code == "dws_flow_not_found" else 400
        raise HTTPException(status_code=status_code, detail=exc.message) from exc
    return {"ok": True}
