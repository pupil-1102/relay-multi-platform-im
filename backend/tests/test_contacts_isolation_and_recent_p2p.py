"""Account isolation for contacts + near-real-time discovery of new p2p chats.

Two user-visible issues (2026-12-18):
  1. After switching Feishu apps, the synced contacts still showed leftovers
     from the old app: an expired account (测试旧应用, old open_id) and a duplicate
     person (测试乙 old open_id + 测试乙 new open_id). Directory sync now
     reconciles against the current app's directory: identities not returned by
     the current app are marked ``archived`` and hidden from contacts, the
     start-conversation picker and the people list (their historical messages
     stay in the DB). Re-appearing open_ids are revived as ``connected``.
  2. A new reviewer added as a Feishu contact must show up quickly. The
     5-minute p2p-search cache was too slow, so the mirror now also runs a
     cheap single-page "recent p2p" search on the base poll cadence and syncs
     newly discovered chats in the same round.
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
from backend.app.db import Database
from backend.app.models import Message, PlatformAccount, User
from backend.app.platform.base import AccountContext
from backend.app.platform.registry import AdapterRegistry
from backend.app.security import encrypt_secret
from backend.app.services import contacts as contacts_service
from backend.app.services.contacts import ARCHIVED_STATUS, list_contacts, sync_feishu_contacts
from backend.app.services.events import EventBus
from backend.app.services.feishu_mirror import FeishuUserMirror
from backend.app.services.people import list_people

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        **overrides,
    )


@asynccontextmanager
async def scratch_db(**overrides):
    root = SCRATCH / f"feishu-iso-{uuid.uuid4().hex[:8]}"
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


class _FakeDirectoryAdapter:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def list_directory_users(self, _context):  # noqa: ANN001
        return list(self.rows)


class _FakeRegistry:
    def __init__(self, adapter) -> None:
        self._adapter = adapter

    def get(self, platform: str):  # noqa: ANN001
        assert platform == "feishu"
        return self._adapter


async def _owner(db: Database, *, with_token: bool = True) -> str:
    async with db.session() as session:
        owner = User(display_name="管理员", email="owner@example.com")
        session.add(owner)
        await session.flush()
        session.add(
            PlatformAccount(
                user_id=owner.id,
                platform="feishu",
                platform_user_id="ou_owner",
                union_id="on_owner",
                display_name="管理员",
                status="connected",
                access_token_enc=(
                    encrypt_secret("user-token", _settings()) if with_token else None
                ),
            )
        )
        await session.commit()
        return owner.id


async def sync_directory(db: Database, owner_id: str, rows: list[dict], settings) -> dict:
    async with db.session() as session:
        return await sync_feishu_contacts(
            session,
            settings=settings,
            adapters=_FakeRegistry(_FakeDirectoryAdapter(rows)),
            owner_id=owner_id,
        )


@pytest.mark.asyncio
async def test_sync_reconciles_old_app_leftovers_out_of_pickers():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        # Simulate the old-app leftovers present in production: a duplicate
        # 测试乙 under the old app's open_id, and the expired 测试旧应用 account.
        async with db.session() as session:
            old_user = User(display_name="测试乙")
            session.add(old_user)
            await session.flush()
            session.add(
                PlatformAccount(
                    user_id=old_user.id,
                    platform="feishu",
                    platform_user_id="ou_old_zheng",
                    display_name="测试乙",
                    status="connected",
                )
            )
            stale_user = User(display_name="测试旧应用")
            session.add(stale_user)
            await session.flush()
            session.add(
                PlatformAccount(
                    user_id=stale_user.id,
                    platform="feishu",
                    platform_user_id="ou_feishu_test",
                    display_name="测试旧应用",
                    status="expired",
                )
            )
            await session.commit()

        # Sync the current app's directory: 测试丙 + 测试乙 (the new open_id).
        result = await sync_directory(
            db,
            owner_id,
            [
                {"open_id": "ou_chenzong", "name": "测试丙"},
                {"open_id": "ou_new_zheng", "name": "测试乙"},
            ],
            settings,
        )
        assert result["synced"] == 2
        assert result["archived"] == 2

        async with db.session() as session:
            rows = (await session.execute(select(PlatformAccount))).scalars().all()
            by_handle = {a.platform_user_id: a for a in rows}
            assert by_handle["ou_old_zheng"].status == ARCHIVED_STATUS
            assert by_handle["ou_feishu_test"].status == ARCHIVED_STATUS
            assert by_handle["ou_new_zheng"].status == "connected"
            # The operator's own account is never archived even when not in
            # the returned directory.
            assert by_handle["ou_owner"].status == "connected"

            items = await list_contacts(session)
            names = [item["display_name"] for item in items]
            assert "测试旧应用" not in names
            zhengs = [item for item in items if item["display_name"] == "测试乙"]
            # Only the new-app 测试乙 is visible (the archived one is hidden).
            assert len(zhengs) == 1
            assert [p["handle"] for p in zhengs[0]["platforms"]] == ["ou_new_zheng"]

            people = await list_people(session, owner_id)
            people_names = [item["display_name"] for item in people["items"]]
            assert "测试旧应用" not in people_names
            assert all(
                identity["platform_user_id"] != "ou_old_zheng"
                for person in people["items"]
                for identity in person["identities"]
            )


@pytest.mark.asyncio
async def test_reappearing_open_id_is_revived_not_duplicated():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        await sync_directory(db, owner_id, [{"open_id": "ou_keep", "name": "测试丙"}], settings)
        await sync_directory(db, owner_id, [], settings)  # everything archived
        async with db.session() as session:
            acct = await session.scalar(
                select(PlatformAccount).where(PlatformAccount.platform_user_id == "ou_keep")
            )
            assert acct is not None and acct.status == ARCHIVED_STATUS
        await sync_directory(db, owner_id, [{"open_id": "ou_keep", "name": "测试丙"}], settings)
        async with db.session() as session:
            rows = (
                await session.execute(
                    select(PlatformAccount).where(PlatformAccount.platform_user_id == "ou_keep")
                )
            ).scalars().all()
            assert len(rows) == 1
            assert rows[0].status == "connected"


@pytest.mark.asyncio
async def test_people_hides_users_with_only_archived_identities():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            ghost = User(display_name="旧应用幽灵")
            session.add(ghost)
            await session.flush()
            session.add(
                PlatformAccount(
                    user_id=ghost.id,
                    platform="feishu",
                    platform_user_id="ou_ghost",
                    display_name="旧应用幽灵",
                    status=ARCHIVED_STATUS,
                )
            )
            await session.commit()

        async with db.session() as session:
            names = [item["display_name"] for item in await list_contacts(session)]
            assert "旧应用幽灵" not in names
            people = await list_people(session, owner_id)
            assert all(item["display_name"] != "旧应用幽灵" for item in people["items"])


@pytest.mark.asyncio
async def test_archived_message_history_still_attributed():
    """Archiving hides the identity from pickers but keeps history readable."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            stale = User(display_name="测试旧应用")
            session.add(stale)
            await session.flush()
            acct = PlatformAccount(
                user_id=stale.id,
                platform="feishu",
                platform_user_id="ou_stale",
                display_name="测试旧应用",
                status="connected",
            )
            session.add(acct)
            session.add(
                Message(
                    owner_id=owner_id,
                    platform="feishu",
                    direction="inbound",
                    platform_msg_id="om_stale_1",
                    platform_chat_id="oc_stale",
                    sender_platform_id="ou_stale",
                    sender_name="测试旧应用",
                    content_type="text",
                    text="历史消息还在",
                )
            )
            await session.commit()
            stale_id = stale.id

        result = await sync_directory(db, owner_id, [{"open_id": "ou_live", "name": "测试丙"}], settings)
        assert result["archived"] == 1
        async with db.session() as session:
            from backend.app.services.people import build_person_detail, get_person

            person = await get_person(session, stale_id)
            assert person is not None
            detail = await build_person_detail(
                session,
                owner_id,
                person,
                message_limit=30,
                message_offset=0,
                task_limit=50,
                task_offset=0,
                file_limit=50,
                file_offset=0,
            )
            assert any(m["text"] == "历史消息还在" for m in detail["messages"]["items"])


