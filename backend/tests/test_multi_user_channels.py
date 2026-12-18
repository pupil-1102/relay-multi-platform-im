from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import PlatformAccount, User
from backend.app.platform import build_registry
from backend.app.services import realtime as realtime_module
from backend.app.services.events import EventBus
from backend.app.services.realtime import RealtimeManager
from backend.app.services.runners import RunnerManager


class FakeMirror:
    instances: list["FakeMirror"] = []

    def __init__(self, settings, db, adapters, bus) -> None:  # noqa: ANN001
        self.status = {"state": "stopped", "detail": "", "owners": []}
        self._task = None
        self.started_with: list[str] = []
        FakeMirror.instances.append(self)

    async def start(self, owner_id: str) -> None:
        self.started_with.append(owner_id)
        self.status = {"state": "running", "detail": owner_id, "owners": [owner_id]}

    async def stop(self) -> None:
        self.status = {"state": "stopped", "detail": "", "owners": []}


class FakeDws:
    instances: list["FakeDws"] = []

    def __init__(self, settings, db, adapters, bus) -> None:  # noqa: ANN001
        self.status = {"state": "stopped", "detail": "", "events": 0}
        self.started_with: list[str] = []
        FakeDws.instances.append(self)

    async def start(self, owner_id: str) -> None:
        self.started_with.append(owner_id)
        self.status = {"state": "running", "detail": "", "events": 0}

    async def stop(self) -> None:
        self.status = {"state": "stopped", "detail": "", "events": 0}


class FakePoller:
    instances: list["FakePoller"] = []

    def __init__(self, settings, db, adapters, bus) -> None:  # noqa: ANN001
        self.status = {"state": "stopped", "detail": "", "polls": 0}
        self.started = 0
        FakePoller.instances.append(self)

    async def start(self) -> None:
        self.started += 1
        self.status = {"state": "running", "detail": "", "polls": 0}

    async def stop(self) -> None:
        self.status = {"state": "stopped", "detail": "", "polls": 0}


class FakeFeishuRunner:
    instances: list["FakeFeishuRunner"] = []

    def __init__(self, settings, db, adapters, bus, owner_id) -> None:  # noqa: ANN001
        self.platform = "feishu"
        self.owner_id = owner_id
        self.status = {"state": "running", "detail": ""}
        FakeFeishuRunner.instances.append(self)

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self.status = {"state": "stopped", "detail": ""}


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "_env_file": None,
        "database_url": f"sqlite+aiosqlite:///{(tmp_path / 'multi.db').as_posix()}",
        "data_dir": tmp_path,
        "file_dir": tmp_path / "files",
        "frontend_dist": tmp_path / "dist",
        "secret_key": "test-secret-key-for-multi-user-checks",
        "demo_mode": False,
        "enable_real_channels": True,
        "multi_user_channels": True,
        "feishu_user_mirror_enabled": True,
        "dingtalk_dws_im_mirror_enabled": True,
        "dingtalk_dws_enabled": True,
        "wecom_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)


async def _seed_accounts(db: Database) -> dict[str, str]:
    """Three users: two with platform accounts, one without.

    The Feishu accounts carry a token on purpose: the mirror requires a
    user_access_token to do anything, and RealtimeManager now refuses to start
    it without one. A fixture without a token would model a directory-synced
    contact that never authorised Relay, not an operator.
    """
    async with db.session() as session:
        users = {}
        for key, platform, handle in (
            ("alice", "feishu", "ou_alice"),
            ("alice_dt", "dingtalk", "alice_dt"),
            ("bob", "feishu", "ou_bob_multi"),
            ("carol", None, None),
        ):
            name = key.split("_")[0]
            if name not in users:
                user = User(email=f"{name}@example.com", display_name=name.title())
                session.add(user)
                await session.flush()
                users[name] = user.id
            if platform:
                session.add(
                    PlatformAccount(
                        user_id=users[name],
                        platform=platform,
                        platform_user_id=handle,
                        display_name=name.title(),
                        status="connected",
                        # Only Feishu needs a stored user token; DingTalk uses dws.
                        access_token_enc="enc-token" if platform == "feishu" else None,
                    )
                )
        await session.commit()
        return users


