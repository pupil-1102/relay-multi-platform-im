"""Task mutations must tell the event bus, so other tabs stay in sync.

``useWebSocket.ts`` / ``Layout.tsx`` invalidate ``["tasks"]`` on ``task.updated``
and ``task.action``. A route that commits without publishing only refreshes the
tab that made the call; every other open tab shows stale data until a manual
reload. These tests pin the publish contract for the task-mutating routes.

Defects found in this round and guarded here:

* ``PATCH /api/tasks/{id}`` committed and published nothing.
* ``POST /api/tasks/{id}/action`` publishes ``task.updated`` + ``task.action``
  on a *fresh* action (from the service), but the idempotent-replay branch
  (same ``client_action_id`` retried) returned without any event.
"""
from __future__ import annotations

import uuid

import httpx
import pytest

from backend.app.services.events import EventBus


class RecordingBus(EventBus):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, dict]] = []
        self.owners: list[str | None] = []

    async def publish(
        self, event_type: str, data: dict, *, owner_id: str | None = None
    ) -> None:
        self.events.append((event_type, data))
        self.owners.append(owner_id)
        await super().publish(event_type, data, owner_id=owner_id)

    def types(self) -> list[str]:
        return [event_type for event_type, _ in self.events]


@pytest.fixture
async def recording_bus(app):
    """Swap the app's bus for a recording one before any request is served."""
    bus = RecordingBus()
    app.state.bus = bus
    return bus


async def _task(auth_client: httpx.AsyncClient) -> dict:
    return (await auth_client.get("/api/tasks")).json()["items"][0]


@pytest.mark.asyncio
async def test_patch_publishes_task_updated(auth_client, recording_bus):
    task = await _task(auth_client)
    recording_bus.events.clear()

    response = await auth_client.patch(f"/api/tasks/{task['id']}", json={"title": "跨标签页可见"})

    assert response.status_code == 200, response.text
    assert recording_bus.types() == ["task.updated"]
    event_type, data = recording_bus.events[0]
    assert data["id"] == task["id"]
    assert data["title"] == "跨标签页可见"


@pytest.mark.asyncio
async def test_fresh_action_publishes_updated_and_action(auth_client, recording_bus):
    task = await _task(auth_client)
    recording_bus.events.clear()

    response = await auth_client.post(
        f"/api/tasks/{task['id']}/action",
        json={"client_action_id": uuid.uuid4().hex, "target_status": "done"},
    )

    assert response.status_code == 200, response.text
    assert recording_bus.types() == ["task.updated", "task.action"]
    assert recording_bus.events[0][1]["id"] == task["id"]
    assert recording_bus.events[1][1]["task_id"] == task["id"]
    # Exactly one task.updated: a second one at the route would double-fire
    # every tab's invalidation.
    assert recording_bus.types().count("task.updated") == 1


@pytest.mark.asyncio
async def test_action_idempotent_replay_still_publishes_task_updated(auth_client, recording_bus):
    task = await _task(auth_client)
    client_action_id = uuid.uuid4().hex
    first = await auth_client.post(
        f"/api/tasks/{task['id']}/action",
        json={"client_action_id": client_action_id, "target_status": "done"},
    )
    assert first.status_code == 200, first.text
    first_action_id = first.json()["action"]["id"]
    recording_bus.events.clear()

    # Retried request (e.g. client lost the first response): same client_action_id.
    replay = await auth_client.post(
        f"/api/tasks/{task['id']}/action",
        json={"client_action_id": client_action_id, "target_status": "done"},
    )

    assert replay.status_code == 200, replay.text
    assert replay.json()["action"]["id"] == first_action_id, "must return the original action"
    # The retrying tab (and others) learn the current state, without a
    # duplicate task.action for an action that already ran.
    assert recording_bus.types() == ["task.updated"]
    assert recording_bus.events[0][1]["id"] == task["id"]
