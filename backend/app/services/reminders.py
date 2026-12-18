"""Due-date reminders for unified tasks.

Design notes (the requirements pinned two of these, the rest is a consequence):

* ``remind_at`` is denormalised (``due_at - remind_before_minutes``) so the
  poller can use ``ix_task_owner_remind_at`` instead of computing the offset for
  every row on every poll.
* The poll endpoint is a **pure read**. It never stamps ``reminded_at``: a GET
  with a side effect turns a lost response, a retry or two open browser tabs
  into "the banner showed once and vanished". The banner is instead dismissed
  explicitly by the operator, and that dismiss is what records ``reminded_at``
  / ``remind_dismissed_at``.
* Timezones: ``UTCDateTime`` hands back timezone-aware UTC values and
  ``process_bind_param`` converts whatever it is given to naive UTC. Clients send
  ``due_at`` as an ISO string with an offset (``2026-12-08T18:00:00+08:00``);
  pydantic parses it to an aware datetime and the arithmetic below stays correct
  across offsets. A *naive* client value is interpreted as UTC, matching what
  ``platform/feishu.py`` already does for due dates, so a task and its reminder
  can never disagree about the clock by the host's UTC offset.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow
from ..models import Task, TaskStatus
from ..schemas import DEFAULT_REMIND_LEAD_MINUTES
from .payloads import iso


def as_utc(value: datetime | None) -> datetime | None:
    """Normalise to timezone-aware UTC; a naive value is read as UTC.

    Converting (rather than only tagging) matters for the response payload: the
    client sends ``2026-12-08T21:00:00+08:00``, and an untouched aware datetime
    would come back out with a ``+08:00`` offset while every other instant in
    the API is ``Z``-suffixed UTC. Same instant, two representations — an
    avoidable source of client-side parsing bugs.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def compute_remind_at(
    due_at: datetime | None, remind_before_minutes: int | None
) -> datetime | None:
    """``due_at - lead``, or None when either input is missing.

    Returning None is the "no reminder" signal: without a due date there is
    nothing to be reminded of, and without a lead the user did not opt in.
    """
    due = as_utc(due_at)
    if due is None or remind_before_minutes is None:
        return None
    return due - timedelta(minutes=remind_before_minutes)


def apply_reminder(
    task: Task,
    *,
    due_at: datetime | None,
    remind_before_minutes: int | None,
    now: datetime | None = None,
) -> None:
    """Write ``due_at`` + reminder columns onto ``task`` consistently.

    Recomputing clears ``reminded_at`` / ``remind_dismissed_at`` whenever the
    schedule actually moves: pushing a deadline from 17:00 to 19:00 must make
    the banner able to fire again, otherwise the operator would silently lose
    the second reminder. An unchanged schedule keeps the dismiss so an edit that
    only fixes a typo does not resurrect a banner the user just closed.
    """
    moment = now or utcnow()
    old_schedule = (as_utc(task.due_at), task.remind_before_minutes)
    scheduled_due = as_utc(due_at)
    task.due_at = scheduled_due
    task.remind_before_minutes = remind_before_minutes
    task.remind_at = compute_remind_at(scheduled_due, remind_before_minutes)
    if (scheduled_due, remind_before_minutes) != old_schedule:
        task.reminded_at = None
        task.remind_dismissed_at = None
    if task.remind_at is None:
        # Nothing to fire: drop any stale bookkeeping so the row is not left
        # looking "already reminded" if a reminder is added back later.
        task.reminded_at = None
        task.remind_dismissed_at = None
    task.updated_at = moment


async def due_reminders(
    session: AsyncSession, owner_id: str, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Tasks whose reminder is due and has not been dismissed yet.

    Filters, all of them load-bearing:

    * ``status == open`` — a finished or in-progress task must not nag.
    * ``remind_at <= now`` — the lead time has elapsed. A NULL ``remind_at``
      (no reminder configured) is excluded by the comparison itself.
    * ``reminded_at IS NULL`` — not already acknowledged.
    * ``remind_dismissed_at IS NULL`` — and not dismissed by the banner.
    """
    moment = as_utc(now) or utcnow()
    stmt = (
        select(Task)
        .where(
            Task.owner_id == owner_id,
            Task.status == TaskStatus.OPEN,
            Task.remind_at.is_not(None),
            Task.remind_at <= moment,
            Task.reminded_at.is_(None),
            Task.remind_dismissed_at.is_(None),
        )
        .order_by(Task.remind_at.asc(), Task.id.asc())
    )
    tasks = list((await session.scalars(stmt)).all())
    return [reminder_payload(task, now=moment) for task in tasks]


def reminder_payload(task: Task, *, now: datetime | None = None) -> dict[str, Any]:
    """One banner row. ``minutes_until_due`` is the number the UI renders."""
    moment = as_utc(now) or utcnow()
    due = as_utc(task.due_at)
    minutes_until_due = None
    overdue_minutes = 0
    if due is not None:
        delta = (due - moment).total_seconds() / 60
        # Floor so "in 1 minute" never renders as 0 for 59 seconds, and so an
        # overdue task reads as at least one minute late.
        minutes_until_due = int(delta // 1)
        if minutes_until_due < 0:
            overdue_minutes = -minutes_until_due
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "source_platform": task.source_platform,
        "source_message_id": task.source_message_id,
        "priority": task.priority,
        "due_at": iso(due),
        "remind_at": iso(as_utc(task.remind_at)),
        "remind_before_minutes": task.remind_before_minutes,
        "minutes_until_due": minutes_until_due,
        "is_overdue": overdue_minutes > 0,
        "overdue_minutes": overdue_minutes,
    }


def dismiss_reminder(task: Task, *, now: datetime | None = None) -> None:
    """Record that the operator closed the banner for this reminder round."""
    moment = now or utcnow()
    task.reminded_at = moment
    task.remind_dismissed_at = moment


__all__ = [
    "apply_reminder",
    "as_utc",
    "compute_remind_at",
    "dismiss_reminder",
    "due_reminders",
    "reminder_payload",
]
