"""Shared plumbing for every ``dws`` CLI subprocess Relay starts.

Centralising this is not cosmetic — it prevents a whole class of process leaks:

* ``dws_env()`` puts the two opt-out switches (``DO_NOT_TRACK=1``,
  ``DWS_NO_UPDATE_CHECK=1``) into every child. ``dws`` is a Go CLI that spawns
  a short-lived telemetry worker (``--_dws-telemetry-worker=1``) on each call;
  when the CLI exits that worker is orphaned and reparented to PID 1. Without
  an init process (and in the Docker image PID 1 was uvicorn), each call left a
  zombie. Zombies count against the container pids cgroup: ~4k ``dws`` calls
  filled the default 4206 limit and every later fork failed with
  ``pthread_create: Resource temporarily unavailable`` — which surfaced as the
  dws QR panel failing with "未能从 dws 设备流输出中解析出授权链接".
  ``DO_NOT_TRACK`` stops the worker from being spawned at all (verified on the
  live image: 5 calls -> 5 zombies before, 0 after).

* ``communicate_or_kill()`` guarantees a timed-out child is terminated and
  waited for, instead of being abandoned (``wait_for(proc.communicate())``
  leaves the process running on timeout). ``init: true`` in docker-compose and
  the tini entrypoint in the image reap anything that still slips through.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

#: Env vars that opt dws out of side processes. Both are strings found in the
#: dws binary (``DO_NOT_TRACK``, ``DWS_NO_UPDATE_CHECK``). ``DO_NOT_TRACK`` is
#: the one that was measured to stop the telemetry worker.
DWS_OPT_OUT_ENV: dict[str, str] = {
    "DO_NOT_TRACK": "1",
    "DWS_NO_UPDATE_CHECK": "1",
}

#: Grace period between SIGTERM and SIGKILL for a runaway dws child.
_KILL_GRACE_SECONDS = 5.0


def dws_env(settings: Any) -> dict[str, str]:
    """Subprocess environment for one dws invocation.

    ``DWS_CONFIG_DIR`` and the conditional ``DWS_DISABLE_KEYCHAIN`` keep their
    previous per-call semantics exactly; the opt-out vars are always present.
    """
    env = os.environ.copy()
    config_dir = getattr(settings, "dingtalk_dws_config_dir", None)
    if config_dir:
        env["DWS_CONFIG_DIR"] = str(config_dir)
    if getattr(settings, "dingtalk_dws_disable_keychain", False):
        # A headless container has no OS keychain: without this dws fails after
        # the phone already approved the login. Conditional on purpose — local
        # runs may use the keychain, and a test asserts the var is absent when
        # the switch is off.
        env["DWS_DISABLE_KEYCHAIN"] = "1"
    env.update(DWS_OPT_OUT_ENV)
    return env


async def _terminate(process: asyncio.subprocess.Process) -> None:
    """Terminate + reap one child without raising."""
    try:
        if process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=_KILL_GRACE_SECONDS)
        except asyncio.TimeoutError:
            process.kill()
            try:
                await asyncio.wait_for(process.wait(), timeout=_KILL_GRACE_SECONDS)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                logger.warning("dws child did not exit after SIGKILL")
    except ProcessLookupError:
        # Already gone between the returncode check and terminate().
        return
    except Exception:  # noqa: BLE001 - cleanup must never mask the real error
        logger.debug("failed to terminate a dws child", exc_info=True)


async def communicate_or_kill(
    process: asyncio.subprocess.Process, *, timeout: float
) -> tuple[bytes, bytes]:
    """``process.communicate()`` with a timeout that also cleans up the child.

    On timeout (or cancellation) the child is terminated and waited for before
    the exception propagates. The plain ``wait_for(proc.communicate(), ...)``
    that used to be here abandoned a hung dws process: it kept running, and
    every new call spawned yet another one.
    """
    try:
        return await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _terminate(process)
        raise
    except asyncio.CancelledError:
        await _terminate(process)
        raise


__all__ = ["DWS_OPT_OUT_ENV", "communicate_or_kill", "dws_env"]
