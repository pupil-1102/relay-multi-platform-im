"""P0-1: historical inbound attribution self-heal + human/bot coverage.

The real database had 140 inbound messages, 47 of which matched a bound
``platform_accounts`` row, but only 1 carried ``sender_user_id``: the account
was bound/synced *after* ingestion, and the ingest-time lookup never ran again.
These tests pin the repair (idempotent, inbound-only, never overwriting an
existing owner), the wiring on the binding path, and the additive coverage
keys that separate bot/application senders from human ones.
"""
from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from backend.app.models import (
    Direction,
    Message,
    PlatformAccount,
    User,
)
from backend.app.services.auth import _upsert_identity
from backend.app.services.people import (
    backfill_all_sender_attribution,
    backfill_sender_attribution,
)

pytestmark = pytest.mark.asyncio


async def _owner(session) -> User:
    return await session.scalar(select(User).where(User.email == "demo@relay.local"))


async def _add_inbound(
    session,
    owner_id: str,
    *,
    platform: str,
    msg_id: str,
    sender_platform_id: str | None,
    sender_user_id: str | None = None,
    direction: Direction = Direction.INBOUND,
) -> Message:
    message = Message(
        owner_id=owner_id,
        platform=platform,
        direction=direction,
        platform_msg_id=msg_id,
        platform_chat_id="oc_hist",
        sender_platform_id=sender_platform_id,
        sender_name="历史发送方",
        sender_user_id=sender_user_id,
        content_type="text",
        text="历史消息",
    )
    session.add(message)
    await session.flush()
    return message


async def test_historical_message_is_backfilled_when_account_is_bound(auth_client, app):
    """A message ingested before the account existed gains its sender after bind."""
    async with app.state.db.session() as session:
        owner = await _owner(session)
        target = User(email="late.bind@relay.local", display_name="后来绑定的人")
        session.add(target)
        await session.flush()
        old = await _add_inbound(
            session,
            owner.id,
            platform="feishu",
            msg_id="p0-1-before-bind",
            sender_platform_id="ou_test0000000000000000000000000003",
            sender_user_id=None,
        )
        # Another owner's message with the same handle must stay untouched: the
        # repair is scoped to the operator (owner) whose account was bound.
        other = User(email="other.owner@relay.local", display_name="另一个收件人")
        session.add(other)
        await session.flush()
        foreign = await _add_inbound(
            session,
            other.id,
            platform="feishu",
            msg_id="p0-1-other-owner",
            sender_platform_id="ou_test0000000000000000000000000003",
            sender_user_id=None,
        )
        await session.commit()
        old_id, target_id, foreign_id = old.id, target.id, foreign.id

    # Binding produces the PlatformAccount, then the backfill runs.
    async with app.state.db.session() as session:
        session.add(
            PlatformAccount(
                user_id=target_id,
                platform="feishu",
                platform_user_id="ou_test0000000000000000000000000003",
                display_name="后来绑定的人",
                status="connected",
            )
        )
        await session.commit()
        updated = await backfill_sender_attribution(session, owner.id, "feishu")
        await session.commit()
        assert updated == 1
        assert (await session.get(Message, old_id)).sender_user_id == target_id
        assert (await session.get(Message, foreign_id)).sender_user_id is None


