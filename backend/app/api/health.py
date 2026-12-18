from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from ..deps import CurrentUser, SessionDep, SettingsDep
from ..models import Message, PlatformAccount, Task
from ..services.payloads import iso
from .conversations import unread_total

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health")
async def health(session: SessionDep, settings: SettingsDep) -> dict:
    await session.execute(select(1))
    return {
        "status": "ok",
        "app": settings.app_name,
        "demo_mode": settings.demo_mode,
        "real_channels": settings.enable_real_channels,
        "feishu_user_mirror_enabled": settings.feishu_user_mirror_enabled,
        "dingtalk_dws_im_mirror_enabled": settings.dingtalk_dws_im_mirror_enabled,
        "wecom_personal_enabled": settings.wecom_personal_enabled,
        "wecom_mcp_enabled": settings.wecom_mcp_enabled,
        "version": "1.0.0",
    }


@router.get("/realtime/status")
async def realtime_status(request: Request, user: CurrentUser) -> dict:
    return request.app.state.realtime.status()


@router.get("/platforms/status")
async def platforms_status(
    request: Request, user: CurrentUser, session: SessionDep
) -> dict:
    # ``tokens._mark_expired`` sets PlatformAccount.status = "expired", but no
    # endpoint reported it, so a dead authorisation looked healthy until the
    # next send failed. Expose the per-platform account state here (zero
    # migration, zero network): no token material is included.
    accounts = (
        await session.scalars(
            select(PlatformAccount).where(PlatformAccount.user_id == user.id)
        )
    ).all()
    now = datetime.now(UTC)
    return {
        "platforms": request.app.state.runners.status(),
        "realtime": request.app.state.realtime.status(),
        "bot": request.app.state.runners.info(),
        "accounts": [
            {
                "platform": account.platform,
                "status": account.status,
                "expires_at": iso(account.token_expires_at),
                "needs_reauth": account.status == "expired"
                or (
                    account.token_expires_at is not None
                    and account.token_expires_at < now
                ),
            }
            for account in accounts
        ],
        "settings": {
            "demo_mode": request.app.state.settings.demo_mode,
            "multi_user_channels": request.app.state.settings.multi_user_channels,
            # Lets the composer show the WeCom personal affordances without a
            # second round trip; absent means "off", never "unknown = allow".
            "wecom_personal_enabled": request.app.state.settings.wecom_personal_enabled,
            # The MCP 「消息」 capability: sending goes as the authorised member,
            # so it is the preferred identity for a WeCom direct chat.
            "wecom_mcp_enabled": request.app.state.settings.wecom_mcp_enabled,
        },
    }


@router.get("/overview")
async def overview(session: SessionDep, user: CurrentUser) -> dict:
    message_count = await session.scalar(
        select(func.count()).select_from(Message).where(Message.owner_id == user.id)
    )
    task_count = await session.scalar(
        select(func.count()).select_from(Task).where(Task.owner_id == user.id)
    )
    open_count = await session.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.owner_id == user.id, Task.status.in_(["open", "in_progress"]))
    )
    return {
        "messages": message_count or 0,
        "tasks": task_count or 0,
        "active_tasks": open_count or 0,
        "unread": await unread_total(session, user.id),
    }
