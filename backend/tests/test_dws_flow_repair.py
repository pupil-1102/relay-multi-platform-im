"""t9 regressions for the t6 findings R-1..R-8.

Each test is written to fail on the pre-fix code, not merely to pass on the
fixed one — in particular the ``_run_forever`` test catches the missing
``await`` (a coroutine would make ``" ".join(command)`` raise), and the
``_drain`` tests cover the ``{"success":false,...}`` false-positive.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from backend.app.config import Settings
from backend.app.platform.base import PlatformError
from backend.app.services import dws_auth as module
from backend.app.services.dws_auth import (
    FINISHED_FLOW_KEEP,
    STATE_FAILED,
    STATE_PENDING,
    STATE_SUCCESS,
    DwsAuthManager,
    DwsFlow,
    _hint_from_stderr_line,
)


def _settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        dingtalk_dws_command="dws-test",
        **overrides,
    )


class _Proc:
    def __init__(self, payload: Any, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


def _flow(**overrides: Any) -> DwsFlow:
    base = dict(
        flow_id="flow-1",
        owner_id="owner-1",
        process=None,  # type: ignore[arg-type]
        qr_svg="<svg/>",
        expires_in=900,
        deadline=0.0,
    )
    base.update(overrides)
    return DwsFlow(**base)  # type: ignore[arg-type]


def _async_value(value: Any):
    """A coroutine function returning ``value`` — for monkeypatching awaits."""

    async def _inner(*_args: Any, **_kwargs: Any):
        return value

    return _inner


# --------------------------------------------------------------------------
# R-3: ``_command`` is a coroutine — ``_run_forever`` must await it
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_forever_spawns_with_the_owners_full_profile(monkeypatch):
    """A missing ``await`` turns ``command`` into a coroutine.

    ``" ".join(coroutine)`` then raises TypeError and the connection never
    starts, so the ``--profile`` would never reach dws. This test drives the
    real ``_run_forever`` and asserts the argv handed to the spawn.
    """
    from backend.app.services import realtime as realtime_module
    from backend.app.services.realtime import DwsSidecar

    owner_id = "owner-1"
    user_id = "00000000000000000001"
    profile = f"dingTestCorp0000000000000000000000:{user_id}"

    settings = _settings(dingtalk_dws_role_types="creator,executor,participant")
    sidecar = DwsSidecar(settings, db=None, adapters=None, bus=None)  # type: ignore[arg-type]
    sidecar._owner_id = owner_id

    class _Account:
        platform_user_id = user_id

    class _Result:
        def scalar_one_or_none(self):
            return _Account()

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def scalar(self, _stmt):
            return _Account()

    class _Db:
        def session(self):
            return _Session()

    sidecar.db = _Db()  # type: ignore[assignment]

    async def _fake_resolve(settings_arg, uid):  # noqa: ANN001
        assert uid == user_id
        return profile

    monkeypatch.setattr(realtime_module, "resolve_dws_profile", _fake_resolve)

    seen: list[list[str]] = []

    class _Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class _Spawned:
        returncode = 0
        stdout = _Stream()
        stderr = _Stream()

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        seen.append(list(args))
        sidecar._running = False  # stop after one spawn
        return _Spawned()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    sidecar._running = True
    # Bounded: with the ``await`` missing, ``" ".join(coroutine)`` raises and
    # the retry loop would otherwise spin forever, hanging the suite instead of
    # reporting the failure.
    try:
        await asyncio.wait_for(sidecar._run_forever(), timeout=10)
    except asyncio.TimeoutError as exc:  # pragma: no cover - only on regression
        pytest.fail(
            "_run_forever did not terminate; a missing await on _command() "
            f"makes it retry forever ({exc})"
        )

    assert seen, "the connection must actually be spawned"
    argv = seen[0]
    assert "event" in argv and "consume" in argv
    assert "--profile" in argv, "the owner's profile must reach dws"
    assert argv[argv.index("--profile") + 1] == profile


@pytest.mark.asyncio
async def test_command_is_a_coroutine_function():
    """The ``await`` above is load-bearing: ``_command`` really is async."""
    import inspect

    from backend.app.services.realtime import DwsSidecar

    assert inspect.iscoroutinefunction(DwsSidecar._command)


# --------------------------------------------------------------------------
# R-2: the stderr drain must never decide the state
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drain_false_success_line_does_not_set_state():
    """``{"success":false,...}`` contains the substring ``success``.

    Substring matching reported a login that did not happen.
    """
    flow = _flow()

    class _Stream:
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = list(lines)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._lines:
                raise StopAsyncIteration
            return self._lines.pop(0)

    class _P:
        returncode = None
        stderr = _Stream(
            [b'{"success":false,"code":"PAT_SCOPE_AUTH_REQUIRED"}\n']
        )

    flow.process = _P()  # type: ignore[assignment]
    await module.DwsAuthManager(_settings())._drain(flow)  # type: ignore[arg-type]

    assert flow.state == STATE_PENDING, "the drain must never write the state"
    assert flow.observed_hint is None, "a success:false line is not even a hint"


@pytest.mark.asyncio
async def test_hint_helper_rejects_success_false_and_accepts_success_true():
    assert _hint_from_stderr_line('{"success":false,"code":"X"}') is None
    assert _hint_from_stderr_line('{"success":true}') is not None
    # Plain prose that merely contains the English word must not match either.
    assert _hint_from_stderr_line("no success here") is None
    assert _hint_from_stderr_line("登录成功") is not None


@pytest.mark.asyncio
async def test_status_does_not_report_success_while_the_process_runs(monkeypatch):
    """A running process plus a success:false line must not read as success."""
    manager = DwsAuthManager(_settings())
    flow = _flow()

    class _Running:
        returncode = None  # still running
        stderr = None

    flow.process = _Running()  # type: ignore[assignment]
    manager._flows["owner-1"] = flow
    # Even if a hint was observed, it must not become the state.
    flow.observed_hint = "dws 报告授权成功，正在确认结果"

    result = await manager.status("owner-1", "flow-1")
    assert result.state == STATE_PENDING
    assert result.profile is None


@pytest.mark.asyncio
async def test_status_success_requires_exit_code_zero(monkeypatch):
    """Only the exit code decides success, and then the profile is resolved."""
    manager = DwsAuthManager(_settings())
    flow = _flow()

    class _Exited:
        returncode = 0
        stderr = None

    flow.process = _Exited()  # type: ignore[assignment]
    manager._flows["owner-1"] = flow
    manager._profile_snapshots["owner-1"] = {"rows": []}

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "current": "other-corp:other-user",
            "rows": [
                {
                    "profile": "dingTestCorp0000000000000000000000:00000000000000000001",
                    "corpId": "dingTestCorp0000000000000000000000",
                    "userId": "00000000000000000001",
                }
            ],
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    result = await manager.status("owner-1", "flow-1")
    assert result.state == STATE_SUCCESS
    # currentProfile points elsewhere; the diff must still find the new row.
    assert result.profile == (
        "dingTestCorp0000000000000000000000:00000000000000000001"
    )


# --------------------------------------------------------------------------
# R-1: the login's profile comes from a before/after diff, not currentProfile
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_after_login_ignores_current_profile(monkeypatch):
    """currentProfile is a global pointer another user's login can move."""
    manager = DwsAuthManager(_settings())
    manager._profile_snapshots["owner-1"] = {
        "rows": [
            {
                "profile": "corpA:userA",
                "corpId": "corpA",
                "userId": "userA",
                "lastLoginAt": "2026-01-01",
            }
        ]
    }

    async def _after(settings_arg):  # noqa: ANN001
        return {
            # Another user's login moved currentProfile; it must be ignored.
            "current": "corpA:userA",
            "rows": [
                {
                    "profile": "corpA:userA",
                    "corpId": "corpA",
                    "userId": "userA",
                    "lastLoginAt": "2026-01-01",
                },
                {
                    "profile": "corpB:userB",
                    "corpId": "corpB",
                    "userId": "userB",
                },
            ],
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    resolved = await manager._resolve_profile_after_login("owner-1")
    # Only an ADDED row exists here, so it is unambiguous and reported.
    assert resolved == "corpB:userB"


@pytest.mark.asyncio
async def test_added_and_refreshed_together_is_ambiguous(monkeypatch):
    """A refreshed own profile plus another user's new row must NOT pick one.

    Giving ``added`` priority reported user A as user B: A refreshed their own
    profile while B added a new one, and A's flow resolved to B's row.
    """
    manager = DwsAuthManager(_settings())
    manager._profile_snapshots["owner-A"] = {
        "rows": [
            {
                "profile": "corpA:userA",
                "corpId": "corpA",
                "userId": "userA",
                "lastLoginAt": "2026-01-01",
                "expiresAt": "2026-01-02",
            }
        ]
    }

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "current": "corpB:userB",
            "rows": [
                # A refreshed their own existing profile...
                {
                    "profile": "corpA:userA",
                    "corpId": "corpA",
                    "userId": "userA",
                    "lastLoginAt": "2026-02-01",
                    "expiresAt": "2026-02-02",
                },
                # ...while B added a brand new one.
                {"profile": "corpB:userB", "corpId": "corpB", "userId": "userB"},
            ],
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    assert await manager._resolve_profile_after_login("owner-A") is None, (
        "both kinds changed in this window; neither may win"
    )


@pytest.mark.asyncio
async def test_snapshots_are_isolated_per_owner(monkeypatch):
    """A concurrent start by another user must not clobber this baseline."""
    manager = DwsAuthManager(_settings())
    # Owner A's own baseline.
    manager._profile_snapshots["owner-A"] = {
        "rows": [
            {
                "profile": "corpA:userA",
                "corpId": "corpA",
                "userId": "userA",
                "lastLoginAt": "2026-01-01",
                "expiresAt": "2026-01-02",
            }
        ]
    }
    # Owner B started afterwards and overwrote a single-slot baseline.
    manager._profile_snapshots["owner-B"] = {"rows": []}

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "current": "corpA:userA",
            "rows": [
                {
                    "profile": "corpA:userA",
                    "corpId": "corpA",
                    "userId": "userA",
                    "lastLoginAt": "2026-02-01",
                    "expiresAt": "2026-02-02",
                }
            ],
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    # Measured against A's own baseline, this is a plain refresh of A's row.
    assert await manager._resolve_profile_after_login("owner-A") == "corpA:userA"
    # A's slot is gone, B's is untouched.
    assert "owner-A" not in manager._profile_snapshots
    assert "owner-B" in manager._profile_snapshots


@pytest.mark.asyncio
async def test_identity_hint_mismatch_rejects_the_diff_result(monkeypatch):
    """When the CLI says who logged in, the diff must agree with it."""
    manager = DwsAuthManager(_settings())
    manager._profile_snapshots["owner-1"] = {"rows": []}
    manager._identity_hints["owner-1"] = ("corpA", "userA")

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "rows": [{"profile": "corpB:userB", "corpId": "corpB", "userId": "userB"}]
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    assert await manager._resolve_profile_after_login("owner-1") is None


@pytest.mark.asyncio
async def test_identity_hint_match_is_accepted(monkeypatch):
    manager = DwsAuthManager(_settings())
    manager._profile_snapshots["owner-1"] = {"rows": []}
    manager._identity_hints["owner-1"] = ("corpA", "userA")

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "rows": [{"profile": "corpA:userA", "corpId": "corpA", "userId": "userA"}]
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    assert await manager._resolve_profile_after_login("owner-1") == "corpA:userA"


@pytest.mark.asyncio
async def test_stale_hint_from_a_cancelled_flow_does_not_reject_the_next_one(monkeypatch):
    """A cancelled flow's hint must not poison the owner's next real login.

    The old ``not in`` guard meant a stale value could never be replaced, so
    every later real login was cross-checked against the PREVIOUS flow's
    identity and wrongly rejected.
    """
    manager = DwsAuthManager(_settings())
    # Flow 1 writes an identity hint, then is cancelled.
    manager._identity_hints["owner-1"] = ("corpA", "userA")
    manager._profile_snapshots["owner-1"] = {"rows": []}

    class _Running:
        returncode = None
        stderr = None

        def terminate(self):
            return None

        async def wait(self):
            return 0

    flow = _flow(process=_Running())  # type: ignore[arg-type]
    manager._flows["owner-1"] = flow
    await manager.cancel("owner-1", "flow-1")

    assert "owner-1" not in manager._identity_hints, "cancel must drop the hint"
    assert "owner-1" not in manager._profile_snapshots

    # Flow 2: the real identity is corpB:userB.
    manager._profile_snapshots["owner-1"] = {"rows": []}
    manager._identity_hints["owner-1"] = ("corpB", "userB")

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "rows": [{"profile": "corpB:userB", "corpId": "corpB", "userId": "userB"}]
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    resolved = await manager._resolve_profile_after_login("owner-1")
    assert resolved == "corpB:userB", "the new flow's own identity must win"


@pytest.mark.asyncio
async def test_start_clears_residue_from_a_previous_flow(monkeypatch):
    """``start`` must not inherit a previous flow's snapshot or hint."""
    manager = DwsAuthManager(_settings())
    manager._profile_snapshots["owner-1"] = {"rows": [{"profile": "corpA:userA"}]}
    manager._identity_hints["owner-1"] = ("corpA", "userA")

    async def _profiles(settings_arg):  # noqa: ANN001
        return {"rows": []}

    monkeypatch.setattr(module, "_list_profiles", _profiles)

    class _Stream:
        """Answers the URL probe with one device-flow line, then EOF."""

        def __init__(self) -> None:
            self._sent = False

        async def readline(self):
            if self._sent:
                return b""
            self._sent = True
            return (
                "  授权链接（已填入授权码）：\n"
                "https://login.dingtalk.com/oauth2/device/verify.htm?user_code=ABCD-EFGH\n"
            ).encode()

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class _Spawned:
        returncode = None
        stderr = _Stream()

    async def fake_exec(*args, **kwargs):
        return _Spawned()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    # The stale entries must be gone the moment start() begins.
    await manager.start("owner-1")
    assert "owner-1" not in manager._identity_hints
    assert manager._identity_hints == {}


@pytest.mark.asyncio
async def test_nonzero_exit_and_expiry_clear_both_dicts():
    """Every exit path must clean up, not just the exit-0 resolve."""
    manager = DwsAuthManager(_settings())

    class _Exited:
        returncode = 1
        stderr = None

    # Non-zero exit.
    flow = _flow(flow_id="flow-fail", process=_Exited())  # type: ignore[arg-type]
    manager._flows["owner-1"] = flow
    manager._profile_snapshots["owner-1"] = {"rows": []}
    manager._identity_hints["owner-1"] = ("corpA", "userA")
    await manager.status("owner-1", "flow-fail")
    assert "owner-1" not in manager._profile_snapshots
    assert "owner-1" not in manager._identity_hints

    # Expired flow.
    expired = _flow(flow_id="flow-expired", deadline=1.0, process=_Exited())  # type: ignore[arg-type]
    manager._flows["owner-1"] = expired
    manager._profile_snapshots["owner-1"] = {"rows": []}
    manager._identity_hints["owner-1"] = ("corpA", "userA")
    await manager.status("owner-1", "flow-expired")
    assert "owner-1" not in manager._profile_snapshots
    assert "owner-1" not in manager._identity_hints


@pytest.mark.asyncio
async def test_drain_writes_the_first_identity_of_its_own_flow(monkeypatch):
    """The ``not in`` guard must not block a fresh flow from recording its hint."""
    manager = DwsAuthManager(_settings())
    flow = _flow(flow_id="flow-new")

    class _Stream:
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = list(lines)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._lines:
                raise StopAsyncIteration
            return self._lines.pop(0)

    class _P:
        returncode = None
        stderr = _Stream(
            [b'{"corpId":"corpB","userId":"userB"}\n', b'{"corpId":"corpC"}\n']
        )

    flow.process = _P()  # type: ignore[assignment]
    await manager._drain(flow)
    # First extraction wins; the later line must not overwrite it.
    assert manager._identity_hints["owner-1"] == ("corpB", "userB")


@pytest.mark.asyncio
async def test_profile_after_login_detects_a_refreshed_row(monkeypatch):
    manager = DwsAuthManager(_settings())
    manager._profile_snapshots["owner-1"] = {
        "rows": [
            {
                "profile": "corpA:userA",
                "corpId": "corpA",
                "userId": "userA",
                "lastLoginAt": "2026-01-01",
                "expiresAt": "2026-01-02",
            }
        ]
    }

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "current": "corpA:userA",
            "rows": [
                {
                    "profile": "corpA:userA",
                    "corpId": "corpA",
                    "userId": "userA",
                    "lastLoginAt": "2026-02-01",
                    "expiresAt": "2026-02-02",
                }
            ],
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    assert await manager._resolve_profile_after_login("owner-1") == "corpA:userA"


@pytest.mark.asyncio
async def test_profile_after_login_is_none_when_ambiguous(monkeypatch):
    manager = DwsAuthManager(_settings())
    manager._profile_snapshots["owner-1"] = {"rows": []}

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "current": "corpA:userA",
            "rows": [
                {"profile": "corpA:userA", "corpId": "corpA", "userId": "userA"},
                {"profile": "corpB:userB", "corpId": "corpB", "userId": "userB"},
            ],
        }

    monkeypatch.setattr(module, "_list_profiles", _after)
    assert await manager._resolve_profile_after_login("owner-1") is None, "never guess"


