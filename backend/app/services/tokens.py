from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..models import PlatformAccount
from ..platform.base import AccountContext, PlatformError
from ..security import decrypt_secret, encrypt_secret
from .accounts import context_for

logger = logging.getLogger(__name__)

# Feishu refresh tokens are single-use: two callers refreshing the same account
# concurrently would race, and the last writer would persist an already-consumed
# refresh token. One lock per (platform, account id) serialises the refresh.
_REFRESH_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _refresh_lock(platform: str, account_id: str) -> asyncio.Lock:
    key = (platform, account_id)
    lock = _REFRESH_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _REFRESH_LOCKS[key] = lock
    return lock


async def ensure_fresh_account(
    session: AsyncSession,
    account: PlatformAccount,
    settings: Settings,
    *,
    lead: timedelta = timedelta(seconds=90),
    mark_expired_on_failure: bool = True,
) -> AccountContext:
    """Return an AccountContext, refreshing a user token when it is near expiry.

    ``lead`` is how far before expiry a refresh is attempted. The default 90s is
    for the on-demand send/read paths (refresh only when it is about to fail).
    The background supervisor passes a larger lead so the health strip never
    shows "令牌即将过期" for a token that is refreshed automatically a minute
    later.

    ``mark_expired_on_failure`` is False for the background loop: a transient
    refresh error there must not flip the account to ``expired`` while the
    current access token is still valid (the health row would say "授权已过期"
    for a token that still works). The background loop simply retries later;
    the on-demand paths keep the default fail-fast behaviour.
    """
    ctx = context_for(account, settings)
    if account.token_expires_at is None or account.token_expires_at > datetime.now(UTC) + lead:
        return ctx
    async with _refresh_lock(account.platform, account.id):
        # Another caller may have refreshed this row while we waited. Re-read
        # from the DB (double-check) instead of reusing the stale in-memory row.
        fresh = await session.scalar(
            select(PlatformAccount)
            .where(PlatformAccount.id == account.id)
            .execution_options(populate_existing=True)
        )
        current = fresh or account
        if current.token_expires_at and current.token_expires_at > datetime.now(UTC) + lead:
            return context_for(current, settings)
        refresh_token = decrypt_secret(current.refresh_token_enc, settings)
        if not refresh_token:
            if mark_expired_on_failure:
                await _mark_expired(session, current, settings)
            raise PlatformError(
                "飞书/钉钉授权已过期且无可用 refresh_token，请重新完成平台授权",
                code="feishu_user_token_refresh_failed" if current.platform == "feishu" else "user_token_refresh_failed",
            )
        try:
            if current.platform == "feishu":
                data = await _refresh_feishu(settings, refresh_token)
                access_token = data.get("access_token")
                new_refresh = data.get("refresh_token") or refresh_token
                expires_in = int(data.get("expires_in") or 7200)
            elif current.platform == "dingtalk":
                data = await _refresh_dingtalk(settings, refresh_token)
                access_token = data.get("accessToken")
                new_refresh = data.get("refreshToken") or refresh_token
                expires_in = int(data.get("expireIn") or 7200)
            else:
                return context_for(current, settings)
            if not access_token:
                raise RuntimeError("refresh response did not contain an access token")
            current.access_token_enc = encrypt_secret(access_token, settings)
            current.refresh_token_enc = encrypt_secret(new_refresh, settings)
            current.token_expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
            current.status = "connected"
            await session.commit()
            logger.info("Refreshed %s user token for account %s", current.platform, current.id)
            return context_for(current, settings)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Token refresh failed for %s: %s", current.platform, exc, exc_info=True)
            # Never hand a silently-expired context to a user-identity call.
            if mark_expired_on_failure:
                await _mark_expired(session, current, settings)
            raise PlatformError(
                f"{current.platform} 用户授权刷新失败，请重新完成平台授权（{str(exc)[:160]}）",
                code="feishu_user_token_refresh_failed" if current.platform == "feishu" else "user_token_refresh_failed",
            ) from exc


async def _mark_expired(session: AsyncSession, account: PlatformAccount, settings: Settings) -> None:
    """Persist the failure so the UI shows 'expired' instead of 'connected'."""
    account.status = "expired"
    try:
        await session.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Failed to persist expired status for account %s", account.id)
        await session.rollback()


async def _refresh_feishu(settings: Settings, refresh_token: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            "https://accounts.feishu.cn/oauth/v3/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "client_id": settings.feishu_app_id,
                "client_secret": settings.feishu_app_secret,
                "refresh_token": refresh_token,
            },
        )
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(
                f"Feishu refresh failed: {data.get('error') or data.get('code')} "
                f"{data.get('error_description') or ''}"
            )
        return data


async def _refresh_dingtalk(settings: Settings, refresh_token: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            "https://api.dingtalk.com/v1.0/oauth2/userAccessToken",
            json={
                "clientId": settings.dingtalk_client_id,
                "clientSecret": settings.dingtalk_client_secret,
                "grantType": "refresh_token",
                "refreshToken": refresh_token,
            },
        )
        data = resp.json()
        if "accessToken" not in data:
            raise RuntimeError(f"DingTalk refresh failed: {data}")
        return data
