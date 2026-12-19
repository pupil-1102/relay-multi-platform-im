"""Account isolation for conversations left over from the previous Feishu app.

The operator switched Feishu apps (a new app id + new OAuth). Feishu open_ids
are app-scoped, so chats from the old app cannot be addressed anymore, yet
their ``messages`` rows stay in the database (history is never deleted).
The sidebar must show only conversations the *current* app can still see:
old-app chats are marked ``account_isolated`` on ``conversation_reads``.

Pinned behaviour:
1. ``reconcile_feishu_conversations`` isolates chats the current app cannot
   see (not in the visible chat list and with no current-app identity among
   their senders/receivers), revives them when they reappear, and is
   idempotent.
2. Isolated conversations disappear from the browse list, from ``?q=`` search
   and from the ``include_hidden`` toggle, and do not inflate the unread
   badge. Direct id access still returns the messages.
3. A fresh inbound message in an isolated chat revives it (that chat is
   visibly reachable by definition).
4. Isolation never touches the operator's own ``hidden`` flag.
"""
from __future__ import annotations

import shutil
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import ConversationRead, Message, PlatformAccount, User
from backend.app.services.conversation_isolation import reconcile_feishu_conversations


def _scratch():
    from pathlib import Path

    return Path(__file__).resolve().parents[2] / ".tmp"


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        feishu_app_id="cli_new_app",
        feishu_app_secret="secret",
        **overrides,
    )


@asynccontextmanager
async def scratch_db(**overrides):
    from pathlib import Path

    root = _scratch() / f"feishu-conv-iso-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    settings = _settings(
        database_url=f"sqlite+aiosqlite:///{(root / 'app.db').as_posix()}",
        data_dir=root,
        file_dir=root / "files",
        seed_demo=False,
        **overrides,
    )
    db = Database(settings)
    await db.init()
    try:
        yield settings, db, root
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


async def _owner(db: Database) -> str:
    async with db.session() as session:
        owner = User(display_name="管理员", email="owner@example.com")
        session.add(owner)
        await session.flush()
        session.add(
            PlatformAccount(
                user_id=owner.id,
                platform="feishu",
                platform_user_id="ou_current_owner",
                display_name="管理员",
                status="connected",
            )
        )
        await session.commit()
        return owner.id


async def _add_chat(
    db: Database, owner_id: str, chat_id: str, *sender_ids: str, **kw
) -> None:
    async with db.session() as session:
        session.add_all(
            [
                Message(
                    owner_id=owner_id,
                    platform="feishu",
                    direction="inbound",
                    platform_msg_id=f"om_{chat_id}_{i}",
                    platform_chat_id=chat_id,
                    chat_type="direct",
                    sender_platform_id=sender_id or None,
                    sender_name="某人",
                    content_type="text",
                    text="历史消息",
                )
                for i, sender_id in enumerate(sender_ids or ("",))
            ]
        )
        await session.commit()


@pytest.mark.asyncio
async def test_reconcile_isolates_old_chats_and_keeps_current_ones():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        # oc_live: returned by the current app's discovery
        await _add_chat(db, owner_id, "oc_live", "ou_current_peer")
        # oc_owned_by_current: not in the visible list, but its messages carry
        #   the current owner's open_id => definitely current-app data.
        await _add_chat(db, owner_id, "oc_owned_by_current", "ou_current_owner")
        # oc_old: only old-app identities => isolate.
        await _add_chat(db, owner_id, "oc_old", "ou_old_owner", "ou_old_peer")

        async with db.session() as session:
            first = await reconcile_feishu_conversations(
                session,
                owner_id=owner_id,
                visible_chat_ids={"oc_live"},
                app_id="cli_new_app",
            )
        assert first["isolated"] == 1, first
        assert first["revived"] == 0

        async with db.session() as session:
            rows = {
                row.platform_chat_id: row
                for row in (
                    await session.scalars(select(ConversationRead))
                ).all()
            }
        assert rows["oc_old"].account_isolated is True
        assert rows["oc_old"].account_isolation_reason
        assert "oc_live" not in rows or rows["oc_live"].account_isolated is False
        assert (
            "oc_owned_by_current" not in rows
            or rows["oc_owned_by_current"].account_isolated is False
        )

        # Idempotent: a second pass changes nothing.
        async with db.session() as session:
            second = await reconcile_feishu_conversations(
                session,
                owner_id=owner_id,
                visible_chat_ids={"oc_live"},
                app_id="cli_new_app",
            )
        assert second["isolated"] == 0 and second["revived"] == 0

        # The visible list changes: oc_old becomes visible again => revived.
        async with db.session() as session:
            third = await reconcile_feishu_conversations(
                session,
                owner_id=owner_id,
                visible_chat_ids={"oc_live", "oc_old"},
                app_id="cli_new_app",
            )
        assert third["revived"] == 1, third
        async with db.session() as session:
            row = await session.scalar(
                select(ConversationRead).where(
                    ConversationRead.platform_chat_id == "oc_old"
                )
            )
        assert row.account_isolated is False
        assert row.account_isolation_reason is None