@pytest.mark.asyncio
async def test_profile_after_login_without_a_snapshot_is_none(monkeypatch):
    manager = DwsAuthManager(_settings())

    async def _after(settings_arg):  # noqa: ANN001
        return {"current": "corpA:userA", "rows": []}

    monkeypatch.setattr(module, "_list_profiles", _after)
    assert await manager._resolve_profile_after_login("owner-1") is None


# --------------------------------------------------------------------------
# R-4: a mirror target must not be forced to carry a keyword
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mirror_target_sends_without_any_keyword(monkeypatch):
    from backend.app.platform.base import AccountContext
    from backend.app.platform.dingtalk import DingTalkAdapter

    user_id = "00000000000000000001"
    calls: list[list[str]] = []

    async def _resolve(settings_arg, uid):  # noqa: ANN001
        return f"dingTestCorp0000000000000000000000:{uid}"

    monkeypatch.setattr(
        "backend.app.platform.dingtalk.resolve_dws_profile", _resolve
    )

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        calls.append(argv)
        if "auth" in argv and "status" in argv:
            return _Proc(
                {
                    "success": True,
                    "authenticated": True,
                    "refresh_token_valid": True,
                    "corp_id": "dingTestCorp0000000000000000000000",
                    "user_id": user_id,
                }
            )
        return _Proc({"messageId": "dt-1"})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    account = AccountContext(
        platform="dingtalk",
        user_id="relay-1",
        platform_user_id=user_id,
        union_id="u1",
        display_name="测试",
    )
    # Mirror source + NO keyword: must send, and must not search contacts.
    result = await adapter.send_text_as_user(
        account,
        "DiPgXbkkCqu2qxeIrHFk6ISiPsV0ETXAXq9",
        "hi",
        source_raw={"mirror": True},
        keyword=None,
    )
    assert result.platform_msg_id == "dt-1"
    assert not any("search" in argv for argv in calls), "no contact search may run"
    send = next(argv for argv in calls if "+messages-send" in argv)
    assert (
        send[send.index("--open-dingtalk-id") + 1]
        == "DiPgXbkkCqu2qxeIrHFk6ISiPsV0ETXAXq9"
    )