async def test_backfill_only_touches_inbound_and_never_overwrites(auth_client, app):
    """Existing attribution and outbound rows are left alone; rerun is a no-op."""
    async with app.state.db.session() as session:
        owner = await _owner(session)
        target = User(email="existing.owner@relay.local", display_name="已有归属")
        session.add(target)
        await session.flush()
        # Outbound row from the same handle: must never be re-attributed.
        outbound = await _add_inbound(
            session,
            owner.id,
            platform="dingtalk",
            msg_id="p0-1-outbound",
            sender_platform_id="staff_any",
            sender_user_id=None,
            direction=Direction.OUTBOUND,
        )
        # Inbound row already pointing at someone else: must not be changed.
        already = await _add_inbound(
            session,
            owner.id,
            platform="dingtalk",
            msg_id="p0-1-already",
            sender_platform_id="staff_any",
            sender_user_id=target.id,
        )
        # Inbound row with a non-null but *different* user must also survive.
        other_person = User(email="other.person@relay.local", display_name="别的人")
        session.add(other_person)
        await session.flush()
        pointed = await _add_inbound(
            session,
            owner.id,
            platform="dingtalk",
            msg_id="p0-1-pointed",
            sender_platform_id="staff_any",
            sender_user_id=other_person.id,
        )
        unlinked = await _add_inbound(
            session,
            owner.id,
            platform="dingtalk",
            msg_id="p0-1-unlinked",
            sender_platform_id="staff_new",
            sender_user_id=None,
        )
        session.add(
            PlatformAccount(
                user_id=target.id,
                platform="dingtalk",
                platform_user_id="staff_new",
                display_name="已有归属",
                status="connected",
            )
        )
        await session.commit()
        ids = {
            "outbound": outbound.id,
            "already": already.id,
            "pointed": pointed.id,
            "unlinked": unlinked.id,
            "target": target.id,
            "other": other_person.id,
        }

    async with app.state.db.session() as session:
        first = await backfill_sender_attribution(session, owner.id, "dingtalk")
        await session.commit()
        second = await backfill_sender_attribution(session, owner.id, "dingtalk")
        await session.commit()
        assert first == 1, "only the genuinely unlinked inbound row may change"
        assert second == 0, "a second run must be a no-op (idempotent)"
        assert (await session.get(Message, ids["outbound"])).sender_user_id is None
        assert (await session.get(Message, ids["already"])).sender_user_id == ids["target"]
        assert (await session.get(Message, ids["pointed"])).sender_user_id == ids["other"]
        assert (await session.get(Message, ids["unlinked"])).sender_user_id == ids["target"]


async def test_backfill_all_repairs_every_owner(auth_client, app):
    """Startup self-heal runs without an owner filter."""
    async with app.state.db.session() as session:
        owner = await _owner(session)
        target = User(email="all.owner@relay.local", display_name="全量回填")
        session.add(target)
        await session.flush()
        message = await _add_inbound(
            session,
            owner.id,
            platform="wecom",
            msg_id="p0-1-all",
            sender_platform_id="userid_all",
            sender_user_id=None,
        )
        session.add(
            PlatformAccount(
                user_id=target.id,
                platform="wecom",
                platform_user_id="userid_all",
                display_name="全量回填",
                status="connected",
            )
        )
        await session.commit()
        message_id, target_id = message.id, target.id

    async with app.state.db.session() as session:
        updated = await backfill_all_sender_attribution(session)
        await session.commit()
        assert updated >= 1
        assert (await session.get(Message, message_id)).sender_user_id == target_id
        # Idempotent on a second boot too.
        assert await backfill_all_sender_attribution(session) == 0


