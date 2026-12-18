"""The DingTalk contact sync must report what actually changed.

Regression this pins: ``synced`` used to count every directory row processed,
including rows that were only UPDATEd in place. The UI printed that number as
"已同步 N 位联系人", so clicking sync twice on unchanged data kept promising new
contacts that never appeared. ``created`` / ``updated`` now say which happened.
"""
from __future__ import annotations

from sqlalchemy import select

from backend.app.models import PlatformAccount, User
from backend.app.services.contacts import sync_dingtalk_contacts


class _FakeAdapter:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.calls = 0

    async def list_directory_users(self, _context):  # noqa: ANN001
        self.calls += 1
        return list(self._rows)


class _FakeRegistry:
    def __init__(self, adapter: _FakeAdapter) -> None:
        self._adapter = adapter

    def get(self, platform: str):  # noqa: ANN001
        assert platform == "dingtalk"
        return self._adapter


async def _owner(session) -> User:  # noqa: ANN001
    return await session.scalar(select(User).where(User.email == "demo@relay.local"))


async def test_first_sync_reports_contacts_as_created(app):
    """A genuinely new directory row counts as created, not updated."""
    adapter = _FakeAdapter(
        [{"open_id": "dt-new-001", "name": "新人甲", "email": None, "union_id": None}]
    )
    async with app.state.db.session() as session:
        owner = await _owner(session)
        result = await sync_dingtalk_contacts(
            session, settings=app.state.settings, owner_id=owner.id,
            adapters=_FakeRegistry(adapter),
        )
        assert result["created"] == 1
        assert result["updated"] == 0
        assert result["synced"] == 1  # kept for API compatibility

        # the row really exists
        acct = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "dingtalk",
                PlatformAccount.platform_user_id == "dt-new-001",
            )
        )
        assert acct is not None


async def test_second_sync_reports_zero_created(app):
    """Re-syncing unchanged data must NOT claim new contacts.

    This is the exact user complaint: the toast said "已同步 2 位联系人" while the
    list never changed, because every row was already present.
    """
    rows = [
        {"open_id": "dt-new-002", "name": "重复甲", "email": None, "union_id": None},
        {"open_id": "dt-new-003", "name": "重复乙", "email": None, "union_id": None},
    ]
    adapter = _FakeAdapter(rows)

    async with app.state.db.session() as session:
        owner = await _owner(session)
        first = await sync_dingtalk_contacts(
            session, settings=app.state.settings, owner_id=owner.id,
            adapters=_FakeRegistry(adapter),
        )
    assert first["created"] == 2, first

    async with app.state.db.session() as session:
        owner = await _owner(session)
        second = await sync_dingtalk_contacts(
            session, settings=app.state.settings, owner_id=owner.id,
            adapters=_FakeRegistry(adapter),
        )

    assert second["created"] == 0, "second sync must not pretend to add contacts"
    assert second["updated"] == 2, "both rows already existed and were refreshed"
    assert second["synced"] == 2, "synced still counts rows processed"


async def test_sync_does_not_create_duplicate_users(app):
    """A repeated sync must not duplicate the User row either."""
    rows = [{"open_id": "dt-new-004", "name": "幂等丙", "email": None, "union_id": None}]
    adapter = _FakeAdapter(rows)

    async with app.state.db.session() as session:
        owner = await _owner(session)
        await sync_dingtalk_contacts(
            session, settings=app.state.settings, owner_id=owner.id,
            adapters=_FakeRegistry(adapter),
        )
    async with app.state.db.session() as session:
        owner = await _owner(session)
        await sync_dingtalk_contacts(
            session, settings=app.state.settings, owner_id=owner.id,
            adapters=_FakeRegistry(adapter),
        )

    async with app.state.db.session() as session:
        accounts = (
            await session.execute(
                select(PlatformAccount).where(
                    PlatformAccount.platform == "dingtalk",
                    PlatformAccount.platform_user_id == "dt-new-004",
                )
            )
        ).scalars().all()
        assert len(accounts) == 1, f"expected one account, got {len(accounts)}"
