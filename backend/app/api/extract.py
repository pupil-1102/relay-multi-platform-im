"""Message -> task extraction endpoint (feature C).

Lives in its own module rather than inside ``api/tasks.py`` on purpose. That
router declares ``@router.get("/{task_id}")``, whose wildcard also captures
``/api/tasks/extract``; the path is therefore only reachable as a ``POST`` and
only if it is registered *before* the wildcard. A separate router mounted ahead
of ``tasks`` keeps workable regardless of declaration order inside ``tasks.py``,
and leaves that file untouched.

This endpoint **never writes to the database**: it returns a suggestion, and
task creation still goes through ``POST /api/tasks`` so the operator confirms
the result.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from ..deps import CurrentUser, SessionDep, SettingsDep
from ..models import Message
from ..schemas import TaskExtractRequest
from ..services.task_extract import extract

logger = logging.getLogger(__name__)

# Same prefix as api/tasks.py, different module: nothing in that file changes.
router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.post("/extract")
async def extract_task(
    body: TaskExtractRequest,
    session: SessionDep,
    user: CurrentUser,
    settings: SettingsDep,
) -> dict[str, Any]:
    if body.message_id and body.text is not None:
        raise HTTPException(status_code=400, detail="message_id 与 text 只能提供一个")
    if not body.message_id and body.text is None:
        raise HTTPException(status_code=400, detail="需要提供 message_id 或 text")

    text = body.text
    if body.message_id:
        message = await session.scalar(
            select(Message).where(
                Message.id == body.message_id, Message.owner_id == user.id
            )
        )
        if message is None:
            # Same wording as api/tasks.py's create-task check, for a consistent
            # client experience; also avoids revealing whether the id exists for
            # a different owner.
            raise HTTPException(status_code=404, detail="源消息不存在")
        text = message.text

    if not (text or "").strip():
        raise HTTPException(status_code=400, detail="文本不能为空")

    # ``extract`` never raises: every LLM failure comes back as a regex result
    # with ``degraded_reason`` set, so this endpoint never answers 5xx.
    return await extract(text, settings=settings)