class _RecentFake:
    """Adapter fake exposing the short-window discovery hook."""

    platform = "feishu"

    def __init__(self) -> None:
        self.chats: list[dict] = []
        self.messages: dict[str, list[dict]] = {}
        self.recent: list[dict] = []
        self.recent_calls = 0
        self.chat_calls: list[dict] = []

    async def list_user_chats(self, account) -> list[dict]:
        return list(self.chats)

    async def search_user_p2p_chats(self, account, days: int = 7) -> list[dict]:
        return []

    async def search_recent_p2p_chats(self, account, seconds: int = 180, page_size: int = 50) -> list[dict]:
        self.recent_calls += 1
        return list(self.recent)

    async def list_user_chat_messages(self, account, chat_id: str, **kwargs) -> list[dict]:
        self.chat_calls.append({"chat_id": chat_id, **kwargs})
        return list(self.messages.get(chat_id, []))


def _mirror(settings, db, fake, owner_id: str) -> FeishuUserMirror:
    mirror = FeishuUserMirror(
        settings, db, AdapterRegistry({"feishu": fake}, demo_mode=False), EventBus()
    )
    mirror._owner_id = owner_id
    mirror._running = True
    return mirror


def _msg(mid: str, *, text: str = "hello", created: str = "1795171910044") -> dict:
    return {
        "message_id": mid,
        "msg_type": "text",
        "body": {"content": json.dumps({"text": text})},
        "chat_id": "oc_new",
        "sender": {"id": "ou_peer"},
        "create_time": created,
    }