@pytest.fixture()
def patches(monkeypatch: pytest.MonkeyPatch):
    FakeMirror.instances.clear()
    FakeDws.instances.clear()
    FakePoller.instances.clear()
    FakeFeishuRunner.instances.clear()
    monkeypatch.setattr(realtime_module, "FeishuUserMirror", FakeMirror)
    monkeypatch.setattr(realtime_module, "DingTalkDwsMirror", FakeMirror)
    monkeypatch.setattr(realtime_module, "DwsSidecar", FakeDws)
    monkeypatch.setattr(realtime_module, "WeComTodoPoller", FakePoller)
    monkeypatch.setattr("backend.app.services.runners.FeishuRunner", FakeFeishuRunner)

    # New gate: only a DingTalk binding that also has a local dws profile may
    # consume personal todo events. Fake a successful profile resolution for
    # every handle so channel-start tests stay about channel wiring.
    async def _fake_resolve(settings, user_id):  # noqa: ANN001, ARG001
        return f"corp:{user_id}"

    monkeypatch.setattr(realtime_module, "resolve_dws_profile", _fake_resolve)
    yield


@pytest.mark.asyncio
async def test_multi_user_channels_start_per_owner(tmp_path: Path, patches):
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    adapters = build_registry(settings)
    bus = EventBus()
    manager = RealtimeManager(settings, db, adapters, bus)

    await manager.start(users["alice"])
    assert len(FakeMirror.instances) == 2, "alice has both Feishu and DingTalk accounts"
    # ``RealtimeManager.__init__`` builds one sidecar eagerly (``manager.dws``);
    # per-owner connections are created by ``_start_dws_for`` on start.
    started = [
        instance
        for instance in FakeDws.instances
        if instance.started_with == [users["alice"]]
    ]
    assert len(started) == 1, "alice must get exactly one dws connection"
    assert FakePoller.instances[0].started == 1

    await manager.start(users["bob"])
    assert len(FakeMirror.instances) == 3, "bob adds one Feishu mirror"
    # Only accounts that actually have a DingTalk binding AND a local dws
    # profile can consume personal todo events. Bob has no DingTalk account, so
    # he gets no dws sidecar and must not show up as an error or hold a slot.
    assert not any(
        instance.started_with == [users["bob"]] for instance in FakeDws.instances
    ), "bob has no DingTalk binding, so no dws connection"
    assert users["bob"] not in manager.status()["dws"].get("owners", {})

    await manager.start(users["alice"])
    assert len(FakeMirror.instances) == 3, "starting the same owner twice is a no-op"
    assert sum(
        1 for instance in FakeDws.instances if instance.started_with == [users["alice"]]
    ) == 1, "a second start must not add a connection"

    status = manager.status()
    assert status["settings"]["multi_user"] is True
    assert set(status["owners"]) == {users["alice"], users["bob"]}
    assert status["owners"][users["alice"]]["feishu_mirror"]["state"] == "running"
    # Bob has no DingTalk account, so no mirror — the DingTalk mirror is not
    # reserved for the first owner any more.
    assert status["owners"][users["bob"]]["dingtalk_mirror"]["state"] == "idle"
    assert status["settings"]["dws_owners"] == [users["alice"]]

    await manager.stop()
    assert all(mirror.status["state"] == "stopped" for mirror in FakeMirror.instances)
    assert manager.status()["owners"] == {}
    await db.dispose()


