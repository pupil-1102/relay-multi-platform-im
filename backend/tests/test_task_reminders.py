"""Task due reminders: lead time, ``remind_at`` arithmetic, the poll feed, dismiss.

Two properties get the most attention here because they are the ones a later
refactor would silently break:

* **timezones**. ``UTCDateTime`` stores naive UTC and returns aware UTC.
  ``remind_at`` is ``due_at - lead``, so a client sending ``+08:00`` and a client
  sending ``Z`` for the same instant must end up with the same ``remind_at``.
* **the poll endpoint has no side effects**. It is called every 30-60s by every
  open tab; if it stamped ``reminded_at`` the banner would disappear on the
  first poll after a dropped response.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from backend.app.models import Task
from backend.app.schemas import DEFAULT_REMIND_LEAD_MINUTES


async def _message_without_task(client: httpx.AsyncClient) -> dict:
    """Seed messages 1:1 already own tasks; pick one that does not."""
    items = (await client.get("/api/messages")).json()["items"]
    message = next((item for item in items if not item["task_id"]), None)
    assert message is not None, "seed data should contain a message without a task"
    return message


async def _create_task(client: httpx.AsyncClient, **overrides) -> dict:
    message = await _message_without_task(client)
    payload = {
        "source_message_id": message["id"],
        "title": overrides.pop("title", "提醒测试待办"),
        "sync_platform": False,
    }
    payload.update(overrides)
    response = await client.post("/api/tasks", json=payload)
    assert response.status_code == 200, response.text
    return response.json()["task"]


def _minutes(value: str) -> float:
    """ISO timestamp -> minutes since the epoch (offset-aware, no naive math)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    return parsed.timestamp() / 60


@pytest.mark.asyncio
async def test_due_date_gets_the_default_lead(auth_client: httpx.AsyncClient):
    due = datetime.now(UTC) + timedelta(hours=3)
    task = await _create_task(auth_client, due_at=due.isoformat())

    assert task["remind_before_minutes"] == DEFAULT_REMIND_LEAD_MINUTES == 30
    assert task["remind_at"] is not None
    assert _minutes(task["due_at"]) - _minutes(task["remind_at"]) == pytest.approx(30, abs=1e-6)
    assert task["reminded_at"] is None
    assert task["remind_dismissed_at"] is None


@pytest.mark.asyncio
async def test_task_without_due_date_has_no_reminder(auth_client: httpx.AsyncClient):
    task = await _create_task(auth_client)
    assert task["due_at"] is None
    assert task["remind_at"] is None
    # No due date means nothing to remind about; the column stays NULL rather
    # than carrying a meaningless default lead.
    assert task["remind_before_minutes"] is None


@pytest.mark.asyncio
async def test_explicit_null_lead_disables_the_reminder(auth_client: httpx.AsyncClient):
    due = datetime.now(UTC) + timedelta(hours=2)
    task = await _create_task(auth_client, due_at=due.isoformat(), remind_before_minutes=None)
    assert task["due_at"] is not None
    assert task["remind_before_minutes"] is None
    assert task["remind_at"] is None, "explicit null must win over the default"


@pytest.mark.asyncio
async def test_custom_lead_is_honoured(auth_client: httpx.AsyncClient):
    due = datetime.now(UTC) + timedelta(hours=4)
    task = await _create_task(
        auth_client, due_at=due.isoformat(), remind_before_minutes=120
    )
    assert task["remind_before_minutes"] == 120
    assert _minutes(task["due_at"]) - _minutes(task["remind_at"]) == pytest.approx(120, abs=1e-6)


