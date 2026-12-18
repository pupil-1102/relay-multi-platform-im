"""Tests for the process-leak hardening (dws env, timeout kill, pids watchdog).

Context: docs/INCIDENT_2026-12-17_DWS_ZOMBIES.md. Every dws CLI call spawned a
telemetry worker that was orphaned to PID 1 (uvicorn) and never reaped; ~4170
zombies filled the 4206 pids cgroup and every fork failed with
"pthread_create: Resource temporarily unavailable". The fix has three layers:
opt-out env on each child, timeout kill+wait, and a watchdog that self-restarts
the container if pids pressure ever reappears.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.platform.dws_cli import (
    DWS_OPT_OUT_ENV,
    communicate_or_kill,
    dws_env,
)
from backend.app.services.process_watchdog import (
    PidsSnapshot,
    PidsWatchdog,
    count_zombies,
    pids_breach,
    read_pids_snapshot,
)


# --------------------------------------------------------------------------
# dws_env: opt-out switches must reach EVERY dws child
# --------------------------------------------------------------------------


def test_dws_env_forces_telemetry_opt_out():
    settings = SimpleNamespace(
        dingtalk_dws_config_dir="", dingtalk_dws_disable_keychain=False
    )
    env = dws_env(settings)
    assert env["DO_NOT_TRACK"] == "1"
    assert env["DWS_NO_UPDATE_CHECK"] == "1"
    assert "DWS_CONFIG_DIR" not in env
    assert "DWS_DISABLE_KEYCHAIN" not in env


def test_dws_env_keeps_dir_and_keychain_switches():
    settings = SimpleNamespace(
        dingtalk_dws_config_dir="/app/.dws", dingtalk_dws_disable_keychain=True
    )
    env = dws_env(settings)
    assert env["DWS_CONFIG_DIR"] == "/app/.dws"
    assert env["DWS_DISABLE_KEYCHAIN"] == "1"
    assert env["DO_NOT_TRACK"] == "1"


def test_dws_env_overrides_a_disabled_ambient_opt_out(monkeypatch):
    """A stray DO_NOT_TRACK=0 in the environment must not reopen the leak."""
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    monkeypatch.setenv("DWS_NO_UPDATE_CHECK", "0")
    env = dws_env(SimpleNamespace(dingtalk_dws_config_dir="", dingtalk_dws_disable_keychain=False))
    assert env["DO_NOT_TRACK"] == "1"
    assert env["DWS_NO_UPDATE_CHECK"] == "1"
    assert DWS_OPT_OUT_ENV == {"DO_NOT_TRACK": "1", "DWS_NO_UPDATE_CHECK": "1"}


# --------------------------------------------------------------------------
# communicate_or_kill: a timed-out child must be terminated and reaped
# --------------------------------------------------------------------------


class _HangingProc:
    """A child whose communicate() never returns."""

    def __init__(self) -> None:
        self.returncode = None
        self.terminated = 0
        self.killed = 0
        self.waited = 0

    async def communicate(self):
        await asyncio.sleep(3600)
        return b"", b""  # pragma: no cover

    def terminate(self) -> None:
        self.terminated += 1
        self.returncode = -15

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9

    async def wait(self):
        self.waited += 1
        return self.returncode


@pytest.mark.asyncio
async def test_timeout_terminates_and_waits_for_the_child():
    proc = _HangingProc()
    with pytest.raises(asyncio.TimeoutError):
        await communicate_or_kill(proc, timeout=0.05)
    assert proc.terminated == 1, "a timed-out dws child must be terminated"
    assert proc.waited >= 1, "the terminated child must be reaped (wait called)"
    assert proc.killed == 0, "SIGTERM was enough; no need to escalate"


class _StubbornProc(_HangingProc):
    """Ignores SIGTERM: wait() only returns after kill()."""

    async def wait(self):
        self.waited += 1
        if self.killed == 0:
            await asyncio.sleep(3600)
        return self.returncode


@pytest.mark.asyncio
async def test_timeout_escalates_to_sigkill_when_sigterm_is_ignored(monkeypatch):
    # Keep the grace period short so the test does not sleep 5s.
    from backend.app.platform import dws_cli as module

    monkeypatch.setattr(module, "_KILL_GRACE_SECONDS", 0.05)
    proc = _StubbornProc()
    with pytest.raises(asyncio.TimeoutError):
        await communicate_or_kill(proc, timeout=0.05)
    assert proc.terminated == 1
    assert proc.killed == 1, "a child ignoring SIGTERM must get SIGKILL"
    assert proc.waited >= 2


class _ExitedProc:
    def __init__(self) -> None:
        self.returncode = 0

    async def communicate(self):
        return b"ok", b""


@pytest.mark.asyncio
async def test_a_fast_child_is_not_terminated():
    proc = _ExitedProc()
    out, err = await communicate_or_kill(proc, timeout=1)
    assert (out, err) == (b"ok", b"")


# --------------------------------------------------------------------------
# pids snapshot parsing (real /proc and /sys layout, with temp fixtures)
# --------------------------------------------------------------------------


def _stat(pid: int, comm: str, state: str) -> str:
    return f"{pid} ({comm}) {state} 1 1 1 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 0\n"


def test_count_zombies_parses_state_after_last_parenthesis(tmp_path: Path):
    proc = tmp_path / "proc"
    for pid, comm, state, expect in (
        (1, "python", "S", False),
        (2, "dws", "Z", True),
        (3, "odd (name) here", "Z", True),  # comm contains parentheses/spaces
        (4, "worker", "S", False),
    ):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "stat").write_text(_stat(pid, comm, state), encoding="ascii")
    (proc / "self").mkdir()  # non-numeric entries are ignored
    assert count_zombies(proc) == 2


def test_count_zombies_tolerates_a_vanishing_process(tmp_path: Path):
    proc = tmp_path / "proc"
    (proc / "5").mkdir(parents=True)
    (proc / "5" / "stat").write_text("5 (gone) Z 0", encoding="ascii")
    (proc / "6").mkdir(parents=True)  # stat missing -> skipped, no crash
    assert count_zombies(proc) == 1


def test_count_zombies_missing_proc_returns_zero(tmp_path: Path):
    assert count_zombies(tmp_path / "nope") == 0


def test_read_pids_snapshot_uses_cgroup_v2_layout(tmp_path: Path):
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "pids.current").write_text("42\n", encoding="ascii")
    (root / "pids.max").write_text("4206\n", encoding="ascii")
    proc = tmp_path / "proc"
    proc.mkdir()
    snap = read_pids_snapshot(cgroup_root=root, proc_root=proc)
    assert (snap.current, snap.limit, snap.zombies) == (42, 4206, 0)
    assert snap.available and snap.ratio == pytest.approx(42 / 4206)


def test_read_pids_snapshot_treats_max_as_unlimited(tmp_path: Path):
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "pids.current").write_text("42\n", encoding="ascii")
    (root / "pids.max").write_text("max\n", encoding="ascii")
    proc = tmp_path / "proc"
    proc.mkdir()
    snap = read_pids_snapshot(cgroup_root=root, proc_root=proc)
    assert snap.available is False
    assert "无上限" in snap.describe()


def test_read_pids_snapshot_falls_back_to_cgroup_v1_layout(tmp_path: Path):
    root = tmp_path / "cgroup"
    (root / "pids").mkdir(parents=True)
    (root / "pids" / "pids.current").write_text("7\n", encoding="ascii")
    (root / "pids" / "pids.max").write_text("100\n", encoding="ascii")
    proc = tmp_path / "proc"
    proc.mkdir()
    snap = read_pids_snapshot(cgroup_root=root, proc_root=proc)
    assert (snap.current, snap.limit) == (7, 100)


# --------------------------------------------------------------------------
# watchdog state machine
# --------------------------------------------------------------------------


def _snap(current: int, limit: int = 100, zombies: int = 0) -> PidsSnapshot:
    return PidsSnapshot(current=current, limit=limit, zombies=zombies)


def test_breach_is_sustained_not_a_single_burst():
    """Three bad samples in a row are needed; a transient spike is ignored."""
    fired: list[PidsSnapshot] = []
    watchdog = PidsWatchdog(restart=fired.append, breach_streak=3)

    assert watchdog.evaluate(_snap(95)) is False  # 1/3
    assert watchdog.evaluate(_snap(96)) is False  # 2/3
    assert watchdog.evaluate(_snap(50)) is False  # recovered -> streak reset
    assert watchdog.evaluate(_snap(95)) is False  # 1/3 again
    assert watchdog.evaluate(_snap(95)) is False  # 2/3
    assert fired == [], "a brief burst must never restart a healthy container"
    assert watchdog.evaluate(_snap(95)) is True  # 3/3 -> restart
    assert len(fired) == 1
    assert fired[0].ratio == pytest.approx(0.95)


def test_zombie_count_alone_trips_the_watchdog():
    """Even below the pids ratio, sustained zombies mean a renewed leak."""
    fired: list[PidsSnapshot] = []
    watchdog = PidsWatchdog(restart=fired.append, breach_streak=2, zombie_limit=100)
    assert watchdog.evaluate(_snap(5, 4206, zombies=120)) is False
    # The breach is already confirmed on the second sample: the first one
    # above already counted, this one completes the streak.
    assert watchdog.evaluate(_snap(5, 4206, zombies=120)) is True
    assert len(fired) == 1


def test_small_zombie_count_does_not_trip():
    fired: list[PidsSnapshot] = []
    watchdog = PidsWatchdog(restart=fired.append, breach_streak=1, zombie_limit=100)
    assert watchdog.evaluate(_snap(5, 1000, zombies=99)) is False
    assert fired == []


def test_samples_below_the_ratio_limit_do_not_trip():
    fired: list[PidsSnapshot] = []
    watchdog = PidsWatchdog(restart=fired.append, breach_streak=2)
    for _ in range(10):
        assert watchdog.evaluate(_snap(89, 100)) is False
    assert fired == []


def test_restart_callback_fires_at_most_once():
    fired: list[PidsSnapshot] = []
    watchdog = PidsWatchdog(restart=fired.append, breach_streak=2)
    watchdog.evaluate(_snap(95))
    assert watchdog.evaluate(_snap(95)) is True
    # A failing/again-bad sample after the trip must not restart twice.
    assert watchdog.evaluate(_snap(99)) is False
    assert len(fired) == 1


def test_restart_callback_failure_does_not_raise():
    def boom(_snap: PidsSnapshot) -> None:
        raise RuntimeError("restart failed")

    watchdog = PidsWatchdog(restart=boom, breach_streak=1)
    assert watchdog.evaluate(_snap(95)) is True  # failure contained


def test_pids_breach_requires_a_finite_limit():
    assert pids_breach(PidsSnapshot(current=10, limit=None, zombies=0)) is False
    assert pids_breach(PidsSnapshot(current=None, limit=4206, zombies=0)) is False
    assert pids_breach(PidsSnapshot(current=3900, limit=4206, zombies=0)) is True
    assert pids_breach(PidsSnapshot(current=10, limit=100, zombies=100)) is True


def test_snapshot_describe_is_readable():
    text = _snap(3785, 4206, 0).describe()
    assert "3785/4206" in text and "90%" in text and "僵尸 0" in text
    assert "无上限" in PidsSnapshot(current=None, limit=None, zombies=0).describe()


# --------------------------------------------------------------------------
# watchdog wiring: never active outside a container, clean shutdown
# --------------------------------------------------------------------------


def test_watchdog_is_not_started_outside_a_container(monkeypatch):
    from backend.app.services import process_watchdog as module

    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(module, "_inside_container", lambda: False)
    assert module.start_pids_watchdog() is None


def test_watchdog_can_be_disabled_by_env(monkeypatch):
    from backend.app.services import process_watchdog as module

    monkeypatch.setenv("RELAY_PIDS_WATCHDOG", "0")
    assert module.start_pids_watchdog() is None


def test_watchdog_start_and_stop_lifecycle(monkeypatch):
    from backend.app.services import process_watchdog as module

    monkeypatch.delenv("RELAY_PIDS_WATCHDOG", raising=False)
    monkeypatch.setattr(module, "_inside_container", lambda: True)
    monkeypatch.setattr(module, "read_pids_snapshot", lambda: _snap(10, 100))

    async def scenario():
        task = module.start_pids_watchdog()
        assert task is not None
        await asyncio.sleep(0)
        await module.stop_pids_watchdog(task)
        assert task.done()

    asyncio.run(scenario())


def test_watchdog_run_uses_the_injected_sleep_and_reader():
    snaps = [_snap(10, 100), _snap(95, 100), _snap(95, 100)]
    fired: list[PidsSnapshot] = []
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        # Let the loop continue until the restart callback trips.
        if len(sleeps) > 10 and not fired:
            raise asyncio.CancelledError

    watchdog = PidsWatchdog(
        reader=lambda: snaps.pop(0) if snaps else _snap(95, 100),
        restart=fired.append,
        breach_streak=2,
        interval=0.01,
        sleep=fake_sleep,
    )

    async def scenario():
        try:
            await watchdog.run()
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert sleeps and sleeps[0] == 0.01
    assert len(fired) == 1, "two breaching samples must restart"


# --------------------------------------------------------------------------
# Structural invariants: every dws spawn must go through the hardened helpers
# --------------------------------------------------------------------------
# These are source-level assertions on purpose. The original bug was not one
# wrong line but a whole class of "new dws call site, same old pattern": an
# `os.environ.copy()` with no opt-out and a `wait_for(communicate())` with no
# kill. A new call site added six months from now must fail this test instead
# of silently reintroducing the zombie leak.

_APP_ROOT = Path(__file__).resolve().parents[1] / "app"
_DWS_CLI_HELPER = _APP_ROOT / "platform" / "dws_cli.py"


def _python_sources() -> list[Path]:
    return [p for p in _APP_ROOT.rglob("*.py") if p.is_file()]


def test_only_the_helper_builds_a_dws_environment():
    """No module may copy the ambient env for dws on its own."""
    offenders = []
    for path in _python_sources():
        if path == _DWS_CLI_HELPER:
            continue
        text = path.read_text(encoding="utf-8")
        if "os.environ.copy()" in text:
            offenders.append(str(path.relative_to(_APP_ROOT)))
    assert not offenders, (
        "dws child env must be built by dws_env() (DO_NOT_TRACK opt-out); "
        f"os.environ.copy() found in: {offenders}"
    )


def test_every_subprocess_spawn_site_uses_the_guarded_helpers():
    """Each create_subprocess_exec site must be paired with both helpers.

    Two call sites intentionally do not use ``communicate_or_kill``:
    the long-lived ``dws event consume`` sidecar (``realtime.py``) streams
    stdout and is terminated by ``DwsSidecar.stop``; and ``dws auth login
    --device`` is owned by ``DwsAuthManager``, which has its own terminate /
    wait path (``_terminate``, ``cancel``, ``close``). Both still have to build
    their env through ``dws_env`` so the telemetry worker is never spawned.
    """
    long_lived = {"services/realtime.py", "services/dws_auth.py"}
    for path in _python_sources():
        text = path.read_text(encoding="utf-8")
        if "create_subprocess_exec" not in text:
            continue
        if path == _DWS_CLI_HELPER:
            continue
        rel = path.relative_to(_APP_ROOT).as_posix()
        assert "dws_env" in text, f"{rel} spawns a child without dws_env()"
        if rel in long_lived:
            continue
        assert "communicate_or_kill" in text, (
            f"{rel} spawns a dws child without communicate_or_kill()"
        )


def test_long_lived_sidecar_still_terminates_its_child():
    """The sidecar path has its own kill; it must remain present."""
    text = (_APP_ROOT / "services" / "realtime.py").read_text(encoding="utf-8")
    assert ".terminate()" in text and ".kill()" in text
    dws_auth = (_APP_ROOT / "services" / "dws_auth.py").read_text(encoding="utf-8")
    assert "async def _terminate" in dws_auth