async def test_coverage_counts_matching_account_as_linked_and_splits_bots(auth_client, app):
    """Coverage: NULL sender_user_id with a matching account counts as linked.

    Also verifies the new bot_total / human_total / human_linked / human_ratio
    keys: cli_/empty app senders are bots, everything else is human, and the
    original four keys keep their meaning (unlinked = total - linked).
    """
    async with app.state.db.session() as session:
        owner = await _owner(session)
        human = User(email="coverage.human@relay.local", display_name="人类发送方")
        session.add(human)
        await session.flush()
        # 1) human, sender_user_id NULL but handle matches a bound account
        #    -> counted as linked *at query time* even before any backfill.
        await _add_inbound(
            session, owner.id, platform="feishu", msg_id="cov-human-match",
            sender_platform_id="ou_coverage_human", sender_user_id=None,
        )
        session.add(
            PlatformAccount(
                user_id=human.id, platform="feishu",
                platform_user_id="ou_coverage_human",
                display_name="人类发送方", status="connected",
            )
        )
        # 2) human, truly unlinked (handle matches no account).
        await _add_inbound(
            session, owner.id, platform="feishu", msg_id="cov-human-unlinked",
            sender_platform_id="ou_never_bound", sender_user_id=None,
        )
        # 3) bot: cli_ app sender; 4) bot: empty sender handle.
        await _add_inbound(
            session, owner.id, platform="feishu", msg_id="cov-bot-cli",
            sender_platform_id="cli_a1b2c3d4", sender_user_id=None,
        )
        await _add_inbound(
            session, owner.id, platform="feishu", msg_id="cov-bot-empty",
            sender_platform_id="", sender_user_id=None,
        )
        await session.commit()

    response = await auth_client.get("/api/people")
    assert response.status_code == 200
    coverage = response.json()["coverage"]
    assert coverage["inbound_total"] >= 4
    assert coverage["bot_total"] >= 2
    assert coverage["human_total"] == coverage["inbound_total"] - coverage["bot_total"]
    # The matched-but-NULL message is linked thanks to the query fallback.
    assert coverage["unlinked_count"] == coverage["inbound_total"] - coverage["inbound_linked"]
    assert coverage["human_linked"] >= 1
    assert coverage["ratio"] == (
        round(coverage["inbound_linked"] / coverage["inbound_total"], 4)
        if coverage["inbound_total"]
        else 0.0
    )
    assert coverage["human_ratio"] == (
        round(coverage["human_linked"] / coverage["human_total"], 4)
        if coverage["human_total"]
        else 0.0
    )

    # The person's stats also count the not-yet-backfilled message.
    items = response.json()["items"]
    row = next(item for item in items if item["id"] == human.id)
    assert row["stats"]["sent_inbound"] >= 1
    assert row["last_contact_at"] is not None


async def test_human_ratio_is_zero_when_only_bot_messages_exist(auth_client, app):
    """human_total == 0 must yield human_ratio 0.0, not ZeroDivisionError."""
    async with app.state.db.session() as session:
        owner = await _owner(session)
        # Move every seeded message to another owner so the operator's inbox
        # only contains the bot rows added below.
        other = User(email="bot.only.other@relay.local", display_name="别处")
        session.add(other)
        await session.flush()
        for message in (
            await session.scalars(select(Message).where(Message.owner_id == owner.id))
        ).all():
            message.owner_id = other.id
        await _add_inbound(
            session, owner.id, platform="feishu", msg_id="only-bot",
            sender_platform_id="cli_onlybot", sender_user_id=None,
        )
        await session.commit()

    response = await auth_client.get("/api/people")
    coverage = response.json()["coverage"]
    assert coverage["inbound_total"] == 1
    assert coverage["bot_total"] == 1
    assert coverage["human_total"] == 0
    assert coverage["human_linked"] == 0
    assert coverage["human_ratio"] == 0.0
    assert coverage["ratio"] == 0.0


async def test_upsert_identity_path_backfills_historical_messages(auth_client, app):
    """The OAuth identity upsert itself triggers the repair (no manual call)."""
    handle = "ou_qr_new_bind"
    async with app.state.db.session() as session:
        owner = await _owner(session)
        old = await _add_inbound(
            session,
            owner.id,
            platform="feishu",
            msg_id="p0-1-upsert",
            sender_platform_id=handle,
            sender_user_id=None,
        )
        await session.commit()
        message_id = old.id
        settings = app.state.settings
        user = await _upsert_identity(
            session,
            settings=settings,
            platform="feishu",
            handle=handle,
            union_id=None,
            display_name="新绑定用户",
            email="new.bind@relay.local",
            access_token="user-token",
            refresh_token="refresh-token",
            expires_in=3600,
        )
        user_id = user.id
        # populate_existing: the bulk UPDATE bypasses the identity map, so the
        # previously loaded Message instance would otherwise show stale NULL.
        refreshed = await session.get(Message, message_id, populate_existing=True)
        assert refreshed.sender_user_id == user_id