@pytest.mark.asyncio
async def test_isolation_does_not_touch_hidden_flag():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        await _add_chat(db, owner_id, "oc_old", "ou_old_peer")
        await _add_chat(db, owner_id, "oc_user_hidden", "ou_current_owner")
        async with db.session() as session:
            session.add(
                ConversationRead(
                    owner_id=owner_id,
                    platform="feishu",
                    platform_chat_id="oc_user_hidden",
                    hidden=True,
                )
            )
            await session.commit()
            await reconcile_feishu_conversations(
                session,
                owner_id=owner_id,
                visible_chat_ids=set(),
                app_id="cli_new_app",
            )
        async with db.session() as session:
            rows = {
                row.platform_chat_id: row
                for row in (await session.scalars(select(ConversationRead))).all()
            }
        assert rows["oc_old"].account_isolated is True
        assert rows["oc_old"].hidden is False
        # The operator's own hide survives the isolation pass untouched.
        assert rows["oc_user_hidden"].hidden is True
        assert rows["oc_user_hidden"].account_isolated is False


async def _feishu_conversations(client: httpx.AsyncClient, **params) -> list[dict]:
    response = await client.get("/api/conversations", params={"platform": "feishu", **params})
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _set_isolated(app, owner_id: str, conversation: dict, isolated: bool) -> None:
    from datetime import UTC, datetime

    async with app.state.db.session() as session:
        row = await session.scalar(
            select(ConversationRead).where(
                ConversationRead.platform == "feishu",
                ConversationRead.platform_chat_id == conversation["platform_chat_id"],
            )
        )
        if row is None:
            row = ConversationRead(
                owner_id=owner_id,
                platform="feishu",
                platform_chat_id=conversation["platform_chat_id"],
            )
            session.add(row)
        row.account_isolated = isolated
        row.account_isolated_at = datetime.now(UTC) if isolated else None
        row.account_isolation_reason = "旧飞书应用会话" if isolated else None
        await session.commit()


async def _owner_id(client: httpx.AsyncClient) -> str:
    me = (await client.get("/api/auth/me")).json()
    return (me.get("user") or me)["id"]


@pytest.mark.asyncio
async def test_isolated_conversation_hidden_from_browse_search_and_hidden_toggle(
    app, auth_client
):
    items = await _feishu_conversations(auth_client)
    assert items, "demo seed must contain a Feishu conversation"
    target = items[0]
    owner_id = await _owner_id(auth_client)
    await _set_isolated(app, owner_id, target, True)

    browse = await _feishu_conversations(auth_client)
    assert all(item["id"] != target["id"] for item in browse)

    searched = await _feishu_conversations(auth_client, q=target["title"])
    assert all(item["id"] != target["id"] for item in searched), "isolation is not just a filter of browse"

    with_hidden = await _feishu_conversations(auth_client, include_hidden="true")
    assert all(item["id"] != target["id"] for item in with_hidden)

    # History stays reachable by direct id — nothing was deleted.
    detail = await auth_client.get(f"/api/conversations/{target['id']}/messages")
    assert detail.status_code == 200, detail.text
    assert detail.json()["items"]


@pytest.mark.asyncio
async def test_isolated_conversation_does_not_inflate_unread(app, auth_client):
    items = await _feishu_conversations(auth_client)
    assert items
    target = items[0]
    owner_id = await _owner_id(auth_client)

    # Normalise read state so the arithmetic is exact.
    await auth_client.post(f"/api/conversations/{target['id']}/read")
    baseline = (await auth_client.get("/api/overview")).json()["unread"]

    async with app.state.db.session() as session:
        session.add(
            Message(
                owner_id=owner_id,
                platform="feishu",
                direction="inbound",
                platform_msg_id=f"om_iso_unread_{uuid.uuid4().hex[:6]}",
                platform_chat_id=target["platform_chat_id"],
                chat_type=target["chat_type"],
                sender_name="某人",
                sender_platform_id="ou_x",
                content_type="text",
                text="未读隔离验证",
            )
        )
        await session.commit()

    unread_with = (await auth_client.get("/api/overview")).json()["unread"]
    assert unread_with == baseline + 1

    await _set_isolated(app, owner_id, target, True)
    assert (await auth_client.get("/api/overview")).json()["unread"] == baseline

    await _set_isolated(app, owner_id, target, False)
    assert (await auth_client.get("/api/overview")).json()["unread"] == unread_with


@pytest.mark.asyncio
async def test_new_inbound_message_revives_an_isolated_conversation(app, auth_client):
    items = await _feishu_conversations(auth_client)
    assert items
    target = items[0]
    owner_id = await _owner_id(auth_client)
    await _set_isolated(app, owner_id, target, True)
    assert all(item["id"] != target["id"] for item in await _feishu_conversations(auth_client))

    response = await auth_client.post(
        "/api/dev/messages",
        json={
            "platform": "feishu",
            "text": "隔离后新消息",
            "chat_id": target["platform_chat_id"],
            "chat_type": target["chat_type"],
        },
    )
    assert response.status_code == 200, response.text

    revived = await _feishu_conversations(auth_client)
    assert any(item["id"] == target["id"] for item in revived), "new mail must un-isolate the chat"
