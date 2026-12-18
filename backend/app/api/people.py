"""Read-only person view endpoints (feature A).

Kept in its own router file so no existing endpoint's response shape is
touched.  Registered in ``main.py``.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..deps import CurrentUser, SessionDep
from ..services.people import (
    PLATFORMS,
    build_person_detail,
    get_person,
    list_people,
)

router = APIRouter(prefix="/api/people", tags=["people"])


@router.get("")
async def people(
    session: SessionDep,
    user: CurrentUser,
    q: str | None = None,
    platform: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=100000),
) -> dict[str, Any]:
    if platform and platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="不支持的平台")
    return await list_people(
        session,
        user.id,
        # An empty query string means "no filter", not "match the empty string".
        q=q.strip() if q and q.strip() else None,
        platform=platform,
        limit=limit,
        offset=offset,
    )


@router.get("/{user_id}")
async def person_detail(
    user_id: str,
    session: SessionDep,
    user: CurrentUser,
    message_limit: int = Query(default=30, ge=1, le=100),
    message_offset: int = Query(default=0, ge=0, le=100000),
    task_limit: int = Query(default=50, ge=1, le=100),
    task_offset: int = Query(default=0, ge=0, le=100000),
    file_limit: int = Query(default=50, ge=1, le=100),
    file_offset: int = Query(default=0, ge=0, le=100000),
) -> dict[str, Any]:
    person = await get_person(session, user_id)
    if person is None:
        raise HTTPException(status_code=404, detail="人物不存在")
    return await build_person_detail(
        session,
        user.id,
        person,
        message_limit=message_limit,
        message_offset=message_offset,
        task_limit=task_limit,
        task_offset=task_offset,
        file_limit=file_limit,
        file_offset=file_offset,
    )
