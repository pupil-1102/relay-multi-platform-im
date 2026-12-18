"""Regression tests for ``DingTalkDwsMirror`` polling + dws error typing.

Covers the two 2026-12-03 P0/P1 fixes that had no test at all:

* **P0-4** — ``_poll_once`` used to advance ``_last_poll`` unconditionally, so a
  conversation that failed to sync was skipped forever (the next window started
  *after* the messages that failed). It also reported ``running`` while nothing
  was being ingested, and retried a dead session at a fixed interval.
* **P1-8(b)** — ``_dws_json`` raised bare ``RuntimeError`` for four distinct
  causes, erasing the difference between "not logged in", "timed out",
  "CLI missing" and "garbage output". It now raises ``PlatformError`` with a
  distinguishable code, reusing ``platform.dingtalk.classify_dws_failure``.

The mirror talks to the outside world only through
``asyncio.create_subprocess_exec``, so the tests patch that and assert on the
argv / stdout the mirror depends on.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import PlatformAccount, User
from backend.app.platform.base import PlatformError
from backend.app.platform.registry import AdapterRegistry
from backend.app.services.dingtalk_mirror import DingTalkDwsMirror
from backend.app.services.events import EventBus

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"


def _settings(root: Path, **overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(root / 'app.db').as_posix()}",
        data_dir=root,
        file_dir=root / "files",
        demo_mode=False,
        seed_demo=False,
        dingtalk_dws_command="dws-test",
        dingtalk_dws_im_mirror_enabled=True,
        dingtalk_dws_im_interval=8,
        **overrides,
    )


@asynccontextmanager
async def mirror_env(**overrides: Any):
    root = SCRATCH / f"dt-mirror-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    settings = _settings(root, **overrides)
    db = Database(settings)
    await db.init()
    try:
        async with db.session() as session:
            owner = User(display_name="演示用户")
            session.add(owner)
            await session.flush()
            session.add(
                PlatformAccount(
                    user_id=owner.id,
                    platform="dingtalk",
                    platform_user_id="staff_owner",
                    display_name="演示用户",
                    status="connected",
                )
            )
            await session.commit()
            owner_id = owner.id
        mirror = DingTalkDwsMirror(
            settings, db, AdapterRegistry({}, demo_mode=False), EventBus()
        )
        mirror._owner_id = owner_id
        mirror._running = True
        yield settings, db, mirror
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


def _conversations(*ids: str) -> dict[str, Any]:
    return {
        "data": {
            "conversations": [
                {"conversationId": cid, "name": cid, "type": "group"} for cid in ids
            ]
        }
    }


def _patch_dws(
    monkeypatch,
    *,
    conversations: dict[str, Any] | None = None,
    fail_chats: dict[str, BaseException] | None = None,
) -> list[list[str]]:
    """Replace ``_dws_json`` at the class level and record every argv.

    ``+recent-conversations`` is answered from ``conversations``;
    ``+chat-messages`` raises for any chat in ``fail_chats`` and returns an
    empty page otherwise. This keeps the *real* ``_poll_once`` / ``_loop``
    control flow under test (that is where the bug lived).

    The module-level profile resolver is injected too: the mirror scopes every
    call to the owner's own profile, and resolving it would otherwise spawn a
    real ``dws profile list``.
    """
    calls: list[list[str]] = []
    failing = fail_chats or {}

    async def fake_resolve(settings, user_id):  # noqa: ANN001
        return f"dingTestCorp0000000000000000000000:{user_id}"

    monkeypatch.setattr(
        "backend.app.services.dingtalk_mirror.resolve_dws_profile", fake_resolve
    )

    async def fake_dws_json(self, args: list[str], *, profile=None) -> dict[str, Any]:  # noqa: ANN001
        calls.append(list(args))
        if "+recent-conversations" in args:
            return conversations or _conversations()
        if "+chat-messages" in args:
            chat_id = args[args.index("--group") + 1]
            exc = failing.get(chat_id)
            if exc is not None:
                raise exc
            return {"data": {"messages": []}}
        return {}

    monkeypatch.setattr(DingTalkDwsMirror, "_dws_json", fake_dws_json)
    return calls


# --------------------------------------------------------------------- P0-4


async def test_failed_conversation_does_not_advance_last_poll(monkeypatch):
    """P0-4 ①: a partial failure must keep the window so nothing is lost."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        start = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=1)
        mirror._last_poll = start
        _patch_dws(
            monkeypatch,
            conversations=_conversations("cid_ok", "cid_bad"),
            fail_chats={"cid_bad": PlatformError("boom", code="dingtalk_dws_im_query")},
        )
        succeeded, failed = await mirror._poll_once()
        assert (succeeded, failed) == (1, 1)
        assert mirror._last_poll == start, (
            "a failed conversation must not be skipped by advancing the window"
        )
        assert mirror._last_error


