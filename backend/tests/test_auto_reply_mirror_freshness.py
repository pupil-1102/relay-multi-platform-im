"""Auto-reply on mirrored inbound messages (Feishu user token / DingTalk dws / WeCom).

The personal mirrors are the ONLY receive path for Feishu 1:1 chats and
DingTalk chats, so every real peer message carries ``raw["mirror"] = true``.
The original R-15 guard rejected *every* mirror row, which silently disabled
auto-reply for real peers — the rules existed but never fired.

The guard is now time-bounded: a mirror row is answered only when its platform
timestamp is fresh (a live message arrives within ~one poll interval), so the
history a mirror backfills on first sync or after an outage is still refused.

Pinned behaviour:
1. A fresh mirror inbound row matching a rule gets answered, through
   ``ingest_message`` (the real integration point).
2. Old mirror backfill (platform timestamp an hour ago) is still refused.
3. A fresh mirror row without a platform timestamp is refused.
4. An app/bot sender (Feishu nested ``sender.sender_type``) is refused even
   when fresh.
"""
from __future__ import annotations

import json
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database, utcnow
from backend.app.models import AutoReplyRule, Direction, Message, PlatformAccount, User
from backend.app.platform.mock import MockAdapter
from backend.app.platform.registry import AdapterRegistry
from backend.app.services.auto_reply import maybe_auto_reply
from backend.app.services.events import EventBus
from backend.app.services.ingest import InboundMessageData, ingest_message

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        seed_demo=False,
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        **overrides,
    )


@asynccontextmanager
async def scratch_db(**overrides):
    root = SCRATCH / f"auto-reply-mirror-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    settings = _settings(
        database_url=f"sqlite+aiosqlite:///{(root / 'app.db').as_posix()}",
        data_dir=root,
        file_dir=root / "files",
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
        owner = User(display_name="演示用户")
        session.add(owner)
        await session.flush()
        session.add(
            PlatformAccount(
                user_id=owner.id,
                platform="feishu",
                platform_user_id="ou_owner",
                display_name="演示用户",
                status="connected",
            )
        )
        await session.commit()
        return owner.id


async def _rule(db: Database, owner_id: str, **overrides) -> str:
    async with db.session() as session:
        rule = AutoReplyRule(
            owner_id=owner_id,
            name="报价咨询自动回复",
            platform=None,
            match_type="keyword",
            keywords="报价,价格,多少钱",
            reply_text="您好 {{sender_name}}，报价稍后回复您。",
            enabled=True,
            priority=50,
            cooldown_seconds=60,
            **overrides,
        )
        session.add(rule)
        await session.commit()
        return rule.id


def _mirror_flags(*, fresh_seconds: int = 5, sender_type: str | None = None) -> dict:
    raw: dict = {"mirror": True, "message_id": "m", "senderId": "open_peer"}
    if sender_type is not None:
        raw["sender"] = {"id": "ou_peer", "sender_type": sender_type}
    return raw


@pytest.mark.asyncio
async def test_fresh_mirror_inbound_reaches_auto_reply():
    """A live mirrored message (the normal receive path) is answered."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        rule_id = await _rule(db, owner_id)
        fake = MockAdapter("feishu")
        adapters = AdapterRegistry({"feishu": fake}, demo_mode=False)
        bus = EventBus()
        sent_at = utcnow() - timedelta(seconds=5)

        async with db.session() as session:
            await ingest_message(
                session,
                settings=settings,
                bus=bus,
                owner_id=owner_id,
                adapters=adapters,
                data=InboundMessageData(
                    platform="feishu",
                    platform_msg_id="om_fresh_mirror",
                    text="你们的方案多少钱",
                    chat_id="oc_chat_fresh",
                    chat_type="direct",
                    sender_platform_id="ou_peer",
                    sender_name="对方",
                    direction="inbound",
                    platform_created_at=sent_at,
                    raw={"mirror": True, "message_id": "om_fresh_mirror", "sender": {"id": "ou_peer", "sender_type": "user"}},
                ),
            )
            replies = [
                row
                for row in (
                    await session.scalars(
                        select(Message).where(Message.platform_chat_id == "oc_chat_fresh")
                    )
                ).all()
                if row.auto_reply_rule_id
            ]
        assert len(replies) == 1, "a fresh mirror inbound must trigger exactly one reply"
        assert replies[0].auto_reply_rule_id == rule_id
        assert replies[0].direction == Direction.OUTBOUND
        assert fake.outbox_for("reply"), fake.outbox


@pytest.mark.asyncio
async def test_old_mirror_backfill_is_still_refused():
    """History backfilled on first sync (old platform timestamp) stays silent."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        await _rule(db, owner_id)
        fake = MockAdapter("feishu")
        adapters = AdapterRegistry({"feishu": fake}, demo_mode=False)
        bus = EventBus()

        async with db.session() as session:
            await ingest_message(
                session,
                settings=settings,
                bus=bus,
                owner_id=owner_id,
                adapters=adapters,
                data=InboundMessageData(
                    platform="feishu",
                    platform_msg_id="om_old_mirror",
                    text="报价多少",
                    chat_id="oc_chat_old",
                    chat_type="direct",
                    sender_platform_id="ou_peer",
                    sender_name="对方",
                    direction="inbound",
                    platform_created_at=utcnow() - timedelta(hours=1),
                    raw={"mirror": True, "sender": {"id": "ou_peer", "sender_type": "user"}},
                ),
            )
            rows = (await session.scalars(select(Message))).all()
        assert all(row.auto_reply_rule_id is None for row in rows)
        assert fake.outbox == []


