"""Task creation must always create the matching todo on Feishu / DingTalk.

Product requirement: creating a task from a Feishu or DingTalk message also
creates the corresponding todo in that platform. The old "同时在平台创建"
checkbox made this opt-out, which is how a task ended up local-only.

Pinned behaviour:
1. ``POST /api/tasks`` with ``sync_platform=false`` STILL creates the platform
   todo for feishu and dingtalk (the flag is no longer an opt-out there).
2. The created task carries one active TaskLink and ``sync_state=synced``.
3. A legacy local-only task can be pushed with ``POST /api/tasks/{id}/sync``;
   calling it twice never creates a second platform todo.
4. A platform failure records ``sync_state=failed`` + ``sync_error`` and a
   later ``/sync`` retry succeeds and links the task.
"""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from backend.app.models import TaskLink
from backend.app.platform.base import PlatformError


async def _message(client: httpx.AsyncClient, platform: str) -> dict:
    items = (await client.get(f"/api/messages?platform={platform}")).json()["items"]
    for item in items:
        if not item.get("task_id"):
            return item
    raise AssertionError(f"seed data has no unlinked {platform} message")


@pytest.mark.asyncio
async def test_feishu_task_creation_always_creates_platform_todo(
    auth_client: httpx.AsyncClient, app
):
    message = await _message(auth_client, "feishu")
    feishu = app.state.adapters.get("feishu")
    before = feishu.calls["create_task"]

    response = await auth_client.post(
        "/api/tasks",
        json={
            "source_message_id": message["id"],
            "title": "飞书强制回传验证",
            "sync_platform": False,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] is True
    task = body["task"]
    assert task["sync_state"] == "synced", task
    assert len(task["links"]) == 1
    assert task["links"][0]["platform"] == "feishu"
    assert feishu.calls["create_task"] == before + 1


@pytest.mark.asyncio
async def test_dingtalk_task_creation_always_creates_platform_todo(
    auth_client: httpx.AsyncClient, app
):
    message = await _message(auth_client, "dingtalk")
    dingtalk = app.state.adapters.get("dingtalk")
    before = dingtalk.calls["create_task"]

    response = await auth_client.post(
        "/api/tasks",
        json={
            "source_message_id": message["id"],
            "title": "钉钉强制回传验证",
            "sync_platform": False,
        },
    )
    assert response.status_code == 200, response.text
    task = response.json()["task"]
    assert task["sync_state"] == "synced", task
    assert [link["platform"] for link in task["links"]] == ["dingtalk"]
    assert dingtalk.calls["create_task"] == before + 1


@pytest.mark.asyncio
async def test_local_only_task_can_be_pushed_and_is_not_duplicated(
    auth_client: httpx.AsyncClient, app
):
    """A task that predates the always-sync behaviour can be backfilled once."""
    from backend.app.models import SyncState, Task

    message = await _message(auth_client, "feishu")
    feishu = app.state.adapters.get("feishu")
    async with app.state.db.session() as session:
        task = Task(
            owner_id=(await session.scalar(select(Task).limit(1))).owner_id
            if await session.scalar(select(Task).limit(1))
            else None,
            title="历史本地待办",
            description="由修复前创建，从未回传",
            status="open",
            source_platform="feishu",
            source_message_id=message["id"],
            origin="message",
            sync_state=SyncState.LOCAL,
        )
        # Prefer the logged-in demo user as owner when available.
        me = (await auth_client.get("/api/auth/me")).json()
        task.owner_id = me["user"]["id"]
        session.add(task)
        await session.commit()
        task_id = task.id

    before = feishu.calls["create_task"]
    pushed = await auth_client.post(f"/api/tasks/{task_id}/sync")
    assert pushed.status_code == 200, pushed.text
    body = pushed.json()
    assert body["sync_state"] == "synced", body
    assert [link["platform"] for link in body["links"]] == ["feishu"]
    assert feishu.calls["create_task"] == before + 1

    # Second push is a no-op: no duplicate platform todo.
    again = await auth_client.post(f"/api/tasks/{task_id}/sync")
    assert again.status_code == 200
    assert len(again.json()["links"]) == 1
    assert feishu.calls["create_task"] == before + 1

    async with app.state.db.session() as session:
        links = (await session.scalars(select(TaskLink).where(TaskLink.task_id == task_id))).all()
    assert len(links) == 1


@pytest.mark.asyncio
async def test_failed_platform_push_can_be_retried_via_sync(
    auth_client: httpx.AsyncClient, app, monkeypatch
):
    from backend.app.platform.mock import MockAdapter

    message = await _message(auth_client, "feishu")

    async def boom(*args, **kwargs):
        raise PlatformError("飞书任务接口不可用", code="feishu_task_unavailable")

    monkeypatch.setattr(MockAdapter, "create_task", boom)
    failed = await auth_client.post(
        "/api/tasks",
        json={"source_message_id": message["id"], "title": "失败后可重试"},
    )
    assert failed.status_code == 200, failed.text
    body = failed.json()["task"]
    assert body["sync_state"] == "failed", body
    assert body["sync_error"] and "不可用" in body["sync_error"]
    assert body["links"] == []
    task_id = body["id"]

    # Restore the real mock and retry through the explicit sync route.
    import backend.app.platform.mock as mock_module

    monkeypatch.undo()
    assert hasattr(mock_module, "MockAdapter")
    retried = await auth_client.post(f"/api/tasks/{task_id}/sync")
    assert retried.status_code == 200, retried.text
    after = retried.json()
    assert after["sync_state"] == "synced", after
    assert len(after["links"]) == 1
    assert after["sync_error"] is None


@pytest.mark.asyncio
async def test_pushing_a_wecom_task_stays_local_with_explanation(
    auth_client: httpx.AsyncClient
):
    message = await _message(auth_client, "wecom")
    response = await auth_client.post(
        "/api/tasks",
        json={"source_message_id": message["id"], "title": "企微待办保持本地"},
    )
    assert response.status_code == 200, response.text
    task = response.json()["task"]
    assert task["sync_state"] == "local"
    assert task["links"] == []
    assert task["sync_error"] and "不支持" in task["sync_error"]