@pytest.mark.asyncio
async def test_masked_keyword_only_rejects_when_resolution_is_needed(monkeypatch):
    from backend.app.platform.base import AccountContext
    from backend.app.platform.dingtalk import DingTalkAdapter

    user_id = "00000000000000000001"

    async def _resolve(settings_arg, uid):  # noqa: ANN001
        return f"dingTestCorp0000000000000000000000:{uid}"

    monkeypatch.setattr(
        "backend.app.platform.dingtalk.resolve_dws_profile", _resolve
    )

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            return _Proc(
                {
                    "success": True,
                    "authenticated": True,
                    "refresh_token_valid": True,
                    "corp_id": "dingTestCorp0000000000000000000000",
                    "user_id": user_id,
                }
            )
        return _Proc({"messageId": "dt-1"})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    account = AccountContext(
        platform="dingtalk",
        user_id="relay-1",
        platform_user_id=user_id,
        union_id="u1",
        display_name="测试",
    )
    # needs_resolve + masked keyword -> still rejected.
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(
            account,
            user_id,
            "hi",
            source_raw={"message_id": "m1"},
            keyword="137******02",
        )
    assert exc.value.code == "dingtalk_open_id_no_keyword"


# --------------------------------------------------------------------------
# R-5: the three "log in again" hints must agree
# --------------------------------------------------------------------------