@pytest.mark.asyncio
async def test_two_dingtalk_owners_each_get_their_own_mirror(tmp_path: Path, patches):
    """The gate that reserved the DingTalk mirror for the first owner is gone.

    It existed because dws used to hold a single login profile; each user has
    their own profile now, so both accounts must mirror independently.
    """
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    async with db.session() as session:
        session.add(
            PlatformAccount(
                user_id=users["bob"],
                platform="dingtalk",
                platform_user_id="bob_dt",
                display_name="Bob",
                status="connected",
            )
        )
        await session.commit()
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())

    await manager.start(users["alice"])
    await manager.start(users["bob"])

    status = manager.status()
    assert status["owners"][users["alice"]]["dingtalk_mirror"]["state"] == "running"
    assert status["owners"][users["bob"]]["dingtalk_mirror"]["state"] == "running"
    started = {tuple(m.started_with) for m in FakeMirror.instances}
    assert (users["bob"],) in started, "bob must get his own mirror instance"

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_dws_connection_cap_reports_unavailable(tmp_path: Path, patches):
    """Beyond the cap an eligible owner is told todo events are unavailable."""
    settings = _settings(tmp_path, dingtalk_dws_max_connections=1)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    # Both owners need a DingTalk binding to be eligible for a todo connection.
    async with db.session() as session:
        session.add(
            PlatformAccount(
                user_id=users["bob"],
                platform="dingtalk",
                platform_user_id="bob_dt",
                display_name="Bob",
                status="connected",
            )
        )
        await session.commit()
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())

    await manager.start(users["alice"])
    await manager.start(users["bob"])

    started = [instance for instance in FakeDws.instances if instance.started_with]
    assert len(started) == 1, "the cap must bound the connections"
    dws = manager.status()["dws"]
    entry = dws["owners"][users["bob"]]
    assert entry["state"] == "unavailable"
    assert "上限" in entry["detail"]

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_dws_owner_without_local_profile_is_skipped_silently(
    tmp_path: Path, patches, monkeypatch
):
    """A binding that never scanned the dws QR must not take a slot or error."""
    settings = _settings(tmp_path, dingtalk_dws_max_connections=1)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    async with db.session() as session:
        session.add(
            PlatformAccount(
                user_id=users["bob"],
                platform="dingtalk",
                platform_user_id="bob_dt",
                display_name="Bob",
                status="connected",
            )
        )
        await session.commit()

    seen = []

    async def _resolve(settings, user_id):  # noqa: ANN001, ARG001
        seen.append(user_id)
        if user_id == "bob_dt":
            from backend.app.platform.base import PlatformError

            raise PlatformError("该 userId 未在 dws profile list 中", code="dingtalk_dws_profile_not_found")
        return f"corp:{user_id}"

    monkeypatch.setattr(realtime_module, "resolve_dws_profile", _resolve)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    await manager.start(users["bob"])

    started = [instance for instance in FakeDws.instances if instance.started_with]
    assert len(started) == 0, "no local profile means no connection attempt"
    assert "bob_dt" in seen
    assert users["bob"] not in manager.status()["dws"].get("owners", {})

    # Alice, who has a profile, still gets the single slot: the skipped owner
    # consumed nothing.
    await manager.start(users["alice"])
    started = [instance for instance in FakeDws.instances if instance.started_with]
    assert len(started) == 1

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_retry_connects_after_profile_becomes_available(tmp_path: Path, patches):
    """A later QR login makes the owner eligible; the supervisor connects it."""
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    await manager.start(users["bob"])
    assert not any(i.started_with == [users["bob"]] for i in FakeDws.instances)

    async with db.session() as session:
        session.add(
            PlatformAccount(
                user_id=users["bob"],
                platform="dingtalk",
                platform_user_id="bob_dt",
                display_name="Bob",
                status="connected",
            )
        )
        await session.commit()

    await manager._retry_dws_connections()
    assert any(i.started_with == [users["bob"]] for i in FakeDws.instances)

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_retry_clears_stale_cap_entry_after_binding_removed(tmp_path: Path, patches):
    settings = _settings(tmp_path, dingtalk_dws_max_connections=1)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    await manager.start(users["alice"])
    await manager.start(users["bob"])
    manager._dws_unavailable[users["bob"]] = "stale"
    await manager._retry_dws_connections()
    assert users["bob"] not in manager._dws_unavailable

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_proactive_token_refresh_round(tmp_path: Path, patches, monkeypatch):
    """Tokens near expiry are refreshed in the background, not only lazily."""
    from datetime import UTC, datetime, timedelta

    from backend.app.security import encrypt_secret

    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    async with db.session() as session:
        rows = (await session.scalars(select(PlatformAccount))).all()
        for row in rows:
            if row.platform == "feishu":
                row.refresh_token_enc = encrypt_secret("refresh-token", settings)
                row.token_expires_at = datetime.now(UTC) + timedelta(minutes=2)
        await session.commit()

    calls: list[str] = []

    async def _fake_refresh(session, account, settings_, **kwargs):  # noqa: ANN001, ARG001
        calls.append(account.id)
        assert kwargs.get("mark_expired_on_failure") is False
        assert kwargs.get("lead") is not None
        account.token_expires_at = datetime.now(UTC) + timedelta(hours=2)
        await session.commit()
        from backend.app.services.accounts import context_for

        return context_for(account, settings_)

    monkeypatch.setattr(realtime_module, "ensure_fresh_account", _fake_refresh)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    await manager.start(users["alice"])

    await manager._refresh_user_tokens()
    assert len(calls) == 2, "both feishu accounts were within the 10 min window"
    # A second pass inside the throttle window does not refresh again.
    await manager._refresh_user_tokens()
    assert len(calls) == 2

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_proactive_token_refresh_skips_accounts_without_refresh_token(
    tmp_path: Path, patches, monkeypatch
):
    """A directory-synced contact has no token at all and must not be touched."""
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    called: list[str] = []

    async def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        called.append("x")
        raise AssertionError("must not refresh accounts without a refresh token")

    monkeypatch.setattr(realtime_module, "ensure_fresh_account", _boom)
    await manager.start(users["bob"])
    await manager._refresh_user_tokens()
    assert called == []

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_owner_without_platform_account_gets_no_mirror(tmp_path: Path, patches):
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())

    await manager.start(users["carol"])
    assert FakeMirror.instances == []
    assert manager.status()["owners"][users["carol"]] == {
        "feishu_mirror": {"state": "idle", "detail": "未启用或该账号未绑定平台"},
        "dingtalk_mirror": {"state": "idle", "detail": "未启用或该账号未绑定平台"},
    }
    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_single_operator_mode_is_unchanged(tmp_path: Path, patches):
    settings = _settings(tmp_path, multi_user_channels=False)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())

    await manager.start(users["alice"])
    assert len(FakeMirror.instances) == 2
    await manager.start(users["bob"])
    assert len(FakeMirror.instances) == 2, "single-operator mode ignores a second owner"

    status = manager.status()
    assert status["settings"]["multi_user"] is False
    assert "owners" not in status
    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_rebinding_adds_the_missing_channel(tmp_path: Path, patches):
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())

    await manager.start(users["alice"])
    assert len(FakeMirror.instances) == 2
    await manager.stop()

    # Unbind the Feishu identity, restart: only the DingTalk mirror comes up.
    async with db.session() as session:
        row = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == users["alice"],
                PlatformAccount.platform == "feishu",
            )
        )
        assert row is not None
        await session.delete(row)
        await session.commit()
    FakeMirror.instances.clear()
    await manager.start(users["alice"])
    assert len(FakeMirror.instances) == 1

    # Re-bind a Feishu identity: the next start() adds just that channel.
    # It carries a token because a real re-authorisation always stores one, and
    # the mirror will not start without it.
    async with db.session() as session:
        session.add(
            PlatformAccount(
                user_id=users["alice"],
                platform="feishu",
                platform_user_id="ou_alice_rebound",
                display_name="Alice",
                status="connected",
                access_token_enc="enc-token",
            )
        )
        await session.commit()
    await manager.start(users["alice"])
    assert len(FakeMirror.instances) == 2, "the Feishu mirror is added back once"

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_runner_manager_binds_the_first_bot_owner(tmp_path: Path, patches):
    settings = _settings(
        tmp_path,
        multi_user_channels=False,
        feishu_enabled=True,
        dingtalk_enabled=False,
        wecom_enabled=False,
    )
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)
    manager = RunnerManager(settings, db, build_registry(settings), EventBus())

    await manager.start(users["alice"])
    await manager.start(users["bob"])
    assert len(FakeFeishuRunner.instances) == 1
    assert manager.info()["bot_owner_id"] == users["alice"]

    await manager.stop()
    assert manager.info()["bot_owner_id"] is None
    await db.dispose()