async def test_all_conversations_ok_advances_last_poll(monkeypatch):
    """P0-4 ②: the happy path still moves the window forward."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        start = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=1)
        mirror._last_poll = start
        _patch_dws(monkeypatch, conversations=_conversations("cid_a", "cid_b"))
        succeeded, failed = await mirror._poll_once()
        assert (succeeded, failed) == (2, 0)
        assert mirror._last_poll > start


async def test_partial_failure_is_reported_in_status_without_error_state(monkeypatch):
    """P0-4 ④: "running (1 conversation failed)" — not a silent green run."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        _patch_dws(
            monkeypatch,
            conversations=_conversations("cid_ok", "cid_bad"),
            fail_chats={"cid_bad": PlatformError("boom", code="dingtalk_dws_im_query")},
        )
        await mirror._poll_cycle()
        assert mirror.status["state"] == "running", (
            "one conversation failing is not a mirror-wide error"
        )
        assert mirror.status["failed_conversations"] == 1
        assert mirror.status["last_error"]
        assert mirror.status["polls"] == 1


async def test_clean_cycle_reports_running_with_no_failures(monkeypatch):
    """P0-4 ②: a fully successful cycle reports a clean running status."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        _patch_dws(monkeypatch, conversations=_conversations("cid_a"))
        await mirror._poll_cycle()
        assert mirror.status["state"] == "running"
        assert mirror.status["failed_conversations"] == 0
        assert mirror.status["polls"] == 1


async def test_backoff_grows_then_resets(monkeypatch):
    """P0-4 ③: consecutive failures double the delay."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        _patch_dws(
            monkeypatch,
            conversations=_conversations("cid_bad"),
            fail_chats={"cid_bad": PlatformError("boom", code="dingtalk_dws_im_query")},
        )
        delays: list[float] = []
        for _ in range(4):
            await mirror._poll_cycle()
            delays.append(mirror._backoff_delay())
        # interval is 8 in these settings; the counter is already 1 after the
        # first failing cycle, so the delays double from one interval.
        assert delays == [16, 32, 64, 128]


async def test_backoff_is_capped_at_five_minutes(monkeypatch):
    """P0-4 ④: a dead session must not exceed a 300s wait."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        _patch_dws(
            monkeypatch,
            conversations=_conversations("cid_bad"),
            fail_chats={"cid_bad": PlatformError("boom", code="dingtalk_dws_im_query")},
        )
        for _ in range(12):
            await mirror._poll_cycle()
        assert mirror._backoff_delay() == 300


async def test_backoff_resets_after_a_successful_cycle(monkeypatch):
    """P0-4 ③(2): recovery restores the normal interval and clears the counter."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        calls = {"n": 0}

        async def fake_resolve(settings, user_id):  # noqa: ANN001
            return f"dingTestCorp0000000000000000000000:{user_id}"

        monkeypatch.setattr(
            "backend.app.services.dingtalk_mirror.resolve_dws_profile", fake_resolve
        )

        async def flaky_dws_json(self, args: list[str], *, profile=None) -> dict[str, Any]:  # noqa: ANN001
            if "+recent-conversations" in args:
                return _conversations("cid_bad")
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PlatformError("boom", code="dingtalk_dws_im_query")
            return {"data": {"messages": []}}

        monkeypatch.setattr(DingTalkDwsMirror, "_dws_json", flaky_dws_json)
        await mirror._poll_cycle()
        await mirror._poll_cycle()
        assert mirror._backoff_delay() == 32, "two failures -> counter 2 -> 8 * 2**2"
        await mirror._poll_cycle()
        assert mirror._consecutive_failures == 0
        assert mirror._backoff_delay() == 8, "recovery returns to the base interval"