@pytest.mark.asyncio
async def test_fresh_mirror_without_platform_timestamp_is_refused():
    """No platform timestamp means we cannot prove the row is live."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        await _rule(db, owner_id)
        fake = MockAdapter("feishu")
        adapters = AdapterRegistry({"feishu": fake}, demo_mode=False)
        bus = EventBus()
        async with db.session() as session:
            await ingest_message(
                session,
                settings=settings,
                bus=bus,
                owner_id=owner_id,
                adapters=adapters,
                data=InboundMessageData(
                    platform="feishu",
                    platform_msg_id="om_no_ts",
                    text="报价多少",
                    chat_id="oc_chat_nots",
                    chat_type="direct",
                    sender_platform_id="ou_peer",
                    sender_name="对方",
                    direction="inbound",
                    raw={"mirror": True},
                ),
            )
            rows = (await session.scalars(select(Message))).all()
        assert all(row.auto_reply_rule_id is None for row in rows)
        assert fake.outbox == []


@pytest.mark.asyncio
async def test_fresh_mirror_from_bot_sender_is_refused():
    """Feishu mirrors nest the sender descriptor; app senders are never answered."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        await _rule(db, owner_id)
        fake = MockAdapter("feishu")
        adapters = AdapterRegistry({"feishu": fake}, demo_mode=False)
        bus = EventBus()
        async with db.session() as session:
            await ingest_message(
                session,
                settings=settings,
                bus=bus,
                owner_id=owner_id,
                adapters=adapters,
                data=InboundMessageData(
                    platform="feishu",
                    platform_msg_id="om_bot_fresh",
                    text="报价提醒",
                    chat_id="oc_chat_bot",
                    chat_type="direct",
                    sender_platform_id="cli_testbot",
                    sender_name="账号安全中心",
                    direction="inbound",
                    platform_created_at=utcnow() - timedelta(seconds=5),
                    raw={
                        "mirror": True,
                        "sender": {"id": "cli_testbot", "sender_type": "app"},
                    },
                ),
            )
            rows = (await session.scalars(select(Message))).all()
        assert all(row.auto_reply_rule_id is None for row in rows)
        assert fake.outbox == []


@pytest.mark.asyncio
async def test_fresh_mirror_dingtalk_inbound_reaches_auto_reply():
    """DingTalk mirror rows are plain (sender is a string), fresh rows answer."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        rule_id = await _rule(db, owner_id)
        fake = MockAdapter("dingtalk")
        adapters = AdapterRegistry({"dingtalk": fake}, demo_mode=False)
        bus = EventBus()
        async with db.session() as session:
            await ingest_message(
                session,
                settings=settings,
                bus=bus,
                owner_id=owner_id,
                adapters=adapters,
                data=InboundMessageData(
                    platform="dingtalk",
                    platform_msg_id="msg_fresh_dt",
                    text="报价发我",
                    chat_id="cid_direct_fresh",
                    chat_type="direct",
                    sender_platform_id="open_peer_dt",
                    sender_name="对方",
                    direction="inbound",
                    platform_created_at=utcnow() - timedelta(seconds=5),
                    raw={"mirror": True, "messageId": "msg_fresh_dt", "sender": "对方", "senderId": "open_peer_dt"},
                ),
            )
            replies = [
                row
                for row in (await session.scalars(select(Message))).all()
                if row.auto_reply_rule_id
            ]
        assert len(replies) == 1
        assert replies[0].auto_reply_rule_id == rule_id
        assert fake.outbox_for("reply"), fake.outbox


@pytest.mark.asyncio
async def test_fresh_mirror_is_refused_when_disabled_by_setting():
    async with scratch_db(auto_reply_enabled=False) as (settings, db, _root):
        owner_id = await _owner(db)
        await _rule(db, owner_id)
        fake = MockAdapter("feishu")
        adapters = AdapterRegistry({"feishu": fake}, demo_mode=False)
        bus = EventBus()
        async with db.session() as session:
            await ingest_message(
                session,
                settings=settings,
                bus=bus,
                owner_id=owner_id,
                adapters=adapters,
                data=InboundMessageData(
                    platform="feishu",
                    platform_msg_id="om_fresh_disabled",
                    text="报价多少",
                    chat_id="oc_chat_disabled",
                    chat_type="direct",
                    sender_platform_id="ou_peer",
                    sender_name="对方",
                    direction="inbound",
                    platform_created_at=utcnow() - timedelta(seconds=5),
                    raw={"mirror": True},
                ),
            )
            rows = (await session.scalars(select(Message))).all()
        assert all(row.auto_reply_rule_id is None for row in rows)
        assert fake.outbox == []