# --- Feishu mirror must not start without a user token ---------------------


@pytest.mark.asyncio
async def test_owner_with_account_but_no_token_gets_no_feishu_mirror(
    tmp_path: Path, patches
):
    """A directory contact has status=connected but no token.

    Starting the mirror for such an account can only fail, once every poll
    interval, forever. In the real DB this produced 437 identical warnings and an
    "error" state that looked like an outage while the operator's own account was
    perfectly healthy.
    """
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)

    # Strip the token from alice's Feishu account: now it models a person who was
    # synced from the directory but never authorised Relay.
    async with db.session() as session:
        row = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == users["alice"],
                PlatformAccount.platform == "feishu",
            )
        )
        assert row is not None
        row.access_token_enc = None
        await session.commit()

    FakeMirror.instances.clear()
    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    await manager.start(users["alice"])

    # Only the DingTalk mirror should have been created.
    started = manager.status()["owners"][users["alice"]]
    assert started["feishu_mirror"]["state"] == "idle", started
    assert len(FakeMirror.instances) == 1, (
        "only the DingTalk mirror may start; a Feishu mirror without a token "
        "would poll-fail forever"
    )

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_empty_string_token_is_treated_as_missing(tmp_path: Path, patches):
    """An empty string is stored in some legacy rows; it must count as absent."""
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)

    async with db.session() as session:
        row = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == users["alice"],
                PlatformAccount.platform == "feishu",
            )
        )
        assert row is not None
        row.access_token_enc = ""
        await session.commit()

    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    assert await manager._has_user_token(users["alice"], "feishu") is False

    await manager.stop()
    await db.dispose()


@pytest.mark.asyncio
async def test_owner_with_token_still_gets_the_mirror(tmp_path: Path, patches):
    """The guard must not disable a healthy account."""
    settings = _settings(tmp_path)
    db = Database(settings)
    await db.init()
    users = await _seed_accounts(db)

    manager = RealtimeManager(settings, db, build_registry(settings), EventBus())
    assert await manager._has_user_token(users["alice"], "feishu") is True

    FakeMirror.instances.clear()
    await manager.start(users["alice"])
    assert len(FakeMirror.instances) == 2, "Feishu + DingTalk mirrors expected"
    assert manager.status()["owners"][users["alice"]]["feishu_mirror"]["state"] == "running"

    await manager.stop()
    await db.dispose()