# ---------------------------------------------------------------- P1-8(b)


def _install_proc(monkeypatch, *, stdout: bytes = b"{}", returncode: int = 0,
                  stderr: bytes = b"", raise_exc: BaseException | None = None) -> None:
    class Proc:
        def __init__(self) -> None:
            self.returncode = returncode

        async def communicate(self):
            return stdout, stderr

    async def fake_exec(*args, **kwargs):
        if raise_exc is not None:
            raise raise_exc
        return Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)


async def test_missing_dws_binary_raises_platform_error(monkeypatch):
    """P1-8(b) ④: FileNotFoundError → dingtalk_dws_missing."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        _install_proc(monkeypatch, raise_exc=FileNotFoundError("dws"))
        with pytest.raises(PlatformError) as exc:
            await mirror._dws_json(["chat", "+recent-conversations"])
        assert exc.value.code == "dingtalk_dws_missing"


async def test_dws_timeout_raises_retryable_platform_error(monkeypatch):
    """P1-8(b) ⑤: TimeoutError → dingtalk_dws_timeout, retryable."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        _install_proc(monkeypatch, raise_exc=asyncio.TimeoutError())
        with pytest.raises(PlatformError) as exc:
            await mirror._dws_json(["chat", "+recent-conversations"])
        assert exc.value.code == "dingtalk_dws_timeout"
        assert exc.value.retryable is True


async def test_dws_authcode_failure_raises_not_logged_in(monkeypatch):
    """P1-8(b) ⑥: a dead login is distinguishable, not a generic RuntimeError."""
    body = json.dumps(
        {
            "error": {
                "server_error_code": "invalidParameter.authCode.notFound",
                "message": "authCode not found",
            }
        }
    ).encode()
    async with mirror_env() as (_settings_obj, _db, mirror):
        _install_proc(monkeypatch, returncode=1, stderr=body)
        with pytest.raises(PlatformError) as exc:
            await mirror._dws_json(["chat", "+recent-conversations"])
        assert exc.value.code == "dingtalk_dws_not_logged_in"
        assert "dws auth login" in exc.value.message


async def test_dws_non_auth_failure_uses_the_query_code(monkeypatch):
    """P1-8(b): a read failure must not borrow the *send* error code."""
    body = json.dumps(
        {"error": {"reason": "business_error", "server_error_code": "OPEN_CID_INVALID"}}
    ).encode()
    async with mirror_env() as (_settings_obj, _db, mirror):
        _install_proc(monkeypatch, returncode=1, stderr=body)
        with pytest.raises(PlatformError) as exc:
            await mirror._dws_json(["chat", "+recent-conversations"])
        assert exc.value.code == "dingtalk_dws_im_query"


async def test_dws_non_json_raises_bad_json(monkeypatch):
    """P1-8(b) ⑦: garbage output → dingtalk_dws_bad_json."""
    async with mirror_env() as (_settings_obj, _db, mirror):
        _install_proc(monkeypatch, stdout=b"not json")
        with pytest.raises(PlatformError) as exc:
            await mirror._dws_json(["chat", "+recent-conversations"])
        assert exc.value.code == "dingtalk_dws_bad_json"


