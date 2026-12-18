"""Feature A: cross-platform unified person view.

The assertions here are written against facts that hold in *both* the demo
fixture and the real trial database, and the coverage block is tested by
inserting the exact situation the real data has: inbound messages whose
``sender_platform_id`` matches no ``platform_accounts`` row.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.app.models import (
    Direction,
    FileRecord,
    Message,
    PlatformAccount,
    Task,
    TaskOrigin,
    User,
)

pytestmark = pytest.mark.asyncio


async def _owner(session) -> User:
    return await session.scalar(select(User).where(User.email == "demo@relay.local"))


async def _person_with_three_platforms(session) -> User:
    """The demo seed's 周予安 already carries feishu + dingtalk; add wecom."""
    user = await session.scalar(select(User).where(User.email == "zhou.yuan@relay.local"))
    assert user is not None
    existing = await session.scalar(
        select(PlatformAccount).where(
            PlatformAccount.user_id == user.id, PlatformAccount.platform == "wecom"
        )
    )
    if existing is None:
        session.add(
            PlatformAccount(
                user_id=user.id,
                platform="wecom",
                platform_user_id="zhou.yuan",
                display_name="周予安",
                status="connected",
            )
        )
        await session.commit()
    return user


async def test_people_requires_login(client):
    response = await client.get("/api/people")
    assert response.status_code == 401
    assert response.json()["detail"] == "请先登录"


async def test_people_lists_identities_without_token_columns(auth_client, app):
    response = await auth_client.get("/api/people")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items", "total", "limit", "offset", "coverage"}
    assert body["items"], "the demo seed must expose at least one person"

    allowed = {"platform", "platform_user_id", "display_name", "status"}
    for person in body["items"]:
        for identity in person["identities"]:
            assert set(identity) == allowed, f"unexpected identity keys: {set(identity)}"
        assert person["platform_count"] == len(person["identities"])
        # Identities are ordered by platform so the UI can rely on it.
        platforms = [identity["platform"] for identity in person["identities"]]
        assert platforms == sorted(platforms)
    serialized = response.text
    assert "access_token" not in serialized
    assert "refresh_token" not in serialized


async def test_people_aggregates_identities_across_platforms(auth_client, app):
    async with app.state.db.session() as session:
        person = await _person_with_three_platforms(session)

    response = await auth_client.get("/api/people")
    assert response.status_code == 200
    row = next(item for item in response.json()["items"] if item["id"] == person.id)
    platforms = {identity["platform"] for identity in row["identities"]}
    assert platforms == {"feishu", "dingtalk", "wecom"}
    assert row["platform_count"] == 3


async def test_people_reports_unlinked_messages(auth_client, app):
    """The real database attributes only ~half of its inbound mail to a person.

    Reproduce that here: add inbound messages whose sender handle matches no
    account, then require the API to report them instead of hiding them.
    """
    async with app.state.db.session() as session:
        owner = await _owner(session)
        for index in range(3):
            session.add(
                Message(
                    owner_id=owner.id,
                    platform="feishu",
                    direction=Direction.INBOUND,
                    platform_msg_id=f"unlinked-{index}",
                    platform_chat_id="oc_unlinked",
                    sender_platform_id=f"ou_never_seen_{index}",
                    sender_name="外部联系人",
                    sender_user_id=None,
                    content_type="text",
                    text="这条消息的发送方没有绑定任何身份",
                )
            )
        await session.commit()

    response = await auth_client.get("/api/people")
    body = response.json()
    coverage = body["coverage"]
    assert set(coverage) == {
        "inbound_total",
        "inbound_linked",
        "unlinked_count",
        "ratio",
        "bot_total",
        "human_total",
        "human_linked",
        "human_ratio",
    }
    assert coverage["unlinked_count"] >= 3
    assert coverage["unlinked_count"] == coverage["inbound_total"] - coverage["inbound_linked"]
    assert 0.0 <= coverage["ratio"] <= 1.0
    if coverage["inbound_total"]:
        expected = round(coverage["inbound_linked"] / coverage["inbound_total"], 4)
        assert coverage["ratio"] == expected
    # Additive split: bot/app senders never count as human; human_ratio is
    # human_linked/human_total and is 0.0 when there are no human messages.
    assert coverage["human_total"] == coverage["inbound_total"] - coverage["bot_total"]
    assert 0 <= coverage["bot_total"] <= coverage["inbound_total"]
    assert 0 <= coverage["human_linked"] <= coverage["human_total"]
    if coverage["human_total"]:
        assert coverage["human_ratio"] == round(
            coverage["human_linked"] / coverage["human_total"], 4
        )
    else:
        assert coverage["human_ratio"] == 0.0