async def test_last_contact_per_person_with_unbackfilled_messages(auth_client, app):
    """Reviewer R1: the grouped last-contact subquery must correlate ``users``.

    Both Alice and Bob have an inbound message whose ``sender_user_id`` is
    NULL but whose handle matches a bound account (query fallback). Before the
    fix the EXISTS inside ``_last_contact_subquery`` kept ``users`` in its FROM
    list, so every person got the same global maximum. Each person's
    ``last_contact_at`` must now be their own latest message and equal what the
    drawer's ``_last_contact_for`` returns.
    """
    from datetime import UTC, datetime, timedelta

    from backend.app.services.people import _last_contact_for

    async with app.state.db.session() as session:
        owner = await _owner(session)
        base = datetime(2027, 1, 1, tzinfo=UTC)
        alice = User(email="r1.alice@relay.local", display_name="R1 Alice")
        bob = User(email="r1.bob@relay.local", display_name="R1 Bob")
        session.add_all([alice, bob])
        await session.flush()
        session.add_all(
            [
                PlatformAccount(
                    user_id=alice.id,
                    platform="feishu",
                    platform_user_id="ou_r1_alice",
                    display_name="R1 Alice",
                    status="connected",
                ),
                PlatformAccount(
                    user_id=bob.id,
                    platform="feishu",
                    platform_user_id="ou_r1_bob",
                    display_name="R1 Bob",
                    status="connected",
                ),
            ]
        )
        await _add_inbound(
            session, owner.id, platform="feishu", msg_id="r1-alice-msg",
            sender_platform_id="ou_r1_alice", sender_user_id=None,
        )
        await _add_inbound(
            session, owner.id, platform="feishu", msg_id="r1-bob-msg",
            sender_platform_id="ou_r1_bob", sender_user_id=None,
        )
        # Timestamps set explicitly so the ordering is unambiguous.
        for message in (
            await session.scalars(
                select(Message).where(Message.owner_id == owner.id)
            )
        ).all():
            if message.platform_msg_id == "r1-alice-msg":
                message.created_at = base
            elif message.platform_msg_id == "r1-bob-msg":
                message.created_at = base + timedelta(hours=5)
        await session.commit()
        alice_id, bob_id, owner_id = alice.id, bob.id, owner.id

    response = await auth_client.get("/api/people", params={"q": "R1 "})
    assert response.status_code == 200
    rows = {item["id"]: item for item in response.json()["items"]}
    assert alice_id in rows and bob_id in rows, "the two test people must be listed"
    assert rows[alice_id]["last_contact_at"] != rows[bob_id]["last_contact_at"], (
        "R1 regression: every person's last_contact_at collapsed to the global max"
    )
    assert rows[alice_id]["last_contact_at"] == "2027-01-01T00:00:00Z"
    assert rows[bob_id]["last_contact_at"] == "2027-01-01T05:00:00Z"
    # And the drawer's per-person query agrees with the list value.
    async with app.state.db.session() as session:
        assert (
            await _last_contact_for(session, owner_id, alice_id)
        ).isoformat().replace("+00:00", "Z") == "2027-01-01T00:00:00Z"
        assert (
            await _last_contact_for(session, owner_id, bob_id)
        ).isoformat().replace("+00:00", "Z") == "2027-01-01T05:00:00Z"