# --------------------------------------------------------------------------
# createTime is Beijing wall-clock, not the host's local zone
# --------------------------------------------------------------------------


def test_parse_time_treats_a_naive_dws_timestamp_as_beijing():
    """dws prints ``"2026-12-15 20:03:00"`` with no offset.

    Assuming the host zone (UTC in the container) put every mirrored DingTalk
    message 8 hours in the future — it then sorted above messages Relay had just
    sent, so a conversation looked like it had replies that never happened.

    The zone is asserted as a fixed +08:00 rather than compared to the host's
    local zone, so the test fails on a UTC machine (where the bug bites) and on
    a +08 dev box alike.
    """
    parsed = DingTalkDwsMirror._parse_time("2026-12-15 20:03:00")
    assert parsed is not None
    assert parsed.utcoffset() == timedelta(hours=8), parsed
    # 20:03 Beijing is 12:03 UTC — the value that matches what Relay sent.
    assert parsed.astimezone(UTC) == datetime(2026, 12, 15, 12, 3, tzinfo=UTC)


def test_parse_time_is_independent_of_the_host_timezone(monkeypatch):
    """The parser must not consult the host clock at all.

    A naive timestamp's zone must come from the fixed DINGTALK_TZ constant. This
    replaces ``datetime`` with a subclass whose ``now()`` raises, so any
    implementation that falls back to the host zone fails loudly instead of
    silently agreeing with a +08 developer machine.
    """
    import backend.app.services.dingtalk_mirror as mirror_module

    class _NoNowDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001
            raise AssertionError("_parse_time must not read the host clock")

    monkeypatch.setattr(mirror_module, "datetime", _NoNowDateTime)

    parsed = DingTalkDwsMirror._parse_time("2026-12-15 20:03:00")
    assert parsed is not None
    assert parsed.astimezone(UTC) == datetime(2026, 12, 15, 12, 3, tzinfo=UTC), parsed


def test_parse_time_accepts_the_iso_form_too():
    """The CLI's ``T`` variant must land on the same instant."""
    with_space = DingTalkDwsMirror._parse_time("2026-12-15 20:03:00")
    with_t = DingTalkDwsMirror._parse_time("2026-12-15T20:03:00")
    assert with_space == with_t


def test_parse_time_keeps_an_explicit_offset():
    """A timestamp that already carries a zone must not be shifted again."""
    parsed = DingTalkDwsMirror._parse_time("2026-12-15T20:03:00+00:00")
    assert parsed is not None
    assert parsed.astimezone(UTC) == datetime(2026, 12, 15, 20, 3, tzinfo=UTC)


def test_parse_time_returns_none_for_empty():
    assert DingTalkDwsMirror._parse_time("") is None
    assert DingTalkDwsMirror._parse_time("not a time") is None


# --------------------------------------------------------------------------
# P1-4 log noise: repeated identical failures are logged once (5-minute gate)
# --------------------------------------------------------------------------


async def test_repeated_whole_cycle_error_logs_once_and_state_still_updates(
    monkeypatch, caplog
):
    """A dead dws session used to log a full warning every poll cycle."""
    import logging

    async with mirror_env() as (_settings_obj, _db, mirror):
        calls = {"n": 0}

        async def fake_resolve(settings, user_id):  # noqa: ANN001
            return f"dingTestCorp0000000000000000000000:{user_id}"

        monkeypatch.setattr(
            "backend.app.services.dingtalk_mirror.resolve_dws_profile", fake_resolve
        )

        async def always_fail(self, args: list[str], *, profile=None):  # noqa: ANN001
            calls["n"] += 1
            raise PlatformError("same boom", code="dingtalk_dws_im_query")

        monkeypatch.setattr(DingTalkDwsMirror, "_dws_json", always_fail)
        caplog.set_level(logging.WARNING, logger="backend.app.services.dingtalk_mirror")
        for _ in range(4):
            await mirror._poll_cycle()

        assert calls["n"] == 4
        # Status / counter / backoff still advance on every failed cycle.
        assert mirror.status["state"] == "error"
        assert mirror._consecutive_failures == 4
        assert mirror._backoff_delay() == 128
        lines = [r for r in caplog.records if "DingTalk DWS IM mirror failed" in r.getMessage()]
        assert len(lines) == 1, [r.getMessage() for r in caplog.records]


