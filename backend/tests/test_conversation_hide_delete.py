"""Hide / delete conversations.

The two operations are easy to confuse, so these tests pin the distinction:

* **hide** keeps everything and only takes the row out of the sidebar browse
  list. It must stay reachable by id and by ``?q=`` search, because the user
  asked to be able to find a hidden conversation and keep talking in it.
* **delete** is physical and irreversible: messages go, ``files`` and
  ``unified_tasks`` stay. The FK on ``files.message_id`` is
  ``ON DELETE SET NULL``, but ``Message.files`` is mapped with
  ``cascade="all, delete-orphan"``, so an ORM-level delete would destroy the
  attachments. The delete path therefore detaches files first; the file test
  below is the regression guard for that, and it asserts on the row *and* on
  ``/api/files`` visibility (a kept file that no longer lists is not kept).
"""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select

from backend.app.models import FileRecord, Message, Task


async def _conversations(client: httpx.AsyncClient, **params) -> list[dict]:
    response = await client.get("/api/conversations", params=params)
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _conversation_with_files(client: httpx.AsyncClient) -> tuple[dict, list[dict]]:
    """Pick a seed conversation that actually owns attachments."""
    for conversation in await _conversations(client):
        detail = await client.get(f"/api/conversations/{conversation['id']}/messages")
        assert detail.status_code == 200
        messages = detail.json()["items"]
        if any(message["files"] for message in messages):
            return conversation, messages
    raise AssertionError("seed data should contain a conversation with attachments")


@pytest.mark.asyncio
async def test_hidden_conversation_leaves_list_but_stays_searchable(
    auth_client: httpx.AsyncClient
):
    target, _ = await _conversation_with_files(auth_client)
    before = await _conversations(auth_client)
    assert any(item["id"] == target["id"] for item in before)
    # New key, present on every row, and false by default.
    assert all(item["hidden"] is False for item in before)

    hidden = await auth_client.post(f"/api/conversations/{target['id']}/hide")
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["hidden"] is True

    after = await _conversations(auth_client)
    assert len(after) == len(before) - 1
    assert all(item["id"] != target["id"] for item in after)

    # The whole point of hiding rather than deleting: it is still findable.
    needle = target["last_message"][:6]
    found = await _conversations(auth_client, q=needle)
    assert any(item["id"] == target["id"] for item in found), "search must reach hidden rows"
    assert next(item for item in found if item["id"] == target["id"])["hidden"] is True

    # ...and it can still be opened and continued.
    detail = await auth_client.get(f"/api/conversations/{target['id']}/messages")
    assert detail.status_code == 200, "a hidden conversation must not 404"
    assert detail.json()["items"]

    # include_hidden brings it back into the browse list.
    shown = await _conversations(auth_client, include_hidden="true")
    assert any(item["id"] == target["id"] for item in shown)


@pytest.mark.asyncio
async def test_unhide_restores_the_conversation(auth_client: httpx.AsyncClient):
    target, _ = await _conversation_with_files(auth_client)
    before = await _conversations(auth_client)

    await auth_client.post(f"/api/conversations/{target['id']}/hide")
    assert len(await _conversations(auth_client)) == len(before) - 1

    restored = await auth_client.post(f"/api/conversations/{target['id']}/unhide")
    assert restored.status_code == 200
    assert restored.json()["hidden"] is False

    after = await _conversations(auth_client)
    assert len(after) == len(before)
    row = next(item for item in after if item["id"] == target["id"])
    assert row["hidden"] is False


@pytest.mark.asyncio
async def test_hide_is_idempotent_and_rejects_unknown_conversation(
    auth_client: httpx.AsyncClient
):
    target, _ = await _conversation_with_files(auth_client)
    first = await auth_client.post(f"/api/conversations/{target['id']}/hide")
    second = await auth_client.post(f"/api/conversations/{target['id']}/hide")
    assert first.status_code == second.status_code == 200
    assert second.json()["hidden"] is True

    missing = await auth_client.post("/api/conversations/bm90LWEtY2hhdA/hide")
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_hidden_conversation_does_not_inflate_unread(auth_client: httpx.AsyncClient):
    """A badge you cannot clear is worse than no badge: hidden chats are excluded.

    Built around a brand-new unread message so the numbers are unambiguous: the
    chat contributes exactly one unread, hiding it must remove exactly one, and
    unhiding must put it back.
    """
    target, _ = await _conversation_with_files(auth_client)

    # Mark the conversation read first, so the only unread left is the one this
    # test injects and the arithmetic is exact regardless of seed state.
    await auth_client.post(f"/api/conversations/{target['id']}/read")
    baseline = (await auth_client.get("/api/overview")).json()["unread"]

    # One guaranteed-unread inbound message in the target conversation.
    await auth_client.post(
        "/api/dev/messages",
        json={
            "platform": target["platform"],
            "text": "未读计数验证",
            "chat_id": target["platform_chat_id"],
            "chat_type": target["chat_type"],
        },
    )
    unread_with = (await auth_client.get("/api/overview")).json()["unread"]
    assert unread_with == baseline + 1

    await auth_client.post(f"/api/conversations/{target['id']}/hide")
    unread_hidden = (await auth_client.get("/api/overview")).json()["unread"]
    assert unread_hidden == baseline, "the hidden conversation's unread must drop"

    # Unhiding restores the exact accounting: nothing was silently discarded.
    await auth_client.post(f"/api/conversations/{target['id']}/unhide")
    assert (await auth_client.get("/api/overview")).json()["unread"] == unread_with