def test_all_login_hints_carry_config_dir_and_profile():
    """The three "log in again" hints must agree, and must send a browser user
    to the QR panel first.

    A visitor reaching the public address cannot run a command on the server, so
    each hint leads with "扫码重新授权" and keeps the shell command only as the
    admin fallback. The fallback still has to carry DWS_CONFIG_DIR and --profile.
    """
    from backend.app.platform import dingtalk as platform_module
    from backend.app.services.platform_health import _dws_login_commands

    hint = platform_module.dws_login_hint("corp:user")
    constant = platform_module._DWS_NOT_LOGGED_IN
    one_liner, _env = _dws_login_commands(r"D:\relay-workspace\.dws", "dws")
    assert "DWS_CONFIG_DIR" in hint and "--profile corp:user" in hint
    assert "DWS_CONFIG_DIR" in constant and "--profile <corpId:userId>" in constant
    assert "DWS_CONFIG_DIR" in one_liner and "--profile <corpId:userId>" in one_liner
    # Every user-facing hint points at the QR panel before the command.
    for text in (hint, constant):
        assert "扫码重新授权" in text, text
        assert "平台配置" in text, text


# --------------------------------------------------------------------------
# R-6: shutdown must not leave an orphan dws auth login process
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_terminates_processes_and_cancels_drain_tasks():
    manager = DwsAuthManager(_settings())
    terminated: list[str] = []

    class _Proc2:
        returncode = None

        def terminate(self):
            terminated.append("terminate")

        async def wait(self):
            return 0

    flow = _flow(process=_Proc2())  # type: ignore[arg-type]
    manager._flows["owner-1"] = flow

    async def _forever():
        await asyncio.sleep(3600)

    task = asyncio.create_task(_forever())
    manager._drain_tasks.add(task)
    await manager.close()

    assert terminated == ["terminate"]
    assert task.cancelled() or task.done()
    assert manager._flows == {}


