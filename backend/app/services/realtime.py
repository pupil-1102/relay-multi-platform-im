from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from ..config import Settings
from ..db import Database
from ..models import PlatformAccount, Task, TaskLink, User
from ..platform.base import PlatformError
from ..platform.dingtalk import resolve_dws_profile
from ..platform.dws_cli import dws_env
from ..platform.registry import AdapterRegistry
from .accounts import context_for_user
from .events import EventBus
from .feishu_mirror import FeishuUserMirror
from .tokens import ensure_fresh_account
from .dingtalk_mirror import DingTalkDwsMirror
from .wecom_mirror import WeComPersonalMirror
from .wecom_mcp_mirror import WeComMcpMirror
from .ingest import TaskEventData, ingest_task_event
from .resilience import platform_gate
from .sync import from_platform_status

logger = logging.getLogger(__name__)

#: Repeated identical failures are logged at most once per this window
#: (5 minutes). First occurrence and every status change always log.
_REPEAT_LOG_SECONDS = 300.0


class _LogGate:
    """Rate-limit identical repeated error lines without losing the first one.

    A per-owner dws connection that fails the same way on every retry (no
    binding, a dead profile, the connection cap) used to emit a full traceback
    every few seconds per owner, drowning the one line that mattered. This gate
    logs the first occurrence and any change of signature immediately, then
    suppresses an unchanged signature for ``ttl`` seconds. It does not touch
    the retry/backoff loop around the log call.
    """

    def __init__(self, ttl: float = _REPEAT_LOG_SECONDS) -> None:
        self.ttl = ttl
        self._last: tuple[str, float] | None = None

    def allow(self, signature: str, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        if self._last is None:
            self._last = (signature, current)
            return True
        previous, logged_at = self._last
        if signature != previous or (current - logged_at) >= self.ttl:
            self._last = (signature, current)
            return True
        return False

    def reset(self) -> None:
        """Forget the last failure so the next occurrence logs again."""
        self._last = None


def _status_from_stage(stage: Any) -> str:
    try:
        value = int(stage)
    except (TypeError, ValueError):
        return "open"
    if value == 1:
        return "in_progress"
    if value in (2, 3):
        return "done"
    return "open"


class DwsSidecar:
    """Runs the official ``dws`` CLI as a per-user personal Stream consumer.

    The CLI is intentionally treated as an external adapter: it owns the login
    state and the long connection, while Relay only consumes its NDJSON events.
    """

    def __init__(self, settings: Settings, db: Database, adapters: AdapterRegistry, bus: EventBus) -> None:
        self.settings = settings
        self.db = db
        self.adapters = adapters
        self.bus = bus
        self._process: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._owner_id: str | None = None
        self._cooldown_until = 0.0
        self._last_error = ""
        # Repeated identical failures are logged once per 5 minutes (first
        # occurrence and every status change always log). Never affects the
        # retry/backoff loop around it.
        self._error_log = _LogGate()
        self.status: dict[str, Any] = {"state": "stopped", "detail": "", "events": 0}

    async def start(self, owner_id: str) -> None:
        if not self.settings.dingtalk_dws_enabled:
            self.status = {"state": "disabled", "detail": "DINGTALK_DWS_ENABLED=false", "events": 0}
            return
        self._owner_id = owner_id
        self._running = True
        self._task = asyncio.create_task(self._run_forever(), name="dingtalk-dws")

    async def stop(self) -> None:
        self._running = False
        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._process.kill()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self.status = {**self.status, "state": "stopped"}

    async def _command(self) -> list[str]:
        """Build the ``dws event consume`` argv for this connection.

        The connection consumes *this owner's* todo events, so it must carry
        that owner's full profile; without it dws subscribes as
        ``currentProfile`` and another user's events land in this owner's
        inbox. A profile that cannot be resolved fails the connection loudly
        instead of falling back to an unscoped one.
        """
        args = [
            self.settings.dingtalk_dws_command,
            "event",
            "consume",
            "user_todo_task_create",
            "user_todo_task_update",
            "user_todo_task_delete",
            "--role-types",
            self.settings.dingtalk_dws_role_types,
            "--flatten",
            "--format",
            "ndjson",
        ]
        command = shlex.split(" ".join(args), posix=False) if " " in self.settings.dingtalk_dws_command else args
        assert self._owner_id is not None
        async with self.db.session() as session:
            account = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.user_id == self._owner_id,
                    PlatformAccount.platform == "dingtalk",
                )
            )
        if account is None:
            raise PlatformError(
                "该账号未绑定钉钉身份，无法订阅个人待办事件。",
                code="dingtalk_dws_profile_missing_user",
            )
        profile = await resolve_dws_profile(
            self.settings, str(account.platform_user_id or "")
        )
        return [*command, "--profile", profile]

    async def _run_forever(self) -> None:
        backoff = 3
        while self._running:
            try:
                # ``_command`` is a coroutine: it resolves this owner's profile
                # from the database. Without ``await`` ``command`` is a
                # coroutine object, ``" ".join(command)`` raises TypeError and
                # the connection never starts — the ``--profile`` it adds would
                # never reach dws.
                command = await self._command()
                self.status = {"state": "starting", "detail": " ".join(command), "events": self.status.get("events", 0)}
                env = dws_env(self.settings)
                self._process = await asyncio.create_subprocess_exec(
                    *command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                self.status = {
                    "state": "running",
                    "detail": "dws 长连接已启动",
                    "events": self.status.get("events", 0),
                }
                # A healthy connection resets the log gate: a later failure (even
                # the same one) is a new incident and must be logged immediately.
                self._error_log.reset()
                assert self._process.stdout is not None
                assert self._process.stderr is not None
                stderr_task = asyncio.create_task(self._drain_stderr(self._process.stderr))
                async for raw in self._process.stdout:
                    line = raw.decode("utf-8", "ignore").strip()
                    if not line:
                        continue
                    await self._handle_line(line)
                await self._process.wait()
                try:
                    await asyncio.wait_for(stderr_task, timeout=2)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    stderr_task.cancel()
                if self._running:
                    cooldown = max(0.0, self._cooldown_until - time.monotonic())
                    backoff = max(backoff, cooldown)
                    self._mark_reconnecting(self._process.returncode, backoff)
            except FileNotFoundError:
                self.status = {
                    "state": "error",
                    "detail": f"找不到 dws 命令：{self.settings.dingtalk_dws_command}",
                    "events": self.status.get("events", 0),
                }
                await asyncio.sleep(30)
                continue
            except Exception as exc:  # noqa: BLE001
                detail = str(exc) or exc.__class__.__name__
                if self._error_log.allow(f"{type(exc).__name__}:{detail}"):
                    logger.exception("DWS sidecar failed")
                self.status = {"state": "error", "detail": detail, "events": self.status.get("events", 0)}
            if self._running:
                await asyncio.sleep(backoff)
                backoff = min(max(backoff * 2, 30), 300)

    def _mark_reconnecting(self, returncode: int | None, backoff: float) -> None:
        """Publish a reconnect state that says exactly when the next try is due.

        Operators cannot infer the wait from "1851s 后重连" once it is written;
        the absolute timestamp makes the cooldown checkable without guessing.
        """
        retry_at = datetime.now(UTC) + timedelta(seconds=backoff)
        status: dict[str, Any] = {
            "state": "reconnecting",
            "detail": (
                f"dws 退出码 {returncode}，{int(backoff)}s 后重连"
                f"（{retry_at.astimezone().strftime('%H:%M:%S')}）"
            ),
            "events": self.status.get("events", 0),
            "next_retry_at": retry_at.isoformat(),
            "last_exit_code": returncode,
        }
        if self._last_error:
            status["last_error"] = self._last_error
        self.status = status

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            async for raw in stream:
                text = raw.decode("utf-8", "ignore").strip()
                if not text:
                    continue
                logger.info("dws: %s", text[:500])
                match = re.search(r'"retry_after_seconds"\s*:\s*(\d+)', text)
                if match:
                    try:
                        self._cooldown_until = time.monotonic() + int(match.group(1)) + 3
                    except ValueError:
                        pass
                # The CLI may hand back an absolute deadline instead of a delta;
                # honouring it exactly avoids re-triggering a refreshed cooldown.
                retry_at_match = re.search(r'"next_retry_at"\s*:\s*"([^"]+)"', text)
                if retry_at_match:
                    try:
                        target = datetime.fromisoformat(retry_at_match.group(1).replace("Z", "+00:00"))
                        remaining = max(0.0, (target - datetime.now(UTC)).total_seconds())
                        self._cooldown_until = time.monotonic() + remaining + 3
                    except ValueError:
                        pass
                # Keep the server's own wording. Without it the operator only
                # sees "reconnecting" and cannot tell a transient cooldown from
                # a permanent "this org has no personal-event subscription".
                error_msg = re.search(r'"errorMsg"\s*:\s*"([^"]{0,200})"', text)
                if error_msg:
                    self._last_error = error_msg.group(1)
                if "cooldown" in text or "error" in text:
                    logger.warning("dws stderr: %s", text[:1200])
        except Exception:  # noqa: BLE001
            pass

    async def _handle_line(self, line: str) -> None:
        try:
            payload = json.loads(line)
        except ValueError:
            logger.debug("Ignoring non-JSON dws line: %s", line[:200])
            return
        if payload.get("type") not in {"user_todo_task_create", "user_todo_task_update", "user_todo_task_delete"}:
            if payload.get("error") or payload.get("success") is False:
                error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
                retry_after = error.get("retry_after_seconds") or payload.get("retry_after_seconds")
                if retry_after:
                    try:
                        self._cooldown_until = time.monotonic() + int(retry_after) + 3
                    except (TypeError, ValueError):
                        pass
                message = error.get("errorMsg") or error.get("message") or payload.get("errorMsg")
                if message:
                    self._last_error = str(message)[:200]
                logger.warning("dws event error: %s", line[:1200])
            return
        task_id = str(payload.get("task_id") or payload.get("taskId") or "")
        if not task_id:
            return
        status = _status_from_stage(payload.get("status_stage"))
        if payload.get("type") == "user_todo_task_delete":
            status = "done"
        occurred_at = None
        timestamp = payload.get("timestamp") or payload.get("update_time")
        if timestamp:
            try:
                occurred_at = datetime.fromtimestamp(int(timestamp) / 1000, tz=UTC)
            except (TypeError, ValueError, OSError):
                occurred_at = None
        assert self._owner_id is not None
        async with self.db.session() as session:
            await ingest_task_event(
                session,
                settings=self.settings,
                adapters=self.adapters,
                bus=self.bus,
                owner_id=self._owner_id,
                data=TaskEventData(
                    platform="dingtalk",
                    event_id=str(payload.get("event_id") or f"dws-{task_id}-{payload.get('update_time')}"),
                    platform_task_id=task_id,
                    status=status,
                    event_type=str(payload.get("type")),
                    title=str(payload.get("subject") or ""),
                    occurred_at=occurred_at,
                    raw=payload,
                ),
            )
        self.status = {**self.status, "events": self.status.get("events", 0) + 1, "detail": f"最近事件：{task_id}"}


class WeComTodoPoller:
    """WeCom has no todo events, so poll linked todos for status drift."""

    def __init__(self, settings: Settings, db: Database, adapters: AdapterRegistry, bus: EventBus) -> None:
        self.settings = settings
        self.db = db
        self.adapters = adapters
        self.bus = bus
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.status: dict[str, Any] = {"state": "stopped", "detail": "", "polls": 0}

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="wecom-todo-poller")
        self.status = {"state": "running", "detail": "每 20 秒轮询已关联企微待办", "polls": 0}

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self.status = {**self.status, "state": "stopped"}

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._poll_once()
            except Exception:  # noqa: BLE001
                logger.exception("WeCom poller failed")
            await asyncio.sleep(20)

    async def _poll_once(self) -> None:
        async with self.db.session() as session:
            links = (
                await session.scalars(
                    select(TaskLink).where(
                        TaskLink.platform == "wecom",
                        TaskLink.link_state == "active",
                    )
                )
            ).all()
            for link in links:
                task = await session.get(Task, link.task_id)
                if task is None:
                    continue
                try:
                    account = await context_for_user(session, task.owner_id, "wecom", self.settings)
                    adapter = self.adapters.get("wecom")
                    state = await platform_gate.idempotent(
                        "wecom", lambda: adapter.fetch_task(account, link)
                    )
                except PlatformError:
                    continue
                unified = from_platform_status("wecom", state.raw_status)
                if unified == link.platform_status:
                    continue
                await ingest_task_event(
                    session,
                    settings=self.settings,
                    adapters=self.adapters,
                    bus=self.bus,
                    owner_id=task.owner_id,
                    data=TaskEventData(
                        platform="wecom",
                        event_id=f"poll-{link.id}-{unified}-{int(datetime.now(UTC).timestamp())}",
                        platform_task_id=link.platform_task_id,
                        status=unified,
                        event_type="todo.poll",
                        title=state.title or task.title,
                        occurred_at=state.updated_at,
                        raw={"source": "poll"},
                    ),
                )
        self.status = {**self.status, "polls": self.status.get("polls", 0) + 1}