async def test_upsert_identity_backfill_failure_does_not_fail_the_binding(
    monkeypatch, auth_client, app
):
    """Reviewer R2/T2: a repair that fails *after a SELECT* must not fail the
    committed binding, nor expire the returned ``user`` (reviewer T1: a plain
    rollback in the failure branch would make ``user.id`` raise MissingGreenlet
    in the route after ``_upsert_identity`` returns).
    """
    from backend.app.services import auth as auth_service

    async def boom_after_select(session):  # noqa: ANN001
        # A SELECT starts the transaction (autobegin); the old helper then
        # called session.rollback(), which expired every ORM object. With the
        # savepoint-based helper the rollback only covers the savepoint.
        await session.execute(select(Message.id).limit(1))
        raise RuntimeError("backfill exploded after a read")

    monkeypatch.setattr(
        "backend.app.services.people.backfill_all_sender_attribution",
        boom_after_select,
    )
    settings = app.state.settings
    handle = "ou_r2_failure"
    async with app.state.db.session() as session:
        owner = User(email=None, display_name="R2 独立用户")
        session.add(owner)
        await session.flush()
        message = Message(
            owner_id=owner.id,
            platform="feishu",
            direction=Direction.INBOUND,
            platform_msg_id="r2-fail-msg",
            platform_chat_id="oc_r2",
            sender_platform_id=handle,
            sender_name="R2",
            sender_user_id=None,
            content_type="text",
            text="x",
        )
        session.add(message)
        await session.commit()
        owner_id = owner.id

        # _upsert_identity must still return the bound user despite the repair
        # blowing up, and the account row must remain committed.
        user = await auth_service._upsert_identity(
            session,
            settings=settings,
            platform="feishu",
            handle=handle,
            union_id=None,
            display_name="R2 独立用户",
            email=None,
            access_token="token",
            refresh_token="refresh",
            expires_in=3600,
            link_user_id=owner_id,
        )
        # T1: the returned ORM instance must still be readable synchronously
        # (no MissingGreenlet) after the failed repair.
        assert user.id == owner_id
        assert user.display_name == "R2 独立用户"
        # And the session is left usable for further queries.
        assert await session.scalar(
            select(PlatformAccount.id).where(
                PlatformAccount.platform == "feishu",
                PlatformAccount.platform_user_id == handle,
            )
        )
    async with app.state.db.session() as session:
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "feishu",
                PlatformAccount.platform_user_id == handle,
            )
        )
        assert account is not None, "the binding itself must stay committed"
        assert account.user_id == owner_id


async def test_best_effort_helper_uses_savepoint_and_keeps_outer_objects(monkeypatch, app):
    """T1: the shared helper must not expire ORM objects on a repair failure."""
    from backend.app.services.people import (
        backfill_all_sender_attribution_best_effort,
    )

    async def boom_after_select(session):  # noqa: ANN001
        await session.execute(select(User.id).limit(1))
        raise RuntimeError("repair failed after autobegin")

    monkeypatch.setattr(
        "backend.app.services.people.backfill_all_sender_attribution",
        boom_after_select,
    )
    async with app.state.db.session() as session:
        user = User(email="t1.helper@relay.local", display_name="T1 Helper")
        session.add(user)
        await session.commit()
        updated = await backfill_all_sender_attribution_best_effort(
            session, context="test"
        )
        assert updated == 0, "a failed repair reports 0 updated rows"
        # No MissingGreenlet: the outer committed instance is still readable.
        assert user.id
        assert user.email == "t1.helper@relay.local"
        assert user.display_name == "T1 Helper"
        # Session remains usable afterwards.
        assert await session.scalar(select(User.id).where(User.id == user.id)) == user.id


async def test_start_conversation_backfill_failure_does_not_500(monkeypatch, auth_client, app):
    """T1 at the route level: start_conversation must still return 200 when the
    repair fails after a SELECT; the new contact's display_name must be readable
    (old code did session.rollback() then `contact.display_name` -> 500)."""
    async def boom_after_select(session):  # noqa: ANN001
        await session.execute(select(User.id).limit(1))
        raise RuntimeError("repair failed after select")

    monkeypatch.setattr(
        "backend.app.services.people.backfill_all_sender_attribution",
        boom_after_select,
    )
    handle = "ou_t1_external_handle"
    response = await auth_client.post(
        "/api/conversations/start",
        json={
            "platform": "feishu",
            "handle": handle,
            "display_name": "T1 外部联系人",
            "text": "你好",
            "client_msg_id": "t1-start-1",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == "T1 外部联系人", "contact.display_name must be readable"
    async with app.state.db.session() as session:
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "feishu",
                PlatformAccount.platform_user_id == handle,
            )
        )
        assert account is not None, "the new identity must stay committed"