# --------------------------------------------------------------------------
# R-7: bounded bookkeeping
# --------------------------------------------------------------------------


def test_rate_limit_bookkeeping_drops_empty_owners():
    manager = DwsAuthManager(_settings())
    manager._start_times["stale-owner"] = [0.0]
    manager._check_rate("fresh-owner")
    assert "stale-owner" not in manager._start_times, "empty history must be dropped"
    assert "fresh-owner" in manager._start_times


@pytest.mark.asyncio
async def test_finished_flows_are_retired_but_still_readable(monkeypatch):
    manager = DwsAuthManager(_settings())

    class _Exited:
        returncode = 1
        stderr = None

    for index in range(FINISHED_FLOW_KEEP + 2):
        flow = _flow(flow_id=f"flow-{index}", process=_Exited())  # type: ignore[arg-type]
        manager._flows["owner-1"] = flow
        await manager.status("owner-1", f"flow-{index}")

    assert "owner-1" not in manager._flows, "finished flows leave the active map"
    kept = manager._finished.get("owner-1", [])
    assert len(kept) == FINISHED_FLOW_KEEP, "the history must be bounded"
    # The most recent one is still readable by the front-end.
    latest = await manager.status("owner-1", f"flow-{FINISHED_FLOW_KEEP + 1}")
    assert latest.state == STATE_FAILED


