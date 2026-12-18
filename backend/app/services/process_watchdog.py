"""Container pids cgroup watchdog — the last line of defence against a leak.

Background (see docs/INCIDENT_2026-12-17_DWS_ZOMBIES.md): every ``dws`` call
used to leave a zombie telemetry worker. Zombies count against the container
pids cgroup; after ~13h the 4206 limit was full and every fork failed with
``pthread_create: Resource temporarily unavailable``, which broke the dws QR
flow. The direct fix is ``DO_NOT_TRACK=1`` on every dws child plus an init
reaper. This watchdog makes the failure mode "self-heal" instead of "dead
container" should a *different* leak ever reappear:

* it samples the container's pids usage and zombie count every 10s;
* a sustained breach (≥90% of ``pids.max`` or ≥100 zombies for 3 samples)
  is logged at error level with the exact numbers and then the process exits
  with status 1 so Docker's ``restart: unless-stopped`` brings up a clean
  container (fresh pid namespace, zero zombies);
* it does nothing at all outside a container (a dev / CI process must never
  kill itself), and nothing when the cgroup has no finite limit.

Why exit instead of trying to reap: Relay (PID 1 in a non-init container)
cannot ``wait()`` for reparented grandchildren, and a zombie cannot be killed
— only its parent can reap it. A restart is the only reliable recovery.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Sample cadence. Frequent enough to act before the limit is hit, cheap
#: enough to be invisible (two small file reads + one /proc scan).
DEFAULT_INTERVAL_SECONDS = 10.0
#: Consecutive breaching samples required before acting (~30s) so a transient
#: burst of legitimate subprocesses never restarts a healthy container.
DEFAULT_BREACH_STREAK = 3
#: Restart when tasks use this share of pids.max.
PIDS_RATIO_LIMIT = 0.90
#: Restart when zombies alone reach this count. Healthy containers have 0
#: (init reaps them); any sustained number here means a renewed leak.
ZOMBIE_RESTART_LIMIT = 100
#: cgroup v2 (Docker's default) and cgroup v1 layouts.
_CGROUP_LAYOUTS = (
    ("pids.current", "pids.max"),
    ("pids/pids.current", "pids/pids.max"),
)
#: Files/Docker/Podman/k8s create inside a container.
_CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")


@dataclass(frozen=True)
class PidsSnapshot:
    """One reading of the container's pid budget and zombie count."""

    current: int | None
    limit: int | None
    zombies: int

    @property
    def available(self) -> bool:
        return self.current is not None and self.limit is not None and self.limit > 0

    @property
    def ratio(self) -> float:
        if not self.available:
            return 0.0
        assert self.current is not None and self.limit is not None
        return self.current / self.limit

    def describe(self) -> str:
        if not self.available:
            return f"pids 当前 {self.current}，无上限；僵尸 {self.zombies}"
        return (
            f"pids {self.current}/{self.limit} ({self.ratio:.0%})，僵尸 {self.zombies} 个"
        )


def _read_int(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="ascii", errors="ignore").strip()
    except OSError:
        return None
    if not text or text == "max":
        return None
    try:
        return int(text)
    except ValueError:
        return None


def read_pids_snapshot(
    *,
    cgroup_root: str | os.PathLike[str] = "/sys/fs/cgroup",
    proc_root: str | os.PathLike[str] = "/proc",
) -> PidsSnapshot:
    """Read ``pids.current`` / ``pids.max`` and count zombie processes."""
    root = Path(cgroup_root)
    current: int | None = None
    limit: int | None = None
    for current_rel, max_rel in _CGROUP_LAYOUTS:
        current = _read_int(root / current_rel)
        limit = _read_int(root / max_rel)
        if current is not None:
            break
    return PidsSnapshot(current=current, limit=limit, zombies=count_zombies(proc_root))


def count_zombies(proc_root: str | os.PathLike[str] = "/proc") -> int:
    """Count processes in state Z by scanning ``/proc/<pid>/stat``.

    The comm field is parenthesised and may contain spaces *and* parentheses,
    so the state is the character after the LAST ``)``, never a split-by-space
    column. ``/proc/<pid>/stat`` is world-readable inside the container; a
    process that exits mid-scan simply drops out (OSError, skipped).
    """
    root = os.fspath(proc_root)
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    zombies = 0
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(root, name, "stat"), "rb") as handle:
                data = handle.read(4096)
        except OSError:
            continue
        close = data.rfind(b")")
        if close == -1:
            continue
        # After ")" comes " <state> ..." — state is the first non-space byte.
        rest = data[close + 1 :].lstrip()
        if rest[:1] == b"Z":
            zombies += 1
    return zombies


def pids_breach(
    snapshot: PidsSnapshot,
    *,
    ratio_limit: float = PIDS_RATIO_LIMIT,
    zombie_limit: int = ZOMBIE_RESTART_LIMIT,
) -> bool:
    """True when this single sample is dangerous enough to count toward restart."""
    if snapshot.zombies >= zombie_limit:
        return True
    return snapshot.available and snapshot.ratio >= ratio_limit