@pytest.mark.asyncio
async def test_recent_p2p_search_discovers_and_ingests_new_chat_same_round():
    """A brand-new reviewer chat is discovered and synced on the first poll."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = _RecentFake()
        fake.chats = [{"chat_id": "oc_existing", "chat_mode": "p2p"}]
        fake.recent = [{"chat_id": "oc_new", "chat_mode": "p2p", "name": "新评委"}]
        fake.messages["oc_new"] = [_msg("om_new_1", text="评委来了")]
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        assert fake.recent_calls == 1
        assert any(c["chat_id"] == "oc_new" for c in fake.chat_calls)
        async with db.session() as session:
            rows = (await session.execute(select(Message))).scalars().all()
        assert [r.text for r in rows] == ["评委来了"]
        # Next poll inside the base interval does not repeat the search.
        mirror._chat_state["oc_new"]["next_at"] = 0.0
        await mirror._poll_once()
        assert fake.recent_calls == 1
        # After the base interval the cheap search runs again.
        mirror._recent_p2p_at = 0.0
        mirror._chat_state["oc_new"]["next_at"] = 0.0
        await mirror._poll_once()
        assert fake.recent_calls == 2


@pytest.mark.asyncio
async def test_recent_p2p_search_failure_does_not_break_the_round():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)

        class _Boom(_RecentFake):
            async def search_recent_p2p_chats(self, account, seconds: int = 180, page_size: int = 50):
                raise RuntimeError("search 500")

        fake = _Boom()
        fake.chats = [{"chat_id": "oc_existing", "chat_mode": "p2p"}]
        fake.messages["oc_existing"] = [_msg("om_existing_1", text="hi")]
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        async with db.session() as session:
            rows = (await session.execute(select(Message))).scalars().all()
        assert [r.text for r in rows] == ["hi"]


@pytest.mark.asyncio
async def test_adapter_search_recent_p2p_parses_results(monkeypatch):
    from backend.app.platform.feishu import FeishuAdapter

    adapter = FeishuAdapter(_settings())
    captured: dict = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "code": 0,
                "data": {
                    "items": [
                        {
                            "id": "om_1",
                            "display_info": "新评委\n测试甲: 你好",
                            "meta_data": {"chat_id": "oc_reviewer", "is_p2p_chat": True},
                        }
                    ],
                    "has_more": False,
                },
            }

    class _Client:
        async def post(self, url, **kwargs):
            captured["url"] = url
            captured["params"] = kwargs.get("params")
            captured["json"] = kwargs.get("json")
            return _Resp()

    class _Ctx:
        async def __aenter__(self):
            return _Client()

        async def __aexit__(self, *args):
            return False

    import backend.app.platform.feishu as feishu_mod

    monkeypatch.setattr(feishu_mod.httpx, "AsyncClient", lambda *a, **k: _Ctx())

    async def _headers(account, prefer_user=False):
        return {"Authorization": "Bearer tok"}

    monkeypatch.setattr(adapter, "_headers", _headers)
    account = AccountContext(
        platform="feishu", user_id="u1", platform_user_id="ou_1",
        display_name="管理员", access_token="tok",
    )
    chats = await adapter.search_recent_p2p_chats(account, seconds=120)
    assert chats == [{"chat_id": "oc_reviewer", "chat_mode": "p2p", "name": "新评委"}]
    # One page only, filtered to p2p and a short window.
    assert captured["url"].endswith("/im/v1/messages/search")
    assert captured["params"]["page_size"] == 50
    assert captured["json"]["filter"] == {"chat_type": "p2p"}
    tr = captured["json"]["time_range"]
    assert 100 <= int(tr["end_time"]) - int(tr["start_time"]) <= 140