async def test_oauth_callback_backfill_failure_does_not_500(monkeypatch, auth_client, app):
    """T1 at the OAuth route: a repair failure after the binding must not turn
    the login into a 500 (old helper rollback expired `user` / `linked`).

    The callback's OAuth exchange is stubbed to return a real ``User`` loaded on
    the request's session, so the expired-object path is exercised exactly as
    in production (``user_auth_payload`` + ``set_session_cookie`` read it after
    the best-effort repair).
    """
    from backend.app.models import User as UserModel
    from backend.app.services import auth as auth_service

    async def boom_after_select(session):  # noqa: ANN001
        await session.execute(select(Message.id).limit(1))
        raise RuntimeError("repair failed after select")

    monkeypatch.setattr(
        "backend.app.services.people.backfill_all_sender_attribution",
        boom_after_select,
    )
    async with app.state.db.session() as session:
        user = UserModel(email="t1.oauth@relay.local", display_name="T1 OAuth")
        session.add(user)
        await session.commit()
        user_id = user.id

    async def fake_exchange(session, settings, platform, code, link_user_id=None):  # noqa: ANN001
        # Loaded on the request's session: rollback in the old helper would
        # expire this instance, and the route's later reads would 500.
        return await session.get(UserModel, user_id)

    monkeypatch.setattr("backend.app.api.auth.exchange_oauth_code", fake_exchange)
    app.state.settings.dingtalk_client_id = "ding_app"
    app.state.settings.dingtalk_client_secret = "secret"
    started = await auth_client.get("/api/auth/dingtalk/qr-start")
    assert started.status_code == 200, started.text
    state = started.json()["state"]
    response = await auth_client.post(
        "/api/auth/dingtalk/qr-callback",
        json={"auth_code": "c", "state": state},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["id"] == user_id
    assert body["user"]["display_name"] == "T1 OAuth"


async def test_aibot_bind_backfill_failure_keeps_binding(monkeypatch, auth_client, app):
    """T1 via accounts.bind_wecom_aibot_operator: failure after SELECT still
    returns True and commits the account."""
    from backend.app.services.accounts import bind_wecom_aibot_operator

    async def boom_after_select(session):  # noqa: ANN001
        await session.execute(select(User.id).limit(1))
        raise RuntimeError("repair failed after select")

    monkeypatch.setattr(
        "backend.app.services.people.backfill_all_sender_attribution",
        boom_after_select,
    )
    async with app.state.db.session() as session:
        owner = User(email="t1.aibot@relay.local", display_name="T1 Aibot")
        session.add(owner)
        await session.commit()
        owner_id = owner.id
        bound = await bind_wecom_aibot_operator(
            session,
            owner_id=owner_id,
            sender_id="t1_aibot_user",
            sender_name="T1 Aibot",
            settings=app.state.settings,
        )
        assert bound is True
        # Owner object still readable; account committed.
        assert owner.id == owner_id
        assert owner.display_name == "T1 Aibot"
    async with app.state.db.session() as session:
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "wecom",
                PlatformAccount.platform_user_id == "t1_aibot_user",
            )
        )
        assert account is not None and account.user_id == owner_id


async def test_contacts_and_mirror_backfill_helpers_fail_best_effort(monkeypatch, app):
    """T1 for contacts.py / wecom_mirror.py helpers: failure is swallowed and
    outer ORM objects stay readable."""
    from backend.app.services import contacts as contacts_service
    from backend.app.services import wecom_mirror as wecom_mirror_service

    async def boom_after_select(session):  # noqa: ANN001
        await session.execute(select(User.id).limit(1))
        raise RuntimeError("repair failed after select")

    monkeypatch.setattr(
        "backend.app.services.people.backfill_all_sender_attribution",
        boom_after_select,
    )
    async with app.state.db.session() as session:
        user = User(email="t1.sync@relay.local", display_name="T1 Sync")
        session.add(user)
        await session.commit()
        await contacts_service._backfill_attribution(session, user.id, "feishu")
        assert user.id and user.display_name == "T1 Sync"

    mirror = wecom_mirror_service.WeComPersonalMirror(
        app.state.settings, app.state.db, app.state.adapters, app.state.bus
    )
    async with app.state.db.session() as session:
        owner = await _owner(session)
        mirror._owner_id = owner.id
        await mirror._backfill_attribution(session)
        # Session still usable and outer instance readable.
        assert owner.id and owner.display_name is not None
        assert await session.scalar(select(User.id).where(User.id == owner.id)) == owner.id