async def test_people_coverage_is_zero_on_empty_inbox(auth_client, app):
    """A brand-new account has no messages: ratio must be 0.0, not a 500."""
    async with app.state.db.session() as session:
        owner = await _owner(session)
        # Point the seeded messages at a different owner so the current user's
        # inbound total is genuinely zero.
        other = User(email="other@relay.local", display_name="另一个收件人")
        session.add(other)
        await session.flush()
        for message in (
            await session.scalars(select(Message).where(Message.owner_id == owner.id))
        ).all():
            message.owner_id = other.id
        await session.commit()

    response = await auth_client.get("/api/people")
    assert response.status_code == 200
    coverage = response.json()["coverage"]
    assert coverage["inbound_total"] == 0
    assert coverage["inbound_linked"] == 0
    assert coverage["unlinked_count"] == 0
    assert coverage["ratio"] == 0.0
    # The human split must be 0.0 too, never a ZeroDivisionError.
    assert coverage["bot_total"] == 0
    assert coverage["human_total"] == 0
    assert coverage["human_linked"] == 0
    assert coverage["human_ratio"] == 0.0


async def test_people_rejects_unknown_platform(auth_client):
    response = await auth_client.get("/api/people", params={"platform": "telegram"})
    assert response.status_code == 400
    assert response.json()["detail"] == "不支持的平台"


async def test_people_filters_by_platform(auth_client, app):
    async with app.state.db.session() as session:
        await _person_with_three_platforms(session)

    response = await auth_client.get("/api/people", params={"platform": "wecom"})
    assert response.status_code == 200
    rows = response.json()["items"]
    assert rows, "at least one person must carry a wecom identity"
    for row in rows:
        assert "wecom" in {identity["platform"] for identity in row["identities"]}


async def test_people_search_matches_display_name(auth_client, app):
    async with app.state.db.session() as session:
        person = await _person_with_three_platforms(session)

    response = await auth_client.get("/api/people", params={"q": "周予安"})
    assert response.status_code == 200
    ids = [row["id"] for row in response.json()["items"]]
    assert person.id in ids


async def test_people_pagination_shape(auth_client):
    response = await auth_client.get("/api/people", params={"limit": 1, "offset": 0})
    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert len(body["items"]) <= 1
    assert body["total"] >= len(body["items"])


async def test_person_detail_not_found(auth_client):
    response = await auth_client.get("/api/people/deadbeefdeadbeefdeadbeefdeadbeef")
    assert response.status_code == 404
    assert response.json()["detail"] == "人物不存在"


async def test_person_detail_aggregates_messages_tasks_files(auth_client, app):
    async with app.state.db.session() as session:
        person = await _person_with_three_platforms(session)
        owner = await _owner(session)
        # One task assigned to the person. ``unified_tasks`` has a unique
        # (owner_id, source_message_id), so pick a message from that person that
        # has no task yet instead of reusing whatever the seed already linked.
        taken = set(
            (
                await session.scalars(
                    select(Task.source_message_id).where(Task.source_message_id.is_not(None))
                )
            ).all()
        )
        candidates = (
            await session.scalars(
                select(Message).where(
                    Message.owner_id == owner.id, Message.sender_user_id == person.id
                )
            )
        ).all()
        assert candidates, "the demo seed must contain a message from 周予安"
        source = next(
            (message for message in candidates if message.id not in taken), None
        )
        if source is None:
            session.add(
                Task(
                    owner_id=owner.id,
                    title="人物视图聚合校验任务",
                    status="open",
                    origin=TaskOrigin.MANUAL,
                    assignee_id=person.id,
                    source_message_id=None,
                    source_platform="feishu",
                )
            )
        else:
            session.add(
                Task(
                    owner_id=owner.id,
                    title="人物视图聚合校验任务",
                    status="open",
                    origin=TaskOrigin.MESSAGE,
                    assignee_id=person.id,
                    source_message_id=source.id,
                    source_platform=source.platform,
                )
            )
        await session.commit()
        person_id = person.id

    response = await auth_client.get(f"/api/people/{person_id}")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"person", "messages", "tasks", "files", "coverage"}
    assert body["person"]["id"] == person_id
    assert body["messages"]["total"] >= 1
    # Tasks assigned to this person are picked up even when they carry no
    # source message, which is what the MANUAL branch above proves.
    rows = body["tasks"]["items"]
    assert any(row["title"] == "人物视图聚合校验任务" for row in rows)
    assert all(task["id"] for task in rows)
    # Files block shape must hold even when the person has no attachments.
    assert isinstance(body["files"]["items"], list)
    assert set(body["messages"]) == {"items", "limit", "offset", "total"}
    assert set(body["tasks"]) == {"items", "total"}
    assert set(body["files"]) == {"items", "total"}