# --------------------------------------------------------------------------
# An abandoned flow (closed tab) must not block the next QR forever
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_reaps_an_expired_flow_instead_of_refusing(monkeypatch):
    manager = DwsAuthManager(_settings())
    terminated: list[str] = []

    class _StuckProc:
        returncode = None

        def terminate(self):
            terminated.append("terminate")

        async def wait(self):
            return 0

    stale = _flow(process=_StuckProc(), deadline=0.0)  # type: ignore[arg-type]
    stale.deadline = 1.0  # long past (monotonic clock is already > 1)
    manager._flows["owner-1"] = stale

    class _FakeProc:
        returncode = None
        stderr = None

    async def fake_exec(*args: Any, **kwargs: Any):
        return _FakeProc()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(module, "_list_profiles", _async_value({"rows": []}))
    monkeypatch.setattr(
        manager, "_read_device_url", _async_value("https://login.dingtalk.com/x?user_code=A-B")
    )

    flow = await manager.start("owner-1")

    assert terminated == ["terminate"], "the stale child must be killed"
    assert flow is not stale, "a new flow is created"
    assert flow.state == STATE_PENDING
    assert stale.state == "expired"


@pytest.mark.asyncio
async def test_start_still_refuses_a_live_flow(monkeypatch):
    manager = DwsAuthManager(_settings())
    live = _flow(process=None, deadline=1e18)  # type: ignore[arg-type]
    manager._flows["owner-1"] = live

    with pytest.raises(PlatformError) as exc:
        await manager.start("owner-1")
    assert exc.value.code == "dws_flow_already_running"