@pytest.mark.asyncio
async def test_lead_must_be_non_negative(auth_client: httpx.AsyncClient):
    response = await auth_client.post(
        "/api/tasks",
        json={
            "source_message_id": (await _message_without_task(auth_client))["id"],
            "title": "负数提前量",
            "due_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "remind_before_minutes": -5,
            "sync_platform": False,
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_timezone_offset_and_z_same_instant_give_same_remind_at(
    auth_client: httpx.AsyncClient,
):
    """``21:31+08:00`` and ``13:31Z`` are the same instant and must agree."""
    instant = datetime.now(UTC) + timedelta(hours=5)
    as_utc = instant.isoformat()
    as_offset = instant.astimezone(timezone(timedelta(hours=8))).isoformat()

    first = await _create_task(
        auth_client, title="UTC", due_at=as_utc, remind_before_minutes=45
    )
    second = await _create_task(
        auth_client, title="东八区", due_at=as_offset, remind_before_minutes=45
    )

    assert _minutes(first["due_at"]) == pytest.approx(_minutes(second["due_at"]), abs=1e-6)
    assert _minutes(first["remind_at"]) == pytest.approx(_minutes(second["remind_at"]), abs=1e-6)
    # Responses are normalised to UTC, so the client never sees mixed offsets.
    assert first["remind_at"].endswith("Z")
    assert second["remind_at"].endswith("Z")


@pytest.mark.asyncio
async def test_reminders_only_include_due_undismissed_open_tasks(
    auth_client: httpx.AsyncClient, app
):
    now = datetime.now(UTC)
    # Due reminder already fired (lead 60, due in 10 min).
    firing = await _create_task(
        auth_client,
        title="即将到期",
        due_at=(now + timedelta(minutes=10)).isoformat(),
        remind_before_minutes=60,
    )
    # Reminder still in the future.
    later = await _create_task(
        auth_client,
        title="还早",
        due_at=(now + timedelta(hours=10)).isoformat(),
        remind_before_minutes=30,
    )
    # No reminder configured at all.
    no_reminder = await _create_task(
        auth_client, title="无提醒", due_at=(now + timedelta(minutes=5)).isoformat(),
        remind_before_minutes=None,
    )

    items = (await auth_client.get("/api/tasks/reminders")).json()["items"]
    ids = {item["id"] for item in items}
    assert firing["id"] in ids
    assert later["id"] not in ids, "a reminder in the future must not fire"
    assert no_reminder["id"] not in ids, "a task with no reminder must never fire"

    row = next(item for item in items if item["id"] == firing["id"])
    assert row["title"] == "即将到期"
    assert row["is_overdue"] is False
    assert row["overdue_minutes"] == 0
    assert row["minutes_until_due"] is not None and row["minutes_until_due"] <= 10
    assert row["remind_before_minutes"] == 60

    # A closed task must stop nagging even though its reminder time has passed.
    async with app.state.db.session() as session:
        task = await session.scalar(select(Task).where(Task.id == firing["id"]))
        assert task is not None
        task.status = "done"
        await session.commit()
    after = (await auth_client.get("/api/tasks/reminders")).json()["items"]
    assert firing["id"] not in {item["id"] for item in after}


@pytest.mark.asyncio
async def test_reminders_reports_overdue_tasks(auth_client: httpx.AsyncClient):
    past = datetime.now(UTC) - timedelta(minutes=90)
    task = await _create_task(
        auth_client, title="已逾期", due_at=past.isoformat(), remind_before_minutes=30
    )
    items = (await auth_client.get("/api/tasks/reminders")).json()["items"]
    row = next(item for item in items if item["id"] == task["id"])
    assert row["is_overdue"] is True
    assert row["overdue_minutes"] >= 89
    assert row["minutes_until_due"] <= -89


@pytest.mark.asyncio
async def test_polling_reminders_has_no_side_effects(auth_client: httpx.AsyncClient):
    now = datetime.now(UTC)
    task = await _create_task(
        auth_client,
        title="轮询无副作用",
        due_at=(now + timedelta(minutes=5)).isoformat(),
        remind_before_minutes=30,
    )
    first = (await auth_client.get("/api/tasks/reminders")).json()["items"]
    assert task["id"] in {item["id"] for item in first}

    # Poll a few more times: the banner must keep coming back until dismissed.
    for _ in range(3):
        repeat = (await auth_client.get("/api/tasks/reminders")).json()["items"]
        assert task["id"] in {item["id"] for item in repeat}

    detail = (await auth_client.get(f"/api/tasks/{task['id']}")).json()
    assert detail["reminded_at"] is None, "GET must not stamp reminded_at"
    assert detail["remind_dismissed_at"] is None


@pytest.mark.asyncio
async def test_dismiss_removes_the_reminder_permanently(auth_client: httpx.AsyncClient):
    now = datetime.now(UTC)
    task = await _create_task(
        auth_client,
        title="关闭横幅",
        due_at=(now + timedelta(minutes=5)).isoformat(),
        remind_before_minutes=30,
    )
    before = (await auth_client.get("/api/tasks/reminders")).json()["items"]
    assert task["id"] in {item["id"] for item in before}

    dismissed = await auth_client.post(f"/api/tasks/{task['id']}/reminder/dismiss")
    assert dismissed.status_code == 200, dismissed.text
    body = dismissed.json()
    assert body["ok"] is True
    assert body["task"]["reminded_at"] is not None
    assert body["task"]["remind_dismissed_at"] is not None

    after = (await auth_client.get("/api/tasks/reminders")).json()["items"]
    assert task["id"] not in {item["id"] for item in after}

    # Idempotent: dismissing twice keeps answering 200.
    assert (await auth_client.post(f"/api/tasks/{task['id']}/reminder/dismiss")).status_code == 200


@pytest.mark.asyncio
async def test_dismiss_unknown_task_is_404(auth_client: httpx.AsyncClient):
    response = await auth_client.post("/api/tasks/does-not-exist/reminder/dismiss")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_moving_the_due_date_rearms_the_reminder(auth_client: httpx.AsyncClient):
    """Pushing a deadline must let the banner fire again for the new time."""
    now = datetime.now(UTC)
    task = await _create_task(
        auth_client,
        title="改期重开",
        due_at=(now + timedelta(minutes=5)).isoformat(),
        remind_before_minutes=30,
    )
    await auth_client.post(f"/api/tasks/{task['id']}/reminder/dismiss")
    assert task["id"] not in {
        item["id"] for item in (await auth_client.get("/api/tasks/reminders")).json()["items"]
    }

    moved = await auth_client.patch(
        f"/api/tasks/{task['id']}",
        json={
            "due_at": (now + timedelta(minutes=20)).isoformat(),
            "remind_before_minutes": 60,
        },
    )
    assert moved.status_code == 200, moved.text
    updated = moved.json()
    assert updated["reminded_at"] is None
    assert updated["remind_dismissed_at"] is None
    assert task["id"] in {
        item["id"] for item in (await auth_client.get("/api/tasks/reminders")).json()["items"]
    }


@pytest.mark.asyncio
async def test_renaming_a_task_keeps_the_dismissal(auth_client: httpx.AsyncClient):
    """An edit that does not move the schedule must not resurrect the banner."""
    now = datetime.now(UTC)
    task = await _create_task(
        auth_client,
        title="只改标题",
        due_at=(now + timedelta(minutes=5)).isoformat(),
        remind_before_minutes=30,
    )
    await auth_client.post(f"/api/tasks/{task['id']}/reminder/dismiss")

    renamed = await auth_client.patch(f"/api/tasks/{task['id']}", json={"title": "改过标题"})
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "改过标题"
    assert renamed.json()["remind_dismissed_at"] is not None
    assert task["id"] not in {
        item["id"] for item in (await auth_client.get("/api/tasks/reminders")).json()["items"]
    }


@pytest.mark.asyncio
async def test_task_payload_exposes_reminder_keys_without_dropping_old_ones(
    auth_client: httpx.AsyncClient,
):
    """Only new keys may appear; anything the UI already reads must survive."""
    items = (await auth_client.get("/api/tasks")).json()["items"]
    assert items
    expected = {
        "id", "title", "description", "status", "source_platform", "source_message_id",
        "origin", "assignee_id", "assignee_name", "due_at", "priority", "sync_state",
        "sync_error", "version", "created_at", "updated_at", "closed_at", "links",
        "source_message", "remind_before_minutes", "remind_at", "reminded_at",
        "remind_dismissed_at",
    }
    assert set(items[0]) == expected


@pytest.mark.asyncio
async def test_reminders_route_is_not_swallowed_by_the_task_wildcard(
    auth_client: httpx.AsyncClient,
):
    """/api/tasks/reminders must resolve to the feed, not to GET /{task_id}."""
    response = await auth_client.get("/api/tasks/reminders")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"now", "items"}
    assert body["now"].endswith("Z")


@pytest.mark.asyncio
async def test_patch_can_clear_the_due_date(auth_client: httpx.AsyncClient):
    now = datetime.now(UTC)
    task = await _create_task(
        auth_client, title="清空截止", due_at=(now + timedelta(hours=1)).isoformat()
    )
    cleared = await auth_client.patch(
        f"/api/tasks/{task['id']}", json={"clear_due_at": True}
    )
    assert cleared.status_code == 200
    body = cleared.json()
    assert body["due_at"] is None
    assert body["remind_at"] is None


@pytest.mark.asyncio
async def test_other_users_tasks_are_not_reminded(auth_client: httpx.AsyncClient, client):
    """Reminders are owner-scoped like every other task query."""
    now = datetime.now(UTC)
    task = await _create_task(
        auth_client,
        title="别人的待办",
        due_at=(now + timedelta(minutes=5)).isoformat(),
        remind_before_minutes=30,
    )
    assert task["id"] in {
        item["id"] for item in (await auth_client.get("/api/tasks/reminders")).json()["items"]
    }

    registered = await client.post(
        "/api/auth/register",
        json={"email": "reminder-other@example.com", "password": "pw-123456"},
    )
    assert registered.status_code in {200, 201}, registered.text
    other = (await client.get("/api/tasks/reminders")).json()["items"]
    assert other == []