async def test_person_detail_empty_shapes_for_person_without_data(auth_client, app):
    """A person with an identity but no messages/tasks/files must not 404."""
    async with app.state.db.session() as session:
        loner = User(email="loner@relay.local", display_name="无消息的人")
        session.add(loner)
        await session.flush()
        session.add(
            PlatformAccount(
                user_id=loner.id,
                platform="feishu",
                platform_user_id="ou_loner",
                display_name="无消息的人",
                status="connected",
            )
        )
        await session.commit()
        loner_id = loner.id

    response = await auth_client.get(f"/api/people/{loner_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["messages"]["items"] == []
    assert body["messages"]["total"] == 0
    assert body["tasks"]["items"] == []
    assert body["tasks"]["total"] == 0
    assert body["files"]["items"] == []
    assert body["files"]["total"] == 0
    assert body["person"]["platform_count"] == 1


async def test_person_detail_does_not_read_another_owners_inbox(auth_client, app):
    """Messages belonging to a different owner must never appear."""
    async with app.state.db.session() as session:
        owner = await _owner(session)
        stranger = User(email="stranger@relay.local", display_name="别人的收件人")
        session.add(stranger)
        await session.flush()
        session.add(
            Message(
                owner_id=stranger.id,
                platform="feishu",
                direction=Direction.INBOUND,
                platform_msg_id="stranger-msg",
                platform_chat_id="oc_stranger",
                sender_platform_id="ou_stranger",
                sender_name="别人的消息",
                content_type="text",
                text="这条属于另一个收件箱",
            )
        )
        await session.commit()
        owner_id = owner.id

    response = await auth_client.get(f"/api/people/{owner_id}")
    assert response.status_code == 200
    body = response.json()
    for item in body["messages"]["items"]:
        assert "这条属于另一个收件箱" != item["text"]
    # Coverage is scoped to the caller's inbox only.
    async with app.state.db.session() as session:
        owner_inbound = len(
            (
                await session.scalars(
                    select(Message).where(
                        Message.owner_id == owner_id,
                        Message.direction == Direction.INBOUND,
                    )
                )
            ).all()
        )
    assert body["coverage"]["inbound_total"] == owner_inbound


async def test_people_returns_empty_list_shape_with_no_users(auth_client, app):
    """Deleting every person must still yield a valid, empty payload."""
    async with app.state.db.session() as session:
        for account in (await session.scalars(select(PlatformAccount))).all():
            await session.delete(account)
        for message in (await session.scalars(select(Message))).all():
            await session.delete(message)
        for task in (await session.scalars(select(Task))).all():
            await session.delete(task)
        for record in (await session.scalars(select(FileRecord))).all():
            await session.delete(record)
        for user in (await session.scalars(select(User))).all():
            await session.delete(user)
        await session.commit()

    response = await auth_client.get("/api/people")
    # The session cookie now points at a user that no longer exists -> 401.
    # Either answer is acceptable; what must NOT happen is a 500 or a null list.
    assert response.status_code in (200, 401)
    if response.status_code == 200:
        body = response.json()
        assert body["items"] == []
        assert body["total"] == 0
        assert body["coverage"]["ratio"] == 0.0
