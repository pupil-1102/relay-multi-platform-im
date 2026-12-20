from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select

from ..db import utcnow
from ..deps import AdaptersDep, BusDep, CurrentUser, SessionDep, SettingsDep
from ..models import LinkState, Message, SyncState, Task, TaskLink
from ..schemas import (
    DEFAULT_REMIND_LEAD_MINUTES,
    CreateTaskRequest,
    TaskActionRequest,
    UpdateTaskRequest,
    WeComLinkRequest,
)
from ..services.payloads import iso
from ..services.reminders import (
    apply_reminder,
    dismiss_reminder,
    due_reminders,
)
from ..services.tasks import (
    ActionInput,
    build_task_payload,
    create_task_from_message,
    get_task,
    list_task_payloads,
    perform_task_action,
    push_task_to_platform,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.get("")
async def list_tasks(
    session: SessionDep,
    user: CurrentUser,
    status: str | None = None,
    platform: str | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    items = await list_task_payloads(session, user.id, status=status, platform=platform, q=q)
    rows = (
        await session.execute(
            select(Task.status, func.count()).where(Task.owner_id == user.id).group_by(Task.status)
        )
    ).all()
    counts = {"all": 0, "open": 0, "in_progress": 0, "done": 0}
    for task_status, count in rows:
        counts[task_status] = count
        counts["all"] += count
    counts["active"] = counts["open"] + counts["in_progress"]
    return {"items": items, "counts": counts}


@router.post("")
async def create_task(
    body: CreateTaskRequest,
    session: SessionDep,
    user: CurrentUser,
    settings: SettingsDep,
    adapters: AdaptersDep,
    bus: BusDep,
) -> dict[str, Any]:
    message = await session.get(Message, body.source_message_id)
    if message is None or message.owner_id != user.id:
        raise HTTPException(status_code=404, detail="源消息不存在")
    if body.assignee_id:
        from ..models import User

        assignee = await session.get(User, body.assignee_id)
        if assignee is None:
            raise HTTPException(status_code=400, detail="负责人不存在")
    task, created = await create_task_from_message(
        session,
        settings=settings,
        adapters=adapters,
        bus=bus,
        user=user,
        message=message,
        title=body.title,
        description=body.description,
        assignee_id=body.assignee_id,
        due_at=body.due_at,
        remind_before_minutes=_requested_lead(body, body.due_at),
        sync_platform=body.sync_platform,
    )
    return {"task": await build_task_payload(session, task), "created": created}


def _requested_lead(
    body: CreateTaskRequest | UpdateTaskRequest, due_at: "datetime | None"
) -> int | None:
    """Resolve the reminder lead from a request body.

    Three cases, and they must stay distinguishable:

    * field omitted + a due date -> default lead (30 min);
    * field omitted + no due date -> no lead at all. Storing the default here
      would put ``remind_before_minutes=30`` on every task that has nothing to
      be reminded about, which is noise the UI would have to filter out;
    * field sent as ``null`` -> "no reminder", and it must stay null;
    * field sent as a number -> that lead (kept even without a due date, so a
      deadline added later reuses the lead the user already picked).

    ``body.remind_before_minutes`` alone cannot tell omission from an explicit
    null, hence ``model_fields_set``.
    """
    if "remind_before_minutes" in body.model_fields_set:
        return body.remind_before_minutes
    return DEFAULT_REMIND_LEAD_MINUTES if due_at is not None else None


@router.get("/reminders")
async def task_reminders(session: SessionDep, user: CurrentUser) -> dict[str, Any]:
    """Reminder banner feed. **Read-only**: polling this never marks anything.

    Declared before ``GET /{task_id}`` because that wildcard would otherwise
    capture ``/api/tasks/reminders`` and 404 on a task named "reminders".
    """
    items = await due_reminders(session, user.id)
    return {"now": iso(utcnow()), "items": items}


@router.post("/{task_id}/reminder/dismiss")
async def dismiss_task_reminder(
    task_id: str, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    """Close the banner for one task; it will not come back until the due date moves."""
    task = await get_task(session, task_id, user.id)
    if task is None:
        raise HTTPException(status_code=404, detail="待办不存在")
    dismiss_reminder(task)
    await session.commit()
    fresh = await get_task(session, task_id, user.id)
    assert fresh is not None
    return {"ok": True, "task": await build_task_payload(session, fresh)}


@router.patch("/{task_id}")
async def update_task(
    task_id: str,
    body: UpdateTaskRequest,
    session: SessionDep,
    user: CurrentUser,
    bus: BusDep,
) -> dict[str, Any]:
    """Edit a task's title/description/due date/reminder lead.

    Resending the same due date and lead is a no-op on the reminder state, so a
    rename cannot resurrect a banner the operator already dismissed.
    """
    task = await get_task(session, task_id, user.id)
    if task is None:
        raise HTTPException(status_code=404, detail="待办不存在")

    if body.title is not None:
        task.title = body.title.strip()[:500]
    if body.description is not None:
        task.description = body.description

    due_changed = body.clear_due_at or "due_at" in body.model_fields_set
    # An explicit null here means "cancel the reminder", so presence in
    # model_fields_set (not the value) decides whether the lead was sent.
    lead_changed = "remind_before_minutes" in body.model_fields_set
    if due_changed or lead_changed:
        if body.clear_due_at:
            new_due = None
        elif body.due_at is not None:
            new_due = body.due_at
        else:
            new_due = task.due_at
        if lead_changed:
            new_lead = body.remind_before_minutes
        else:
            new_lead = task.remind_before_minutes
        # A task created before this feature has remind_before_minutes NULL. If
        # the user now sets a due date, give it the product default instead of
        # silently keeping "no reminder".
        if new_due is not None and new_lead is None and not lead_changed:
            new_lead = DEFAULT_REMIND_LEAD_MINUTES
        apply_reminder(task, due_at=new_due, remind_before_minutes=new_lead)

    await session.commit()
    fresh = await get_task(session, task_id, user.id)
    assert fresh is not None
    payload = await build_task_payload(session, fresh)
    # Tell other tabs/windows: without this the task list only refreshed in the
    # tab that performed the edit (same contract as wecom-link below).
    await bus.publish("task.updated", payload, owner_id=fresh.owner_id)
    return payload


@router.get("/{task_id}")
async def task_detail(task_id: str, session: SessionDep, user: CurrentUser) -> dict[str, Any]:
    task = await get_task(session, task_id, user.id)
    if task is None:
        raise HTTPException(status_code=404, detail="待办不存在")
    return await build_task_payload(session, task)


@router.post("/{task_id}/action")
async def task_action(
    task_id: str,
    body: TaskActionRequest,
    session: SessionDep,
    user: CurrentUser,
    settings: SettingsDep,
    adapters: AdaptersDep,
    bus: BusDep,
) -> dict[str, Any]:
    task = await get_task(session, task_id, user.id)
    if task is None:
        raise HTTPException(status_code=404, detail="待办不存在")
    if not body.reply_text and not body.target_status:
        raise HTTPException(status_code=400, detail="至少需要回复内容或目标状态")
    if body.target_status and body.target_status not in {"open", "in_progress", "done"}:
        raise HTTPException(status_code=400, detail="无效的状态")
    try:
        action, fresh = await perform_task_action(
            session,
            settings=settings,
            adapters=adapters,
            bus=bus,
            user=user,
            task=task,
            payload=ActionInput(
                client_action_id=body.client_action_id,
                action_type=body.action_type,
                reply_text=body.reply_text,
                target_status=body.target_status,
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        steps = json.loads(action.steps_json or "{}")
    except ValueError:
        steps = {}
    return {
        "action": {
            "id": action.id,
            "client_action_id": action.client_action_id,
            "status": action.status,
            "steps": steps,
        },
        "task": await build_task_payload(session, fresh),
    }


@router.post("/{task_id}/sync")
async def sync_task_to_platform(
    task_id: str,
    session: SessionDep,
    user: CurrentUser,
    settings: SettingsDep,
    adapters: AdaptersDep,
    bus: BusDep,
) -> dict[str, Any]:
    """Push a task that exists only locally to its source platform.

    New tasks are always created on Feishu/DingTalk when the source supports
    server-side todo creation. This route exists for legacy local-only tasks
    (or a retry after a failed push) so the operator can send one without
    creating it again in Relay.
    """
    task = await get_task(session, task_id, user.id)
    if task is None:
        raise HTTPException(status_code=404, detail="待办不存在")
    await push_task_to_platform(
        session, settings=settings, adapters=adapters, user=user, task=task
    )
    await session.commit()
    fresh = await get_task(session, task.id, user.id)
    assert fresh is not None
    # A link added in this session is committed but the cached relationship may
    # still be stale; refresh it so the response carries the new TaskLink.
    await session.refresh(fresh, ["links"])
    payload = await build_task_payload(session, fresh)
    await bus.publish("task.updated", payload, owner_id=fresh.owner_id)
    return payload


@router.post("/{task_id}/wecom-link")
async def link_wecom_todo(
    task_id: str,
    body: WeComLinkRequest,
    session: SessionDep,
    user: CurrentUser,
    bus: BusDep,
) -> dict[str, Any]:
    task = await get_task(session, task_id, user.id)
    if task is None:
        raise HTTPException(status_code=404, detail="待办不存在")
    link = await session.scalar(
        select(TaskLink).where(
            TaskLink.platform == "wecom", TaskLink.platform_task_id == body.todo_id
        )
    )
    if link is not None and link.task_id != task.id:
        raise HTTPException(status_code=409, detail="该企微待办已关联其他任务")
    if link is None:
        link = TaskLink(
            task_id=task.id,
            platform="wecom",
            platform_task_id=body.todo_id,
            platform_status=task.status,
            link_state=LinkState.ACTIVE,
            last_synced_at=None,
        )
        session.add(link)
    if task.sync_state == SyncState.LOCAL:
        task.sync_state = SyncState.SYNCED
        task.sync_error = None
    await session.commit()
    fresh = await get_task(session, task.id, user.id)
    assert fresh is not None
    payload = await build_task_payload(session, fresh)
    await bus.publish("task.updated", payload, owner_id=fresh.owner_id)
    return payload