def _inside_container(marker_paths: tuple[str, ...] = _CONTAINER_MARKERS) -> bool:
    """True in Docker / Podman / Kubernetes; False for dev and CI processes."""
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        return True
    return any(os.path.exists(path) for path in marker_paths)


def emergency_restart(snapshot: PidsSnapshot) -> None:
    """Exit hard so the container runtime restarts us with a clean pid space.

    A zombie can only be reaped by its parent, and here that parent is PID 1
    (which cannot wait for reparented grandchildren when no init runs). Killing
    the process tree via exit is therefore the only recovery that is guaranteed
    to release the pids budget.
    """
    logger.error(
        "pids/zombie watchdog tripped (%s) — restarting the container to release "
        "the pid budget",
        snapshot.describe(),
    )
    logging.shutdown()
    os._exit(1)


class PidsWatchdog:
    """State machine: sample → require sustained breach → restart once."""

    def __init__(
        self,
        *,
        reader: Callable[[], PidsSnapshot] = read_pids_snapshot,
        restart: Callable[[PidsSnapshot], Any] = emergency_restart,
        interval: float = DEFAULT_INTERVAL_SECONDS,
        breach_streak: int = DEFAULT_BREACH_STREAK,
        ratio_limit: float = PIDS_RATIO_LIMIT,
        zombie_limit: int = ZOMBIE_RESTART_LIMIT,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.reader = reader
        self.restart = restart
        self.interval = interval
        self.breach_streak = max(1, int(breach_streak))
        self.ratio_limit = ratio_limit
        self.zombie_limit = zombie_limit
        self._sleep = sleep
        self._streak = 0
        self._tripped = False
        self._warned = False

    def evaluate(self, snapshot: PidsSnapshot) -> bool:
        """Process one sample; return True when the restart callback fired."""
        if self._tripped:
            return False
        if not pids_breach(
            snapshot,
            ratio_limit=self.ratio_limit,
            zombie_limit=self.zombie_limit,
        ):
            if self._warned:
                logger.info(
                    "pids usage back to normal after the breach alert (%s)",
                    snapshot.describe(),
                )
            self._streak = 0
            self._warned = False
            return False
        self._streak += 1
        if not self._warned or self._streak == self.breach_streak:
            logger.warning(
                "container pids pressure: %s (sample %s/%s before self-restart)",
                snapshot.describe(),
                self._streak,
                self.breach_streak,
            )
            self._warned = True
        if self._streak < self.breach_streak:
            return False
        self._tripped = True
        try:
            self.restart(snapshot)
        except Exception:  # noqa: BLE001 - the watchdog itself must not crash
            logger.exception("pids watchdog restart callback failed")
        return True

    async def run(self) -> None:
        while not self._tripped:
            await self._sleep(self.interval)
            try:
                snapshot = self.reader()
            except Exception:  # noqa: BLE001 - keep watching after a bad read
                logger.debug("pids watchdog sample failed", exc_info=True)
                continue
            self.evaluate(snapshot)


def _ensure_visible_logging() -> logging.Logger:
    """Give this module its own handler so its messages actually reach stderr.

    uvicorn only configures the ``uvicorn.*`` loggers; the root logger stays at
    WARNING with no handler, so the app's own INFO lines (including the
    watchdog's "started" line) were silently dropped. The watchdog is an
    operational safety net — its start, pressure and restart lines must be
    visible in ``docker logs``. Keeping a dedicated, non-propagating handler
    here avoids changing the global logging configuration for everything else.
    """
    log = logging.getLogger(__name__)
    if not log.handlers:
        log.setLevel(logging.INFO)
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.propagate = False
    return log


def start_pids_watchdog() -> asyncio.Task[None] | None:
    """Start the watchdog when running inside a container with a pid limit."""
    if os.environ.get("RELAY_PIDS_WATCHDOG", "1").lower() in {"0", "false", "no", "off"}:
        return None
    if not _inside_container():
        return None
    try:
        snapshot = read_pids_snapshot()
    except Exception:  # noqa: BLE001 - a missing cgroup must not break boot
        logger.debug("pids watchdog: cgroup unreadable", exc_info=True)
        return None
    if not snapshot.available:
        return None
    _ensure_visible_logging()
    watchdog = PidsWatchdog()
    logger.info(
        "pids watchdog started (%s, interval %.0fs, restart at %.0f%% / %s zombies)",
        snapshot.describe(),
        watchdog.interval,
        watchdog.ratio_limit * 100,
        watchdog.zombie_limit,
    )
    return asyncio.create_task(watchdog.run(), name="pids-watchdog")


async def stop_pids_watchdog(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


__all__ = [
    "DEFAULT_BREACH_STREAK",
    "PIDS_RATIO_LIMIT",
    "ZOMBIE_RESTART_LIMIT",
    "PidsSnapshot",
    "PidsWatchdog",
    "count_zombies",
    "emergency_restart",
    "pids_breach",
    "read_pids_snapshot",
    "start_pids_watchdog",
    "stop_pids_watchdog",
]