@pytest.mark.asyncio
async def test_start_reaps_a_successful_flow_the_browser_never_polled(monkeypatch):
    """Login succeeded while the tab was closed; the next start must not 409.

    The whole point: the exit-0 verdict is evaluated on the way into the next
    ``start()``, so the retired flow is marked success and a new QR is issued.
    """
    manager = DwsAuthManager(_settings())

    class _ExitedOk:
        returncode = 0
        stderr = None

    old = _flow(flow_id="old-flow", process=_ExitedOk(), deadline=1e18)  # type: ignore[arg-type]
    manager._flows["owner-1"] = old
    manager._profile_snapshots["owner-1"] = {"rows": []}

    async def _after(settings_arg):  # noqa: ANN001
        return {
            "rows": [
                {
                    "profile": "dingTestCorp0000000000000000000000:00000000000000000001",
                    "corpId": "dingTestCorp0000000000000000000000",
                    "userId": "00000000000000000001",
                }
            ]
        }

    monkeypatch.setattr(module, "_list_profiles", _after)

    class _Running:
        returncode = None
        stderr = None

    async def fake_exec(*args: Any, **kwargs: Any):
        return _Running()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        manager, "_read_device_url", _async_value("https://login.dingtalk.com/x?user_code=A-B")
    )

    fresh = await manager.start("owner-1")

    assert fresh is not old, "a fresh QR is issued instead of a 409"
    assert fresh.state == STATE_PENDING
    assert old.finished and old.state == STATE_SUCCESS
    assert old.profile == "dingTestCorp0000000000000000000000:00000000000000000001"
    assert old not in manager._flows.values()


@pytest.mark.asyncio
async def test_status_finalizes_an_exited_flow(monkeypatch):
    """A late poll of an exited flow still reports the right verdict."""
    manager = DwsAuthManager(_settings())
    flow = _flow(process=None)  # type: ignore[arg-type]

    class _ExitedBad:
        returncode = 2
        stderr = None

    flow.process = _ExitedBad()  # type: ignore[assignment]
    manager._flows["owner-1"] = flow

    result = await manager.status("owner-1", "flow-1")
    assert result.state == STATE_FAILED
    assert "退出码 2" in result.detail
    assert manager._flows == {}


# --------------------------------------------------------------------------
# R-8: the module docstring must match the implemented path
# --------------------------------------------------------------------------
def test_docstring_states_device_flow_only():
    import backend.app.services.dws_auth as m

    doc = m.__doc__ or ""
    assert "host-owned PAT mode is NOT implemented" in doc
    assert "device flow only" in doc


# --------------------------------------------------------------------------
# A non-zero exit must say WHY, not just the code
# --------------------------------------------------------------------------


def test_failure_detail_carries_the_dws_reason():
    """An exit code alone is undiagnosable.

    ``dws auth login`` exits non-zero for reasons the operator cannot guess from
    the number (denied on the phone, expired device code, refused scope, org
    policy). The stderr tail already collected by ``_drain`` carries the reason,
    so it has to reach the message.
    """
    detail = module._failure_detail(
        2, ["  ● [1] 轮询中... (5s) 等待用户授权...\n", "  error: access denied by org policy\n"]
    )
    assert "退出码 2" in detail
    assert "access denied by org policy" in detail, detail
    # The heartbeat carries no information and must not crowd out the reason.
    assert "轮询中" not in detail


