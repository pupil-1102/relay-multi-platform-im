"""Channel health pre-check endpoint (feature B).

A new router on purpose: ``/api/platforms/status`` is locked down by
``test_quality_hardening.py::test_platforms_status_never_leaks_tokens``, which
asserts the ``accounts[]`` rows carry exactly four keys. Adding anything there
would break an existing test, so the richer payload lives here instead.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy import select

from ..deps import CurrentUser, SessionDep, SettingsDep
from ..models import PlatformAccount
from ..services.platform_health import (
    build_health,
    collect_dws_state,
    unknown_health,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


@router.get("/health")
async def platforms_health(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    settings: SettingsDep,
) -> dict[str, Any]:
    """One row per platform: channel + account + dws, with remediation text.

    Always 200. A failed probe degrades to ``overall="unknown"`` rather than
    returning 5xx — the strip is always mounted in the UI, so an error response
    would blank out a region the user sees on every page.
    """
    try:
        accounts = (
            await session.scalars(
                select(PlatformAccount).where(PlatformAccount.user_id == user.id)
            )
        ).all()
        # Pass the caller's own DingTalk userId down: the adapter resolves it to
        # a full ``corpId:userId`` profile. Probing without it would report
        # ``currentProfile`` — another user's login state.
        dingtalk_account = next(
            (account for account in accounts if account.platform == "dingtalk"), None
        )
        dws_state = await collect_dws_state(
            request.app.state.adapters,
            settings,
            expected_user_id=(
                str(dingtalk_account.platform_user_id) if dingtalk_account else None
            ),
        )
        # Per-owner connections: ``realtime.status()["dws"]["owners"]`` exists
        # only when per-owner sidecars run (multi-user). Pass it through so
        # other accounts' missing binding / connection-cap failures degrade
        # the DingTalk row instead of hiding behind "全部正常". Only aggregated
        # counts are emitted; owner ids and raw details never leave the server.
        dws_owners = None
        feishu_owners = None
        realtime = getattr(request.app.state, "realtime", None)
        if realtime is not None:
            try:
                realtime_status = realtime.status()
            except Exception:  # noqa: BLE001 - a broken status must not blank health
                realtime_status = None
            if isinstance(realtime_status, dict):
                dws = realtime_status.get("dws")
                if isinstance(dws, dict):
                    dws_owners = dws.get("owners")
                owners = realtime_status.get("owners")
                if isinstance(owners, dict):
                    # Multi-user: one mirror per owner.
                    feishu_owners = owners
                else:
                    # Single-operator: the aggregate mirror status is the only
                    # signal. Shape it like one owner so the same summary code
                    # applies and quota pauses show up there too.
                    mirror = realtime_status.get("feishu_mirror")
                    if isinstance(mirror, dict):
                        feishu_owners = {"single": {"feishu_mirror": mirror}}
        return build_health(
            user=user,
            settings=settings,
            runners_status=request.app.state.runners.status(),
            accounts=list(accounts),
            dws_state=dws_state,
            dws_owners=dws_owners if isinstance(dws_owners, dict) else None,
            feishu_owners=feishu_owners if isinstance(feishu_owners, dict) else None,
        )
    except Exception:  # noqa: BLE001 - a health strip must never white-screen
        logger.warning("platform health probe failed", exc_info=True)
        return unknown_health()
