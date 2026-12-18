"""dws authorization flow: one QR code per user, polled to completion.

dws never renders a QR code itself — the binary carries no qrcode code path and
its own unit test asserts the device-flow output contains no box-drawing or
terminal control characters — so Relay parses the device-flow stderr and
renders the verification URL itself.

**Implemented path: device flow only.**
``dws auth login --device --no-browser`` writes everything to stderr (stdout
stays empty); the verification URL is read from there and rendered as SVG.

**host-owned PAT mode is NOT implemented.** When ``DINGTALK_DWS_AGENTCODE`` is
set, dws answers an authorization wall with exit 4 and a single-line JSON body
carrying ``flowId`` and an authorization URL; that branch is not handled here,
so the entry is unavailable in that mode. It was never verified on this host
(both local profiles are ``expired``), so implementing it would have been built
on an unconfirmed assumption.

Security (contract §3):

* the device URL / ``user_code`` / dws ``flowId`` never reach a log, a table or
  a URL query — the client only ever sees an opaque ``flow_id`` plus the SVG;
* every endpoint requires a signed-in Relay user, because starting a login can
  add or replace a dws profile on this host;
* one in-flight flow per user, and a per-user start rate limit;
* a successful login invalidates the cached ``dws profile list``;
* the flow state is decided only by the process exit code plus profile
  resolution — never by a stderr substring.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..platform.base import PlatformError
from ..platform.dingtalk import invalidate_dws_profile_cache, resolve_dws_profile
from ..platform.dws_cli import communicate_or_kill, dws_env

logger = logging.getLogger(__name__)

# ``dws auth login --device`` only prints the device URL to stderr; the
# authorization code is styled (bold/yellow) and its wording is localised, so
# the code text itself is never parsed — the URL is the source of truth.
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_URL_LINE = re.compile(r"(?m)^(https://\S+)$")

# dws device-flow constants (source: device_flow.go).
DEFAULT_POLL_INTERVAL = 2
MAX_POLL_INTERVAL = 30
DEFAULT_EXPIRES_IN = 900
MAX_POLL_TOTAL_WAIT = 10 * 60
# ``config.DeviceFlowTimeout`` is 16 minutes; the poll cap bites first.
PROCESS_TIMEOUT = 16 * 60

START_RATE_LIMIT = 3
START_RATE_WINDOW = 60.0
# Finished flows kept per owner so the front-end can still read the final state
# after the last poll; bounded so the dict cannot grow without limit.
FINISHED_FLOW_KEEP = 2

STATE_PENDING = "pending"
STATE_SCANNED = "scanned"
STATE_SUCCESS = "success"
STATE_EXPIRED = "expired"
STATE_FAILED = "failed"


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text or "")


def _hint_from_stderr_line(text: str) -> str | None:
    """A UI-only hint from one stderr line; never a state verdict.

    A structured line is parsed and only an explicit ``success: true`` counts.
    Substring matching is deliberately NOT used: ``{"success":false,...}``
    contains the substring ``success``, so it would report a login that did not
    happen. Plain prose is matched on whole Chinese phrases only.
    """
    cleaned = strip_ansi(text).strip()
    if not cleaned:
        return None
    if cleaned.startswith("{"):
        try:
            payload = json.loads(cleaned)
        except ValueError:
            return None
        if isinstance(payload, dict) and payload.get("success") is True:
            return "dws 报告授权成功，正在确认结果"
        return None
    if "已授权" in cleaned or "登录成功" in cleaned:
        return "dws 报告授权成功，正在确认结果"
    return None


def _profile_matches_hint(profile: str, hint: tuple[str, str]) -> bool:
    """Does ``profile`` (``corpId:userId``) name the identity the CLI reported?"""
    corp_id, user_id = hint
    resolved_corp, _sep, resolved_user = profile.partition(":")
    if corp_id and resolved_corp and corp_id != resolved_corp:
        return False
    if user_id and resolved_user and user_id != resolved_user:
        return False
    return True


_IDENTITY_JSON = re.compile(
    r'"(?:corpId|corp_id)"\s*:\s*"([^"]+)"'
    r'|\s*"(?:userId|user_id)"\s*:\s*"([^"]+)"'
)


def parse_identity_hint(stderr_text: str) -> tuple[str, str] | None:
    """Best-effort ``(corpId, userId)`` this login reports on stderr.

    Only used as a POSITIVE cross-check on the snapshot diff; when nothing is
    printed the diff decides alone. The device flow documents only the
    authorization code and two URLs, so this is deliberately opportunistic and
    must never become a requirement.
    """
    cleaned = strip_ansi(stderr_text)
    corp_id = ""
    user_id = ""
    for match in _IDENTITY_JSON.finditer(cleaned):
        if match.group(1):
            corp_id = corp_id or match.group(1)
        elif match.group(2):
            user_id = user_id or match.group(2)
    if not corp_id and not user_id:
        return None
    return corp_id, user_id


def parse_device_url(stderr_text: str) -> str:
    """Extract the verification URL from ``dws auth login --device`` stderr.

    The line after the "授权链接（已填入授权码）：" label is preferred; the
    fallback matches a bare ``https://…`` line, which the CLI guarantees is
    unstyled and unindented. Returns ``""`` when nothing looks like a URL.
    """
    cleaned = strip_ansi(stderr_text)
    lines = cleaned.splitlines()
    for index, line in enumerate(lines):
        if "授权链接" in line and index + 1 < len(lines):
            candidate = lines[index + 1].strip()
            if candidate.startswith("https://"):
                return candidate
    match = _URL_LINE.search(cleaned)
    return match.group(1) if match else ""


def render_qr_svg(url: str) -> str:
    """Render ``url`` as an SVG QR code the browser can paint.

    The URL is expected to reach the browser — that is the point of a QR code —

    The result is a ``data:image/svg+xml`` URI, not a bare ``<svg>`` fragment.
    A data-URI SVG is parsed as a standalone XML document, so it MUST carry its
    own ``xmlns``: ``segno.svg_inline(omitsize=True)`` emits
    ``<svg viewBox=… class="segno">`` with no namespace, and a browser loading
    that through ``<img src="data:…">`` renders nothing at all (an inline
    ``<svg>`` in HTML is fine only because the HTML parser supplies the
    namespace). ``svg_data_uri`` already includes it.
    """
    import segno

    qr = segno.make(url, error="m")
    return qr.svg_data_uri(scale=4, border=2)


# Sensitive substrings that must never reach the front-end, even inside an error
# message. dws prints the verification URL (which carries ``callerUmt`` and
# ``user_code``) on stderr, so a failure tail has to be scrubbed before it is
# shown. Contract SEC-1.
_SENSITIVE_TAIL = re.compile(
    r"(callerUmt|user_code|authCode|auth_code|access_token|refresh_token|token)"
    r"\s*[=:]\s*[^\s&\"',;)]+",
    re.IGNORECASE,
)


def _scrub_tail(text: str) -> str:
    """Blank out credential-looking ``key=value`` pairs in a stderr tail."""
    return _SENSITIVE_TAIL.sub(lambda m: f"{m.group(1)}=<redacted>", text)


def _failure_detail(returncode: int, stderr_buffer: list[str]) -> str:
    """A failure message that says WHY, not just the exit code.

    ``dws auth login`` exits non-zero for reasons the operator cannot guess from
    the code alone (denied on the phone, expired device code, refused scope,
    org policy). The stderr tail already collected by ``_drain`` carries the
    reason, so it is scrubbed and appended. Without this the UI only said
    "退出码 N", which is undiagnosable.
    """
    base = f"dws 授权失败（退出码 {returncode}）"
    tail = _scrub_tail("".join(stderr_buffer))[-400:].strip()
    # The polling heartbeat lines carry no information and crowd out the reason.
    tail = "\n".join(
        line for line in tail.splitlines() if "轮询中" not in line and line.strip()
    ).strip()
    if not tail:
        return f"{base}，请重试。"
    return f"{base}：{tail}"


class DwsFlowError(PlatformError):
    """A flow could not be started or polled."""


@dataclass
class DwsFlow:
    flow_id: str
    owner_id: str
    process: asyncio.subprocess.Process
    qr_svg: str
    expires_in: int
    poll_interval: int = DEFAULT_POLL_INTERVAL
    state: str = STATE_PENDING
    detail: str = "请用钉钉 App 扫描二维码并确认授权"
    profile: str | None = None
    started_at: float = field(default_factory=time.monotonic)
    deadline: float = 0.0
    stderr_buffer: list[str] = field(default_factory=list)
    # UI-only hint observed on stderr. NEVER a state: the verdict comes from the
    # exit code plus profile resolution in ``status()``.
    observed_hint: str | None = None
    # dws's own flowId (sensitive) is kept only in memory, never returned.
    dws_flow_id: str | None = None
    finished: bool = False

    def remaining_seconds(self) -> int | None:
        if not self.deadline:
            return None
        return max(int(self.deadline - time.monotonic()), 0)

    def expired(self) -> bool:
        return bool(self.deadline) and time.monotonic() >= self.deadline


class DwsAuthManager:
    """Owns the in-flight device flows for every Relay user."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._flows: dict[str, DwsFlow] = {}
        self._finished: dict[str, list[DwsFlow]] = {}
        self._start_times: dict[str, list[float]] = {}
        # stderr drain tasks, cancelled on close() so no task outlives the app.
        self._drain_tasks: set[asyncio.Task[None]] = set()
        # ``dws profile list`` taken before a login starts, so the profile this
        # login produced can be identified by diffing against the one taken
        # after it. ``currentProfile`` is NOT usable — see
        # ``_resolve_profile_after_login``.
        #
        # Keyed by owner: a single instance-level value let user B's ``start()``
        # overwrite user A's baseline, so A's diff was computed against B's
        # snapshot and reported B's new profile as A's own.
        self._profile_snapshots: dict[str, dict[str, Any] | None] = {}
        # Identity this flow observed on stderr (corpId/userId), when the CLI
        # happens to print it. Used only as a positive cross-check.
        self._identity_hints: dict[str, tuple[str, str]] = {}
        # flow_ids that already contributed an identity hint, so one flow does
        # not overwrite its own first (authoritative) extraction.
        self._hinted_flows: set[str] = set()

    # --- limits ---------------------------------------------------------

    def _check_rate(self, owner_id: str) -> None:
        now = time.monotonic()
        history = [t for t in self._start_times.get(owner_id, []) if now - t < START_RATE_WINDOW]
        if len(history) >= START_RATE_LIMIT:
            raise DwsFlowError(
                f"dws 授权发起过于频繁，请 {int(START_RATE_WINDOW)} 秒后再试。",
                code="dws_flow_rate_limited",
            )
        history.append(now)
        self._start_times[owner_id] = history
        # Drop owners whose whole window has elapsed, so the dict cannot grow
        # without bound on a long-lived process.
        for key in list(self._start_times):
            remaining = [t for t in self._start_times[key] if now - t < START_RATE_WINDOW]
            if not remaining:
                self._start_times.pop(key, None)
            else:
                self._start_times[key] = remaining

    def active_flow_for(self, owner_id: str) -> DwsFlow | None:
        flow = self._flows.get(owner_id)
        if flow is not None and not flow.finished:
            return flow
        return None

    async def _finalize_exited(self, flow: DwsFlow) -> bool:
        """Decide a flow whose process has exited but which was never polled.

        The success/failure verdict is still the exit code plus the profile
        diff — this is only about *when* it is evaluated. Without it, a login
        that succeeded after the browser tab was closed kept its flow in
        ``_flows`` forever, and the next ``start()`` answered "已有进行中的
        dws 授权流程" although nothing was running any more.
        """
        returncode = flow.process.returncode if flow.process is not None else None
        if returncode is None:
            return False
        flow.finished = True
        if returncode == 0:
            # The new profile must be visible immediately, so the cached
            # ``profile list`` is dropped before resolving.
            invalidate_dws_profile_cache()
            flow.state = STATE_SUCCESS
            flow.detail = "授权成功"
            flow.profile = await self._resolve_profile_after_login(flow.owner_id)
        else:
            flow.state = STATE_FAILED
            flow.detail = _failure_detail(returncode, flow.stderr_buffer)
        self._retire(flow)
        return True

    async def _expire_if_stale(self, flow: DwsFlow) -> bool:
        """Reap a flow whose deadline passed but whose status was never polled.

        The front-end cancels on unmount, but a closed tab / crashed browser can
        leave ``dws auth login --device`` running forever: the device code has
        expired, yet the process keeps waiting and ``start()`` refuses every new
        attempt with "已有进行中的授权流程". Checked when a new flow is requested,
        so an abandoned flow never blocks the operator for long.
        """
        if not flow.expired():
            return False
        await self._terminate(flow.process)
        flow.finished = True
        flow.state = STATE_EXPIRED
        flow.detail = "授权码已过期，请重新获取。"
        self._retire(flow)
        logger.info("Expired abandoned dws device flow for owner %s", flow.owner_id)
        return True

    # --- lifecycle ------------------------------------------------------

    async def start(self, owner_id: str) -> DwsFlow:
        """Begin a device flow for one user, or reuse the running one."""
        existing = self.active_flow_for(owner_id)
        if existing is not None:
            # The browser may have been closed before it polled the result: the
            # login child can exit with 0 and the flow still sit in ``_flows``.
            # Evaluate that exit here instead of refusing the next attempt.
            await self._finalize_exited(existing)
            if not existing.finished and not await self._expire_if_stale(existing):
                raise DwsFlowError(
                    "已有进行中的 dws 授权流程，请先完成或取消。",
                    code="dws_flow_already_running",
                )
        # Clear any residue from a previous flow of this owner BEFORE spawning.
        # Only the exit-0 path used to pop these, so a cancelled / expired /
        # failed flow left a stale snapshot and a stale identity hint behind —
        # PREVIOUS flow's identity and wrongly rejected.
        self._profile_snapshots.pop(owner_id, None)
        self._identity_hints.pop(owner_id, None)
        self._check_rate(owner_id)
        command = self.settings.dingtalk_dws_command
        if not command:
            raise DwsFlowError(
                "未配置 DINGTALK_DWS_COMMAND，无法发起 dws 授权。",
                code="dingtalk_dws_missing",
            )
        # Snapshot the local profiles BEFORE spawning, so the profile this
        # login creates can be told apart from the ones that already existed.
        # Stored under THIS owner's key only: another user's concurrent start
        # must not clobber it.
        try:
            self._profile_snapshots[owner_id] = await _list_profiles(self.settings)
        except PlatformError:
            self._profile_snapshots[owner_id] = None
        env = dws_env(self.settings)
        try:
            process = await asyncio.create_subprocess_exec(
                command,
                "auth",
                "login",
                "--device",
                "--no-browser",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError as exc:
            raise DwsFlowError(
                f"找不到 dws 命令：{command}", code="dingtalk_dws_missing"
            ) from exc

        # The URL is printed once, before the CLI starts waiting. Read until it
        # shows up; stderr is never logged.
        url = await self._read_device_url(process)
        if not url:
            await self._terminate(process)
            raise DwsFlowError(
                "未能从 dws 设备流输出中解析出授权链接，请确认 dws 版本支持 --device。",
                code="dws_flow_no_url",
            )
        flow_id = secrets.token_urlsafe(24)
        expires_in = DEFAULT_EXPIRES_IN
        flow = DwsFlow(
            flow_id=flow_id,
            owner_id=owner_id,
            process=process,
            qr_svg=render_qr_svg(url),
            expires_in=expires_in,
            deadline=time.monotonic() + min(expires_in, MAX_POLL_TOTAL_WAIT),
        )
        # Never log the URL, the user_code or the flow id.
        logger.info("dws device flow started for owner %s", owner_id)
        self._flows[owner_id] = flow
        task = asyncio.create_task(self._drain(flow), name=f"dws-flow-{owner_id}")
        self._drain_tasks.add(task)
        task.add_done_callback(self._drain_tasks.discard)
        return flow

    async def _read_device_url(self, process: asyncio.subprocess.Process) -> str:
        assert process.stderr is not None
        collected: list[str] = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.returncode is not None:
                break
            try:
                raw = await asyncio.wait_for(process.stderr.readline(), timeout=2)
            except asyncio.TimeoutError:
                if collected:
                    break
                continue
            if not raw:
                break
            collected.append(raw.decode("utf-8", "ignore"))
            url = parse_device_url("".join(collected))
            if url:
                return url
        return parse_device_url("".join(collected))

    async def _drain(self, flow: DwsFlow) -> None:
        """Keep reading stderr so the child never blocks on a full pipe.

        This task MUST NOT write ``flow.state``. The authoritative verdict is
        the process exit code plus profile resolution, decided in ``status()``.
        Two reasons:

        * a stderr line can mention success without the login having succeeded
           — ``{"success":false,"code":"PAT_SCOPE_AUTH_REQUIRED"}`` contains the
          substring ``success``;
        * ``_drain`` and ``status()`` run concurrently and would otherwise both
          write the same field, so a still-running process could hand the UI a
          "success" verdict.

        ``observed_hint`` exists only so the front-end may show a hint; it is
        never returned as ``state`` by ``_flow_payload``.
        """
        stream = flow.process.stderr
        if stream is None:
            return
        try:
            async for raw in stream:
                text = raw.decode("utf-8", "ignore")
                if len(flow.stderr_buffer) < 200:
                    flow.stderr_buffer.append(text)
                hint = _hint_from_stderr_line(text)
                if hint:
                    flow.observed_hint = hint
                # Opportunistic: some CLI builds print who logged in. Used only
                # to cross-check the snapshot diff, never as the sole basis.
                #
                # No ``not in`` guard: ``start()`` clears this owner's slot, so
                # the first identity of THIS flow is the right one. Keeping the
                # guard meant a stale value from a previous flow could never be
                # replaced, so every later real login was wrongly rejected.
                identity = parse_identity_hint(text)
                if identity is not None and flow.flow_id not in self._hinted_flows:
                    self._hinted_flows.add(flow.flow_id)
                    self._identity_hints[flow.owner_id] = identity
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a drain must not break the flow
            logger.debug("dws flow stderr drain ended", exc_info=True)

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            try:
                await process.wait()
            except Exception:  # noqa: BLE001
                pass

    async def cancel(self, owner_id: str, flow_id: str) -> None:
        flow = self._flows.get(owner_id)
        if flow is None or flow.flow_id != flow_id:
            raise DwsFlowError("授权流程不存在或已结束。", code="dws_flow_not_found")
        await self._terminate(flow.process)
        flow.finished = True
        flow.state = STATE_FAILED
        flow.detail = "已取消"
        self._retire(flow)

    async def status(self, owner_id: str, flow_id: str) -> DwsFlow:
        flow = self._flows.get(owner_id)
        if flow is None or flow.flow_id != flow_id:
            # A retired flow is still readable so the front-end can read the
            # final state it polled for.
            for candidate in self._finished.get(owner_id, []):
                if candidate.flow_id == flow_id:
                    return candidate
            raise DwsFlowError("授权流程不存在或已结束。", code="dws_flow_not_found")
        if flow.finished:
            return flow
        if flow.expired():
            await self._expire_if_stale(flow)
            return flow
        await self._finalize_exited(flow)
        return flow

    def _retire(self, flow: DwsFlow) -> None:
        """Keep only the most recent finished flow per owner, bounded.

        The front-end polls ``status`` until it reads the final state, so the
        finished flow must stay readable — but keeping every finished flow
        would grow without bound and would also keep ``active_flow_for`` from
        distinguishing a stale row. At most ``FINISHED_FLOW_KEEP`` are retained.

        Every exit path routes through here (cancel / expired / non-zero exit /
        success), so this is also where the per-flow bookkeeping is dropped.
        Without it, a flow that never reached the exit-0 resolve left its
        snapshot and identity hint behind and poisoned the owner's next flow.
        """
        history = self._finished.setdefault(flow.owner_id, [])
        history.append(flow)
        del history[:-FINISHED_FLOW_KEEP]
        if self._flows.get(flow.owner_id) is flow:
            self._flows.pop(flow.owner_id, None)
        # ``status()`` already popped these on the exit-0 path; popping again is
        # harmless and makes the other three paths clean too.
        # ``status()`` already popped these on the exit-0 path; popping again is
        # harmless and makes the other three paths clean too.
        self._profile_snapshots.pop(flow.owner_id, None)
        self._identity_hints.pop(flow.owner_id, None)
        self._hinted_flows.discard(flow.flow_id)

    async def _resolve_profile_after_login(self, owner_id: str) -> str | None:
        """Which full profile did this login create or refresh?

        Answered by diffing a ``dws profile list`` snapshot taken BEFORE this
        owner's login against one taken AFTER — never by reading
        ``currentProfile``.

        Why ``currentProfile`` is unusable: it is a single global pointer, and
        a login moves it to whichever account was authorised last (verified on
        this host). With several Relay users on one host, a login by user A
        moves it away from user B, so reading it here would hand A's flow
        somebody else's profile — exactly the identity mix-up this work exists
        to prevent.

        Three rules keep this from mis-attributing a profile:

        * the baseline is read from THIS owner's slot only, so a concurrent
          login by another user cannot change what this diff is measured
          against;
        * ``added`` and ``refreshed`` carry EQUAL weight — when both are
          present the result is ambiguous and ``None`` is returned. Giving
          ``added`` priority meant that when A refreshed their own profile
          while B added a new one, A was reported as B;
        * when the flow observed an identity on stderr, the diff result must
          match it, otherwise ``None``.

        Anything ambiguous returns ``None`` rather than guessing: reporting no
        profile is safe, reporting somebody else's is not.
        """
        try:
            after = await _list_profiles(self.settings)
        except PlatformError:
            return None
        before = self._profile_snapshots.pop(owner_id, None)
        hint = self._identity_hints.pop(owner_id, None)
        if before is None:
            return None
        before_rows = {
            str(row.get("profile") or ""): row for row in before.get("rows") or []
        }
        added: list[str] = []
        refreshed: list[str] = []
        for row in after.get("rows") or []:
            profile = str(row.get("profile") or "")
            if not profile or ":" not in profile:
                continue
            previous = before_rows.get(profile)
            if previous is None:
                added.append(profile)
                continue
            if _profile_row_changed(previous, row):
                refreshed.append(profile)
        if added and refreshed:
            # Both kinds changed during this window: another user logged in at
            # the same time. Neither may win.
            return None
        candidates = added or refreshed
        if len(candidates) != 1:
            # Zero: nothing identifiable changed. Several: ambiguous.
            return None
        resolved = candidates[0]
        if hint is not None and not _profile_matches_hint(resolved, hint):
            # The CLI told us who logged in and it is not this row.
            return None
        return resolved

    async def close(self) -> None:
        """Terminate every in-flight ``dws auth login`` and its drain task.

        Called from the app lifespan's ``finally`` so a shutdown leaves no
        orphan ``dws auth login`` process behind.
        """
        for task in list(self._drain_tasks):
            task.cancel()
        for task in list(self._drain_tasks):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._drain_tasks.clear()
        for flow in list(self._flows.values()):
            await self._terminate(flow.process)
            flow.finished = True
        self._flows.clear()
        self._finished.clear()
        # The per-owner snapshots and hints are keyed by owner, so they must be
        # cleared too — otherwise they accumulate for the life of the process.
        self._profile_snapshots.clear()
        self._identity_hints.clear()
        self._hinted_flows.clear()


def _profile_row_changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Did this login refresh an existing profile row?

    A re-login rewrites the token metadata, so the expiry / login stamps move
    even though the ``profile`` key stays the same.
    """
    for key in ("lastLoginAt", "expiresAt", "refreshExpAt", "status", "lastUsedAt"):
        if str(before.get(key) or "") != str(after.get(key) or ""):
            return True
    return False


async def _list_profiles(settings: Settings) -> dict[str, Any]:
    """Run ``dws profile list`` once, bypassing the resolver's cache."""
    command = settings.dingtalk_dws_command
    env = dws_env(settings)
    proc = await asyncio.create_subprocess_exec(
        command,
        "profile",
        "list",
        "--format",
        "json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout, stderr = await communicate_or_kill(proc, timeout=30)
    if proc.returncode != 0:
        raise PlatformError(
            f"dws profile list 失败: {stderr.decode('utf-8', 'ignore')[:300]}",
            code="dingtalk_dws_profile_list",
        )
    payload = json.loads(stdout.decode("utf-8", "ignore") or "{}")
    rows = payload.get("profiles") or []
    return {
        "current": payload.get("currentProfile"),
        "rows": [row for row in rows if isinstance(row, dict)],
    }


__all__ = [
    "DwsAuthManager",
    "DwsFlow",
    "DwsFlowError",
    "parse_device_url",
    "render_qr_svg",
    "resolve_dws_profile",
    "strip_ansi",
]