async def test_wecom_aibot_bind_backfills_historical_messages(auth_client, app):
    """Reviewer R3: the aibot first-message binding path triggers the repair."""
    from backend.app.services.accounts import bind_wecom_aibot_operator

    owner_id = None
    async with app.state.db.session() as session:
        owner = User(email="r3.aibot@relay.local", display_name="R3 机器人绑定")
        session.add(owner)
        await session.flush()
        owner_id = owner.id
        # Historical inbound from the operator's WeCom userid before binding.
        session.add(
            Message(
                owner_id=owner_id,
                platform="wecom",
                direction=Direction.INBOUND,
                platform_msg_id="r3-aibot-msg",
                platform_chat_id="r3chat",
                sender_platform_id="r3_aibot_userid",
                sender_name="R3",
                sender_user_id=None,
                content_type="text",
                text="x",
            )
        )
        await session.commit()

    async with app.state.db.session() as session:
        bound = await bind_wecom_aibot_operator(
            session,
            owner_id=owner_id,
            sender_id="r3_aibot_userid",
            sender_name="R3",
            settings=app.state.settings,
        )
        assert bound is True, "the operator identity must be bound"
    async with app.state.db.session() as session:
        message = await session.scalar(
            select(Message).where(Message.platform_msg_id == "r3-aibot-msg")
        )
        assert message is not None
        assert message.sender_user_id == owner_id


async def test_start_conversation_new_contact_backfills_historical_messages(
    auth_client, app
):
    """Reviewer R3: start_conversation creating an external contact triggers repair."""
    handle = "ou_r3_external_handle"
    async with app.state.db.session() as session:
        owner = await _owner(session)
        old = await _add_inbound(
            session,
            owner.id,
            platform="feishu",
            msg_id="r3-start-msg",
            sender_platform_id=handle,
            sender_user_id=None,
        )
        await session.commit()
        message_id = old.id

    response = await auth_client.post(
        "/api/conversations/start",
        json={
            "platform": "feishu",
            "handle": handle,
            "display_name": "R3 外部联系人",
            "text": "你好",
            "client_msg_id": "r3-start-1",
        },
    )
    assert response.status_code == 200, response.text

    async with app.state.db.session() as session:
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "feishu",
                PlatformAccount.platform_user_id == handle,
            )
        )
        assert account is not None, "the new external-contact identity must exist"
        message = await session.get(Message, message_id)
        assert message.sender_user_id == account.user_id


async def test_wecom_mcp_mirror_binding_empty_handle_backfills(auth_client, app):
    """Reviewer R3: the MCP mirror filling an empty owner handle triggers repair."""
    import uuid

    from backend.app.services.wecom_mcp_mirror import WeComMcpMirror

    userid = "r3_mcp_owner_userid"
    async with app.state.db.session() as session:
        owner = User(email=f"r3.mcp.{uuid.uuid4().hex[:6]}@relay.local", display_name="R3 MCP")
        session.add(owner)
        await session.flush()
        owner_id = owner.id
        # Existing wecom account with an EMPTY handle (the pre-bind state).
        session.add(
            PlatformAccount(
                user_id=owner_id,
                platform="wecom",
                platform_user_id="",
                display_name="R3 MCP",
                status="connected",
            )
        )
        session.add(
            Message(
                owner_id=owner_id,
                platform="wecom",
                direction=Direction.INBOUND,
                platform_msg_id="r3-mcp-msg",
                platform_chat_id="r3chat",
                sender_platform_id=userid,
                sender_name="R3",
                sender_user_id=None,
                content_type="text",
                text="x",
            )
        )
        await session.commit()

    mirror = WeComMcpMirror(
        app.state.settings, app.state.db, app.state.adapters, app.state.bus
    )
    mirror._owner_id = owner_id
    await mirror._ensure_owner_account(userid, "R3 MCP")

    async with app.state.db.session() as session:
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == owner_id,
                PlatformAccount.platform == "wecom",
            )
        )
        assert account is not None and account.platform_user_id == userid
        message = await session.scalar(
            select(Message).where(Message.platform_msg_id == "r3-mcp-msg")
        )
        assert message is not None
        assert message.sender_user_id == owner_id