async def test_different_cycle_error_logs_immediately_then_dedups(
    monkeypatch, caplog
):
    import logging

    async with mirror_env() as (_settings_obj, _db, mirror):
        async def fake_resolve(settings, user_id):  # noqa: ANN001
            return f"dingTestCorp0000000000000000000000:{user_id}"

        monkeypatch.setattr(
            "backend.app.services.dingtalk_mirror.resolve_dws_profile", fake_resolve
        )

        sequence = iter(["boom A", "boom A", "boom B", "boom B"])

        async def flaky(self, args: list[str], *, profile=None):  # noqa: ANN001
            raise PlatformError(next(sequence), code="dingtalk_dws_im_query")

        monkeypatch.setattr(DingTalkDwsMirror, "_dws_json", flaky)
        caplog.set_level(logging.WARNING, logger="backend.app.services.dingtalk_mirror")
        for _ in range(4):
            await mirror._poll_cycle()

        messages = [
            r.getMessage()
            for r in caplog.records
            if "DingTalk DWS IM mirror failed" in r.getMessage()
        ]
        assert len(messages) == 2
        assert "boom A" in messages[0]
        assert "boom B" in messages[1]


async def test_partial_failure_status_updates_still_happen_every_cycle(
    monkeypatch, caplog
):
    """The running + failed_conversations state is not suppressed by the gate."""
    import logging

    async with mirror_env() as (_settings_obj, _db, mirror):
        _patch_dws(
            monkeypatch,
            conversations=_conversations("cid_ok", "cid_bad"),
            fail_chats={"cid_bad": PlatformError("boom", code="dingtalk_dws_im_query")},
        )
        caplog.set_level(logging.WARNING, logger="backend.app.services.dingtalk_mirror")
        for _ in range(3):
            await mirror._poll_cycle()
        assert mirror.status["state"] == "running"
        assert mirror.status["failed_conversations"] == 1
        assert mirror.status["polls"] == 3
        assert mirror._consecutive_failures == 3
        lines = [
            r for r in caplog.records
            if "DingTalk DWS conversation sync failed cid_bad" in r.getMessage()
        ]
        assert len(lines) == 1


async def test_conversation_error_logs_again_after_recovery(monkeypatch, caplog):
    import logging

    async with mirror_env() as (_settings_obj, _db, mirror):
        state = {"fail": True}

        async def fake_resolve(settings, user_id):  # noqa: ANN001
            return f"dingTestCorp0000000000000000000000:{user_id}"

        monkeypatch.setattr(
            "backend.app.services.dingtalk_mirror.resolve_dws_profile", fake_resolve
        )

        async def fake_dws_json(self, args: list[str], *, profile=None):  # noqa: ANN001
            if "+recent-conversations" in args:
                return _conversations("cid_bad")
            if state["fail"]:
                raise PlatformError("boom", code="dingtalk_dws_im_query")
            return {"data": {"messages": []}}

        monkeypatch.setattr(DingTalkDwsMirror, "_dws_json", fake_dws_json)
        caplog.set_level(logging.WARNING, logger="backend.app.services.dingtalk_mirror")
        await mirror._poll_cycle()
        await mirror._poll_cycle()
        state["fail"] = False
        await mirror._poll_cycle()  # recovers
        state["fail"] = True
        await mirror._poll_cycle()  # fails again: a new episode -> log once

        lines = [
            r for r in caplog.records
            if "DingTalk DWS conversation sync failed cid_bad" in r.getMessage()
        ]
        assert len(lines) == 2, [r.getMessage() for r in caplog.records]