def test_failure_detail_falls_back_when_there_is_no_reason():
    assert module._failure_detail(2, []) == "dws 授权失败（退出码 2），请重试。"
    # Only heartbeat lines -> still no reason to show.
    assert module._failure_detail(2, ["  ● [1] 轮询中...\n"]) == (
        "dws 授权失败（退出码 2），请重试。"
    )


def test_failure_detail_scrubs_credentials():
    """Contract SEC-1: dws prints the verification URL on stderr.

    That URL carries ``callerUmt`` and ``user_code``; a failure tail must not
    hand them to the browser.
    """
    detail = module._failure_detail(
        2,
        [
            "https://login.dingtalk.com/x?caller=dws&callerUmt=SECRET123&user_code=ABCD-EFGH\n",
            "  authCode: TOK456\n",
            "  access_token=AT789\n",
        ],
    )
    for secret in ("SECRET123", "ABCD-EFGH", "TOK456", "AT789"):
        assert secret not in detail, f"{secret} leaked into {detail!r}"
    assert "<redacted>" in detail


@pytest.mark.asyncio
async def test_nonzero_exit_reports_the_reason_through_status():
    """The wiring: a failed flow's ``detail`` must carry the dws reason."""
    manager = DwsAuthManager(_settings())

    class _Exited:
        returncode = 2
        stderr = None

    flow = _flow(flow_id="flow-fail", process=_Exited())  # type: ignore[arg-type]
    flow.stderr_buffer = ["  error: the organization has not enabled CLI access\n"]
    manager._flows["owner-1"] = flow

    result = await manager.status("owner-1", "flow-fail")
    assert result.state == STATE_FAILED
    assert "organization has not enabled CLI access" in result.detail, result.detail


# --------------------------------------------------------------------------
# The keychain switch must reach the login child process
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_passes_disable_keychain_to_the_child(monkeypatch):
    """``DINGTALK_DWS_DISABLE_KEYCHAIN`` has to reach ``dws auth login``.

    Without it dws writes the token to the OS keychain, a headless / sandboxed
    process gets "registry create/open failed: Access is denied", and the flow
    exits non-zero AFTER the phone already approved it. A server has no keychain
    at all, so file-DEK is the only workable backend there.
    """
    manager = DwsAuthManager(
        _settings(
            dingtalk_dws_config_dir=r"D:\cfg",
            dingtalk_dws_disable_keychain=True,
        )
    )
    captured: dict[str, Any] = {}

    class _FakeProc:
        returncode = None
        stderr = None

    async def fake_exec(*args: Any, **kwargs: Any):
        captured["argv"] = list(args)
        captured["env"] = dict(kwargs.get("env") or {})
        return _FakeProc()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(module, "_list_profiles", _async_value({"rows": []}))
    monkeypatch.setattr(
        manager, "_read_device_url", _async_value("https://login.dingtalk.com/x?user_code=A-B")
    )

    await manager.start("owner-1")

    env = captured["env"]
    assert env.get("DWS_CONFIG_DIR") == r"D:\cfg"
    assert env.get("DWS_DISABLE_KEYCHAIN") == "1", env.get("DWS_DISABLE_KEYCHAIN")


@pytest.mark.asyncio
async def test_start_leaves_keychain_alone_when_the_switch_is_off(monkeypatch):
    """The switch is opt-in: with it off, the CLI keeps its own default."""
    manager = DwsAuthManager(_settings(dingtalk_dws_disable_keychain=False))
    captured: dict[str, Any] = {}

    class _FakeProc:
        returncode = None
        stderr = None

    async def fake_exec(*args: Any, **kwargs: Any):
        captured["env"] = dict(kwargs.get("env") or {})
        return _FakeProc()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(module, "_list_profiles", _async_value({"rows": []}))
    monkeypatch.setattr(
        manager, "_read_device_url", _async_value("https://login.dingtalk.com/x?user_code=A-B")
    )

    await manager.start("owner-1")

    assert "DWS_DISABLE_KEYCHAIN" not in captured["env"]