@pytest.mark.asyncio
async def test_delete_requires_explicit_confirmation(auth_client: httpx.AsyncClient):
    target, messages = await _conversation_with_files(auth_client)
    refused = await auth_client.delete(f"/api/conversations/{target['id']}")
    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert "confirm" in detail and "不可恢复" in detail

    # Wrong value is not good enough either.
    still_refused = await auth_client.delete(
        f"/api/conversations/{target['id']}", params={"confirm": "false"}
    )
    assert still_refused.status_code == 400

    # Nothing was touched.
    detail = await auth_client.get(f"/api/conversations/{target['id']}/messages")
    assert detail.status_code == 200
    assert len(detail.json()["items"]) == len(messages)


@pytest.mark.asyncio
async def test_delete_removes_messages_but_keeps_files(
    auth_client: httpx.AsyncClient, app
):
    target, messages = await _conversation_with_files(auth_client)
    file_ids = [item["id"] for message in messages for item in message["files"]]
    assert file_ids, "fixture must own attachments"
    kept_titles = [item["title"] for item in (await auth_client.get("/api/tasks")).json()["items"]]
    assert kept_titles

    visible_before = {item["id"] for item in (await auth_client.get("/api/files")).json()["items"]}
    assert set(file_ids) <= visible_before

    response = await auth_client.delete(
        f"/api/conversations/{target['id']}", params={"confirm": "true"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["deleted_messages"] == len(messages)
    assert body["files_kept"] == len(file_ids)

    # Conversation is gone.
    gone = await auth_client.get(f"/api/conversations/{target['id']}/messages")
    assert gone.status_code == 404
    assert all(
        item["id"] != target["id"] for item in await _conversations(auth_client)
    )

    # Files survive in the database, detached rather than deleted.
    async with app.state.db.session() as session:
        surviving = (
            await session.scalars(select(FileRecord).where(FileRecord.id.in_(file_ids)))
        ).all()
        assert len(surviving) == len(file_ids), "every attachment must survive deletion"
        assert all(record.message_id is None for record in surviving)
        remaining_messages = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.platform == target["platform"],
                Message.platform_chat_id == target["platform_chat_id"],
            )
        )
        assert remaining_messages == 0

    # A file row is not enough: it must still be reachable through the API.
    visible_after = {item["id"] for item in (await auth_client.get("/api/files")).json()["items"]}
    assert set(file_ids) <= visible_after, "kept files must stay in the file drawer"

    # Tasks are untouched, including the ones sourced from deleted messages.
    tasks_after = (await auth_client.get("/api/tasks")).json()["items"]
    assert [item["title"] for item in tasks_after] == kept_titles
    async with app.state.db.session() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == len(kept_titles)


@pytest.mark.asyncio
async def test_delete_clears_read_state_so_future_messages_are_visible(
    auth_client: httpx.AsyncClient, app
):
    target, _ = await _conversation_with_files(auth_client)
    await auth_client.post(f"/api/conversations/{target['id']}/hide")

    response = await auth_client.delete(
        f"/api/conversations/{target['id']}", params={"confirm": "true"}
    )
    assert response.status_code == 200

    # A new inbound message in the same chat must produce a visible conversation
    # with unread messages — not one that inherits the deleted row's hidden flag.
    await auth_client.post(
        "/api/dev/messages",
        json={
            "platform": target["platform"],
            "text": "删除后新消息",
            "chat_id": target["platform_chat_id"],
            "chat_type": target["chat_type"],
        },
    )
    listed = await _conversations(auth_client)
    revived = next(
        (item for item in listed if item["platform"] == target["platform"]
         and item["platform_chat_id"] == target["platform_chat_id"]),
        None,
    )
    assert revived is not None, "a fresh message must recreate the conversation"
    assert revived["hidden"] is False
    assert revived["unread_count"] >= 1


@pytest.mark.asyncio
async def test_new_inbound_message_unhides_the_conversation(auth_client: httpx.AsyncClient):
    """A hidden chat that receives mail must come back.

    Hidden conversations are excluded from both the sidebar and the unread
    count, so leaving the flag set on new activity would swallow the message
    entirely: the user would never see that a reply arrived.
    """
    target, _ = await _conversation_with_files(auth_client)
    await auth_client.post(f"/api/conversations/{target['id']}/hide")
    assert all(
        item["id"] != target["id"] for item in await _conversations(auth_client)
    )

    await auth_client.post(
        "/api/dev/messages",
        json={
            "platform": target["platform"],
            "text": "隐藏之后的新消息",
            "chat_id": target["platform_chat_id"],
            "chat_type": target["chat_type"],
        },
    )

    listed = await _conversations(auth_client)
    revived = next(
        (item for item in listed if item["id"] == target["id"]), None
    )
    assert revived is not None, "new activity must bring the conversation back"
    assert revived["hidden"] is False
    assert revived["unread_count"] >= 1


@pytest.mark.asyncio
async def test_delete_is_idempotent_enough_to_report_404(auth_client: httpx.AsyncClient):
    target, _ = await _conversation_with_files(auth_client)
    first = await auth_client.delete(
        f"/api/conversations/{target['id']}", params={"confirm": "true"}
    )
    assert first.status_code == 200
    second = await auth_client.delete(
        f"/api/conversations/{target['id']}", params={"confirm": "true"}
    )
    assert second.status_code == 404