class RealtimeManager:
    """Owns user-token channels (Feishu mirror, DingTalk DWS mirror, WeCom poller).

    Default single-operator mode behaves exactly as before: one owner, one set
    of mirrors. ``MULTI_USER_CHANNELS=true`` adds a mirror set per connected
    owner. Bot/app channels stay single-owner and are handled by RunnerManager;
    the dws CLI also has a single login profile, so only the first owner binds
    it.
    """

    def __init__(self, settings: Settings, db: Database, adapters: AdapterRegistry, bus: EventBus) -> None:
        self.settings = settings
        self.db = db
        self.adapters = adapters
        self.bus = bus
        self.dws = DwsSidecar(settings, db, adapters, bus)
        self.wecom = WeComTodoPoller(settings, db, adapters, bus)
        # Single-operator mirrors are created on start; multi-user mode keeps a
        # dict of mirrors per owner instead.
        self.feishu_mirror: FeishuUserMirror | None = None
        self.dingtalk_im: DingTalkDwsMirror | None = None
        self.wecom_personal: WeComPersonalMirror | None = None
        # Official MCP 「消息」 receive mirror. Separate from the personal bridge:
        # one speaks to the official client, this one to the official MCP.
        self.wecom_mcp: WeComMcpMirror | None = None
        self._started = False
        self._owner_id: str | None = None
        self._owners: dict[str, dict[str, Any]] = {}
        # One dws event connection per owner (multi-user mode). Keyed by owner
        # because each connection subscribes under that owner's own profile.
        self._dws_sidecars: dict[str, DwsSidecar] = {}
        # Owners that were refused a connection because the cap was reached.
        # Surfaced in status() so "no todo events" is never silent.
        self._dws_unavailable: dict[str, str] = {}
        # Throttle for retrying owners that became eligible after a dws QR
        # login (or after a connection slot freed up).
        self._dws_retry_at: float = 0.0
        # Throttle for proactively refreshing user OAuth tokens (see
        # ``_refresh_user_tokens``).
        self._token_refresh_at: float = 0.0
        self._supervisor: asyncio.Task[None] | None = None

    async def _has_account(self, owner_id: str, platform: str) -> bool:
        async with self.db.session() as session:
            row = await session.scalar(
                select(PlatformAccount.id)
                .where(
                    PlatformAccount.user_id == owner_id,
                    PlatformAccount.platform == platform,
                    PlatformAccount.status == "connected",
                )
                .limit(1)
            )
            return row is not None

    async def _has_user_token(self, owner_id: str, platform: str) -> bool:
        """True when this owner has a stored user token for ``platform``.

        A directory-synced contact gets a ``PlatformAccount`` row with
        ``status="connected"`` but no tokens, because that person never
        authorised Relay. The Feishu mirror needs a user_access_token for every
        call, so starting it for such an account just fails on every poll —
        hundreds of identical warnings per hour, and an "error" state that looks
        like a real outage. Only start the mirror when a token actually exists.
        """
        async with self.db.session() as session:
            row = await session.scalar(
                select(PlatformAccount.id)
                .where(
                    PlatformAccount.user_id == owner_id,
                    PlatformAccount.platform == platform,
                    PlatformAccount.status == "connected",
                    PlatformAccount.access_token_enc.is_not(None),
                    PlatformAccount.access_token_enc != "",
                )
                .limit(1)
            )
            return row is not None

    async def start(self, owner_id: str | None) -> None:
        if self.settings.demo_mode or not self.settings.enable_real_channels:
            return
        if self.settings.multi_user_channels:
            await self._start_owner(owner_id)
            return
        if self._started:
            return
        logger.info(
            "Realtime start owner=%s feishu_mirror=%s dingtalk_mirror=%s dws=%s",
            owner_id,
            self.settings.feishu_user_mirror_enabled,
            self.settings.dingtalk_dws_im_mirror_enabled,
            self.settings.dingtalk_dws_enabled,
        )
        self._started = True
        self._owner_id = owner_id
        if owner_id and self.settings.dingtalk_dws_enabled:
            await self._start_dws_for(owner_id)
        if owner_id and self.settings.feishu_user_mirror_enabled:
            self.feishu_mirror = FeishuUserMirror(self.settings, self.db, self.adapters, self.bus)
            await self.feishu_mirror.start(owner_id)
        if owner_id and self.settings.dingtalk_dws_im_mirror_enabled:
            self.dingtalk_im = DingTalkDwsMirror(self.settings, self.db, self.adapters, self.bus)
            await self.dingtalk_im.start(owner_id)
        if owner_id and self.settings.wecom_personal_enabled:
            self.wecom_personal = WeComPersonalMirror(
                self.settings, self.db, self.adapters, self.bus
            )
            await self.wecom_personal.start(owner_id)
        if owner_id and self.settings.wecom_mcp_enabled:
            self.wecom_mcp = WeComMcpMirror(self.settings, self.db, self.adapters, self.bus)
            await self.wecom_mcp.start(owner_id)
        if self.settings.wecom_enabled:
            await self.wecom.start()
        self._supervisor = asyncio.create_task(self._supervise(), name="realtime-supervisor")

    async def _start_owner(self, owner_id: str | None) -> None:
        if not owner_id:
            return
        channels = dict(self._owners.get(owner_id, {}))
        if (
            self.settings.feishu_user_mirror_enabled
            and "feishu_mirror" not in channels
            # A user token is mandatory for every mirror call; without it the
            # poll can only fail. Require it so unauthorised directory contacts
            # do not produce an endless error stream.
            and await self._has_user_token(owner_id, "feishu")
        ):
            mirror = FeishuUserMirror(self.settings, self.db, self.adapters, self.bus)
            await mirror.start(owner_id)
            channels["feishu_mirror"] = mirror
        # The mirror follows the account that owns the profile, and every owner
        # has their own dws profile now, so there is no single "dingtalk owner"
        # to bind to: each owner gets an independent mirror instance.
        if (
            self.settings.dingtalk_dws_im_mirror_enabled
            and "dingtalk_mirror" not in channels
            and await self._has_account(owner_id, "dingtalk")
        ):
            mirror = DingTalkDwsMirror(self.settings, self.db, self.adapters, self.bus)
            await mirror.start(owner_id)
            channels["dingtalk_mirror"] = mirror
        # The personal bridge speaks for one client login, so it is bound to the
        # first owner that needs it, exactly like the dws CLI profile.
        wecom_owner = next(
            (oid for oid, existing in self._owners.items() if "wecom_personal" in existing),
            None,
        )
        if (
            self.settings.wecom_personal_enabled
            and "wecom_personal" not in channels
            and wecom_owner in (None, owner_id)
            and await self._has_account(owner_id, "wecom")
        ):
            personal = WeComPersonalMirror(
                self.settings, self.db, self.adapters, self.bus
            )
            await personal.start(owner_id)
            channels["wecom_personal"] = personal
        # The MCP 「消息」 capability is authorised by ONE member for the whole
        # bot, so there is a single mirror, bound to the first owner that has a
        # WeCom account.
        mcp_owner = next(
            (oid for oid, existing in self._owners.items() if "wecom_mcp" in existing),
            None,
        )
        if (
            self.settings.wecom_mcp_enabled
            and "wecom_mcp" not in channels
            and mcp_owner in (None, owner_id)
            and await self._has_account(owner_id, "wecom")
        ):
            mcp_mirror = WeComMcpMirror(self.settings, self.db, self.adapters, self.bus)
            await mcp_mirror.start(owner_id)
            channels["wecom_mcp"] = mcp_mirror
        self._owners[owner_id] = channels
        if not self._started:
            self._started = True
            if self.settings.wecom_enabled:
                await self.wecom.start()
            self._supervisor = asyncio.create_task(self._supervise(), name="realtime-supervisor")
        # One dws event connection per owner, so every user receives their own
        # todo events. Off by default: whether two profiles can consume
        # concurrently is UNVERIFIED (see the contract §1.3), so the default
        # must not change the existing single-connection behaviour.
        if self.settings.dingtalk_dws_enabled:
            await self._start_dws_for(owner_id)
        logger.info("Realtime owner=%s started (%d owners)", owner_id, len(self._owners))

    async def _dws_owner_handle(self, owner_id: str) -> str | None:
        """The connected DingTalk userId bound to this owner, if any."""
        async with self.db.session() as session:
            handle = await session.scalar(
                select(PlatformAccount.platform_user_id)
                .where(
                    PlatformAccount.user_id == owner_id,
                    PlatformAccount.platform == "dingtalk",
                    PlatformAccount.status == "connected",
                    PlatformAccount.platform_user_id.is_not(None),
                    PlatformAccount.platform_user_id != "",
                )
                .limit(1)
            )
        return str(handle) if handle else None

    async def _dws_owner_eligible(self, owner_id: str) -> bool:
        """Can this owner subscribe personal todo events through dws?

        Only an owner with a connected DingTalk binding whose userId is in this
        host's ``dws profile list`` can consume events. Two other kinds of
        Relay users used to be treated as failures:

        * directory-synced colleagues with no DingTalk binding at all;
        * DingTalk bindings that never scanned the dws QR on this host.

        Both took a connection slot from the cap and reported "未绑定钉钉身份" /
        "连接数上限" forever, pushing out accounts that could actually connect.
        They are skipped quietly now. A later QR login makes the owner eligible
        and the supervisor starts the connection within a minute.
        """
        handle = await self._dws_owner_handle(owner_id)
        if not handle:
            return False
        try:
            await resolve_dws_profile(self.settings, str(handle))
        except PlatformError as exc:
            # Not found / ambiguous / missing user: no usable profile yet.
            # dws missing or timing out: nothing to connect either — the next
            # supervisor pass retries once the profile list can be read.
            logger.debug(
                "dws todo connection skipped for owner %s: %s (%s)",
                owner_id,
                exc.message,
                exc.code,
            )
            return False
        except Exception:  # noqa: BLE001 - a probe must not break the supervisor
            logger.debug("dws profile probe failed for owner %s", owner_id, exc_info=True)
            return False
        return True

    async def _start_dws_for(self, owner_id: str) -> None:
        """Start (or refuse to start) this owner's dws event connection."""
        if owner_id in self._dws_sidecars:
            return
        if not await self._dws_owner_eligible(owner_id):
            # Not an account that can receive personal todo events: it must not
            # hold a connection slot or show up as an error.
            self._dws_unavailable.pop(owner_id, None)
            return
        cap = max(int(self.settings.dingtalk_dws_max_connections), 1)
        if len(self._dws_sidecars) >= cap:
            # Never silently drop: say the events are unavailable.
            if owner_id not in self._dws_unavailable:
                logger.warning(
                    "dws event connection cap reached (%s); owner %s gets no todo events",
                    cap,
                    owner_id,
                )
            self._dws_unavailable[owner_id] = (
                f"待办事件不可用：dws 长连接已达上限 {cap} 个，未为该账号建立连接。"
            )
            return
        sidecar = DwsSidecar(self.settings, self.db, self.adapters, self.bus)
        await sidecar.start(owner_id)
        self._dws_sidecars[owner_id] = sidecar
        self._dws_unavailable.pop(owner_id, None)

    async def _retry_dws_connections(self) -> None:
        """Throttled retry so a freshly authorised owner gets connected.

        The profile list is cached for 60s and a QR login invalidates it, so a
        60s retry window costs one cached check per owner and nothing else.
        Also clears an "unavailable" entry after its slot frees up or its
        binding disappears. One bulk query per pass keeps this cheap even when
        the directory sync created hundreds of colleague rows.
        """
        if not self.settings.dingtalk_dws_enabled:
            return
        now = time.monotonic()
        if now < self._dws_retry_at:
            return
        self._dws_retry_at = now + 60.0
        owners = (
            list(self._owners)
            if self.settings.multi_user_channels
            else ([self._owner_id] if self._owner_id else [])
        )
        async with self.db.session() as session:
            rows = (
                await session.execute(
                    select(
                        PlatformAccount.user_id, PlatformAccount.platform_user_id
                    ).where(
                        PlatformAccount.platform == "dingtalk",
                        PlatformAccount.status == "connected",
                    )
                )
            ).all()
        handles = {str(uid): str(handle) for uid, handle in rows if handle}
        for owner_id in owners:
            if owner_id in self._dws_sidecars:
                continue
            handle = handles.get(owner_id)
            if not handle:
                # No DingTalk binding at all: not a todo-events owner. Clear a
                # stale cap entry left from before the binding was removed.
                self._dws_unavailable.pop(owner_id, None)
                continue
            try:
                await resolve_dws_profile(self.settings, handle)
            except PlatformError:
                # Subsequent supervisor passes retry once this owner scans the
                # dws QR; the profile list cache is invalidated by that login.
                continue
            except Exception:  # noqa: BLE001 - a probe must not stop the rest
                logger.debug(
                    "dws profile probe failed for owner %s", owner_id, exc_info=True
                )
                continue
            try:
                await self._start_dws_for(owner_id)
            except Exception:  # noqa: BLE001 - one bad owner must not stop the rest
                logger.debug(
                    "dws connection retry failed for owner %s", owner_id, exc_info=True
                )

    async def _refresh_user_tokens(self) -> None:
        """Proactively refresh user OAuth tokens before they expire.

        Feishu/dingtalk user tokens live ~2 hours. Until now they were only
        refreshed lazily on the send/read path that needs a user token, so an
        account that was idle showed "用户授权将在 2 分钟后过期" / "用户授权已过期"
        on the health strip even though nothing was actually wrong (and the
        next send would have refreshed it). Refresh a few minutes early in the
        background so the strip reflects reality and the operator does not
        re-authorise for no reason.

        Only accounts that carry a refresh token are considered: a
        directory-synced contact has neither token and is not "expired", its
        token_expires_at is NULL. Failures are logged by
        ``ensure_fresh_account`` and never stop the loop.
        """
        if self.settings.demo_mode:
            return
        now = time.monotonic()
        if now < self._token_refresh_at:
            return
        self._token_refresh_at = now + 120.0
        # Refresh with ~40 minutes left. ``platform_health`` warns at 30 minutes,
        # so refreshing here means the strip never shows a "令牌即将过期" that the
        # background loop is about to fix anyway. A 2h token is refreshed roughly
        # every 80 minutes, which is well inside the refresh-token lifetime.
        window = timedelta(minutes=40)
        cutoff = datetime.now(UTC) + window
        async with self.db.session() as session:
            rows = (
                await session.scalars(
                    select(PlatformAccount).where(
                        PlatformAccount.refresh_token_enc.is_not(None),
                        PlatformAccount.refresh_token_enc != "",
                        PlatformAccount.token_expires_at.is_not(None),
                        PlatformAccount.token_expires_at <= cutoff,
                        PlatformAccount.status == "connected",
                    )
                )
            ).all()
        for account in rows:
            try:
                async with self.db.session() as session:
                    current = await session.get(PlatformAccount, account.id)
                    if current is None:
                        continue
                    await ensure_fresh_account(
                        session,
                        current,
                        self.settings,
                        lead=window,
                        mark_expired_on_failure=False,
                    )
            except Exception:  # noqa: BLE001 - one account must not stop the rest
                logger.debug(
                    "Proactive user token refresh failed for account %s",
                    account.id,
                    exc_info=True,
                )

    async def _supervise(self) -> None:
        while self._started:
            await asyncio.sleep(8)
            if not self._started:
                return
            try:
                if self.settings.multi_user_channels:
                    await self._supervise_owners()
                else:
                    await self._supervise_single()
                await self._retry_dws_connections()
                await self._refresh_user_tokens()
            except Exception:  # noqa: BLE001
                logger.debug("realtime supervisor check failed", exc_info=True)

    async def _supervise_single(self) -> None:
        if not self._owner_id:
            return
        feishu = self.feishu_mirror
        if (
            self.settings.feishu_user_mirror_enabled
            and feishu is not None
            and feishu.status.get("state") == "stopped"
            and (feishu._task is None or feishu._task.done())
        ):
            logger.warning("Restarting Feishu user mirror after stopped state")
            await feishu.start(self._owner_id)
        dingtalk = self.dingtalk_im
        if (
            self.settings.dingtalk_dws_im_mirror_enabled
            and dingtalk is not None
            and dingtalk.status.get("state") == "stopped"
            and (dingtalk._task is None or dingtalk._task.done())
        ):
            logger.warning("Restarting DingTalk DWS IM mirror after stopped state")
            await dingtalk.start(self._owner_id)
        personal = self.wecom_personal
        if (
            self.settings.wecom_personal_enabled
            and personal is not None
            and personal.status.get("state") == "stopped"
            and personal.task_done
        ):
            # A `login_required` state is deliberately NOT restarted: re-scanning
            # the QR code needs a human, and retrying would only spam the bridge.
            logger.warning("Restarting WeCom personal mirror after stopped state")
            await personal.start(self._owner_id)
        mcp_mirror = self.wecom_mcp
        if (
            self.settings.wecom_mcp_enabled
            and mcp_mirror is not None
            and mcp_mirror.status.get("state") == "stopped"
            and mcp_mirror.task_done
        ):
            logger.warning("Restarting WeCom MCP mirror after stopped state")
            await mcp_mirror.start(self._owner_id)

    async def _supervise_owners(self) -> None:
        for owner_id, channels in list(self._owners.items()):
            for name, enabled in (
                ("feishu_mirror", self.settings.feishu_user_mirror_enabled),
                ("dingtalk_mirror", self.settings.dingtalk_dws_im_mirror_enabled),
                ("wecom_personal", self.settings.wecom_personal_enabled),
                ("wecom_mcp", self.settings.wecom_mcp_enabled),
            ):
                mirror = channels.get(name)
                if not enabled or mirror is None:
                    continue
                if mirror.status.get("state") == "stopped" and (
                    mirror._task is None or mirror._task.done()
                ):
                    logger.warning("Restarting %s for owner %s", name, owner_id)
                    await mirror.start(owner_id)

    async def stop(self) -> None:
        self._started = False
        if self._supervisor:
            self._supervisor.cancel()
            try:
                await self._supervisor
            except (asyncio.CancelledError, Exception):
                pass
            self._supervisor = None
        if self.settings.multi_user_channels:
            for channels in self._owners.values():
                for mirror in channels.values():
                    try:
                        await mirror.stop()
                    except Exception:  # noqa: BLE001
                        logger.debug("failed to stop owner mirror", exc_info=True)
            self._owners.clear()
        else:
            if self.feishu_mirror is not None:
                await self.feishu_mirror.stop()
            if self.dingtalk_im is not None:
                await self.dingtalk_im.stop()
            if self.wecom_personal is not None:
                # Must be stopped here: reload_channels() stops everything and
                # rebuilds, so a missed stop leaks a second poller per save.
                await self.wecom_personal.stop()
            if self.wecom_mcp is not None:
                await self.wecom_mcp.stop()
        for sidecar in list(self._dws_sidecars.values()):
            try:
                await sidecar.stop()
            except Exception:  # noqa: BLE001
                logger.debug("failed to stop owner dws sidecar", exc_info=True)
        self._dws_sidecars.clear()
        self._dws_unavailable.clear()
        await self.dws.stop()
        await self.wecom.stop()

    def _dws_status(self) -> dict[str, Any]:
        """Aggregate the per-owner dws connections for the status payload."""
        if not self._dws_sidecars and not self._dws_unavailable:
            return self.dws.status
        owners: dict[str, Any] = {}
        for owner_id, sidecar in self._dws_sidecars.items():
            owners[owner_id] = sidecar.status
        for owner_id, detail in self._dws_unavailable.items():
            owners[owner_id] = {"state": "unavailable", "detail": detail}
        running = sum(
            1
            for entry in owners.values()
            if entry.get("state") == "running"
        )
        return {
            "state": "running" if running else "stopped",
            "detail": f"{len(owners)} 个账号，{running} 个 dws 待办事件连接运行中",
            "owners": owners,
        }

    def status(self) -> dict[str, Any]:
        if self.settings.multi_user_channels:
            owners: dict[str, dict[str, Any]] = {}
            # Only advertise the personal channel when it is actually enabled:
            # the per-owner payload stays byte-identical for deployments that
            # never turned it on.
            mirror_names = ["feishu_mirror", "dingtalk_mirror"]
            if self.settings.wecom_personal_enabled:
                mirror_names.append("wecom_personal")
            if self.settings.wecom_mcp_enabled:
                mirror_names.append("wecom_mcp")
            running = {name: 0 for name in mirror_names}
            # Feishu quota pauses are tenant-wide; surface how many owners are
            # waiting on the quota instead of claiming "0 running = stopped".
            feishu_states: dict[str, int] = {}
            for owner_id, channels in self._owners.items():
                entry: dict[str, Any] = {}
                for name in mirror_names:
                    mirror = channels.get(name)
                    if mirror is None:
                        entry[name] = {"state": "idle", "detail": "未启用或该账号未绑定平台"}
                    else:
                        entry[name] = mirror.status
                        if mirror.status.get("state") == "running":
                            running[name] += 1
                        if name == "feishu_mirror":
                            state_key = str(mirror.status.get("state") or "")
                            feishu_states[state_key] = feishu_states.get(state_key, 0) + 1
                owners[owner_id] = entry
            total = len(self._owners)
            feishu_quota = feishu_states.get("quota_exhausted", 0)
            feishu_paused = feishu_states.get("paused", 0)
            if feishu_quota:
                feishu_aggregate = {
                    "state": "error",
                    "detail": (
                        f"{total} 个账号，{running['feishu_mirror']} 个飞书镜像运行中，"
                        f"{feishu_quota} 个因本月 API 额度用尽暂停"
                    ),
                }
            elif feishu_paused:
                feishu_aggregate = {
                    "state": "warning",
                    "detail": (
                        f"{total} 个账号，{running['feishu_mirror']} 个飞书镜像运行中，"
                        f"{feishu_paused} 个达月度调用预算暂停"
                    ),
                }
            else:
                feishu_aggregate = {
                    "state": "running" if running["feishu_mirror"] else "stopped",
                    "detail": f"{total} 个账号，{running['feishu_mirror']} 个飞书镜像运行中",
                }
            return {
                "dws": self._dws_status(),
                "wecom_poller": self.wecom.status,
                "feishu_mirror": feishu_aggregate,
                "dingtalk_mirror": {
                    "state": "running" if running["dingtalk_mirror"] else "stopped",
                    "detail": f"{total} 个账号，{running['dingtalk_mirror']} 个钉钉镜像运行中",
                },
                "wecom_personal": {
                    "state": "running"
                    if running.get("wecom_personal")
                    else "stopped",
                    "detail": (
                        f"{total} 个账号，"
                        f"{running.get('wecom_personal', 0)} 个企微个人通道运行中"
                    ),
                },
                "wecom_mcp": {
                    "state": "running" if running.get("wecom_mcp") else "stopped",
                    "detail": (
                        f"{total} 个账号，"
                        f"{running.get('wecom_mcp', 0)} 个企微 MCP 镜像运行中"
                    ),
                },
                "owners": owners,
                "settings": {
                    "feishu_mirror": self.settings.feishu_user_mirror_enabled,
                    "dingtalk_mirror": self.settings.dingtalk_dws_im_mirror_enabled,
                    "wecom_personal": self.settings.wecom_personal_enabled,
                    "wecom_mcp": self.settings.wecom_mcp_enabled,
                    "multi_user": True,
                    "started": self._started,
                    # One dws connection per owner now; there is no single
                    # owner bound to the CLI any more.
                    "dws_owners": sorted(self._dws_sidecars),
                },
            }
        return {
            "dws": self._dws_status(),
            "wecom_poller": self.wecom.status,
            "feishu_mirror": self.feishu_mirror.status
            if self.feishu_mirror is not None
            else {"state": "stopped", "detail": ""},
            "dingtalk_mirror": self.dingtalk_im.status
            if self.dingtalk_im is not None
            else {"state": "stopped", "detail": ""},
            "wecom_personal": self.wecom_personal.status
            if self.wecom_personal is not None
            else {
                "state": "stopped",
                "detail": "未启动",
                "enabled": self.settings.wecom_personal_enabled,
            },
            "wecom_mcp": self.wecom_mcp.status
            if self.wecom_mcp is not None
            else {
                "state": "stopped",
                "detail": "未启动",
                "enabled": self.settings.wecom_mcp_enabled,
            },
            "settings": {
                "feishu_mirror": self.settings.feishu_user_mirror_enabled,
                "dingtalk_mirror": self.settings.dingtalk_dws_im_mirror_enabled,
                "wecom_personal": self.settings.wecom_personal_enabled,
                "wecom_mcp": self.settings.wecom_mcp_enabled,
                "multi_user": False,
                "started": self._started,
            },
        }


async def find_connected_owners(db: Database) -> list[str]:
    """Users with at least one connected platform account, oldest first."""
    async with db.session() as session:
        rows = (
            await session.scalars(
                select(PlatformAccount.user_id)
                .where(PlatformAccount.status == "connected")
                .order_by(PlatformAccount.created_at)
                .distinct()
            )
        ).all()
        return [str(row) for row in rows]


async def find_owner_with_dingtalk(db: Database) -> str | None:
    async with db.session() as session:
        row = await session.scalar(
            select(PlatformAccount.user_id)
            .where(PlatformAccount.platform == "dingtalk")
            .limit(1)
        )
        return str(row) if row else None


async def find_any_owner(db: Database) -> str | None:
    async with db.session() as session:
        row = await session.scalar(select(User.id).where(User.is_placeholder.is_(False)).limit(1))
        return str(row) if row else None
