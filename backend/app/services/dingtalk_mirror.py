from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select

from ..config import Settings
from ..db import Database
from ..models import Message, PlatformAccount
from ..platform.base import PlatformError
from ..platform.dingtalk import classify_dws_failure, pick_resolve_keyword, resolve_dws_profile
from ..platform.dws_cli import communicate_or_kill, dws_env
from ..platform.registry import AdapterRegistry
from .events import EventBus
from .ingest import AttachmentData, InboundMessageData, ingest_message

logger = logging.getLogger(__name__)

# Downloaded message resources land under this root. One sub-directory per
# owner: the file name is derived from the message id alone, so two owners
# polling the same chat would otherwise write to the same path and read back
# each other's bytes.
DOWNLOAD_ROOT = ".dws-im-downloads"

# dws prints message times as a Beijing wall-clock string with no offset
# ("2026-12-15 20:03:00"). The CLI always uses this zone regardless of the host
# clock, so the parser must not fall back to the host's local zone.
DINGTALK_TZ = timezone(timedelta(hours=8))

#: Repeated identical failures are logged at most once per this window
#: (5 minutes). First occurrence and every status change always log.
LOG_REPEAT_SECONDS = 300.0


class _LogOnce:
    """Deduplicate repeated identical failure logs.

    Long-lived pollers fail the same way on every cycle (a dead dws login, a
    per-owner cap). Logging each cycle buries the one useful line; this gate
    passes the first occurrence and every signature change immediately, and
    re-logs an unchanged signature at most once per ``ttl`` seconds.
    """

    def __init__(self, ttl: float = LOG_REPEAT_SECONDS, clock: Callable[[], float] | None = None) -> None:
        self.ttl = ttl
        self._clock = clock or time.monotonic
        self._last: tuple[str, float] | None = None

    def reset(self) -> None:
        """Forget the last signature so the next occurrence logs again."""
        self._last = None

    def allow(self, signature: str) -> bool:
        now = self._clock()
        if self._last is None:
            self._last = (signature, now)
            return True
        previous, logged_at = self._last
        if signature != previous or (now - logged_at) >= self.ttl:
            self._last = (signature, now)
            return True
        return False


class DingTalkDwsMirror:
    """Mirror personal DingTalk chats through the authenticated DWS CLI.

    DingTalk group bots only receive @-messages, so normal group media never
    reaches the Stream bot. DWS sees the user's own conversations and can
    download message resources; this poller fills that gap.
    """

    def __init__(self, settings: Settings, db: Database, adapters: AdapterRegistry, bus: EventBus) -> None:
        self.settings = settings
        self.db = db
        self.adapters = adapters
        self.bus = bus
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._owner_id: str | None = None
        self._last_poll: datetime | None = None
        self._owner_open_id = ""
        self._profile = ""
        # Per-owner download directory; see DOWNLOAD_ROOT.
        self._download_dir = DOWNLOAD_ROOT
        # Consecutive failed poll cycles drive the backoff in _loop; the last
        # error text is surfaced in status so the operator sees WHY.
        self._consecutive_failures = 0
        self._last_error = ""
        # Suppresses identical repeated failure lines; reset() after a
        # successful cycle makes the next failure a new episode that logs.
        self._error_log = _LogOnce()
        # Per-conversation failure lines are gated separately (and cleared
        # when that conversation succeeds) so two flapping chats do not
        # alternate signatures and defeat the gate.
        self._conv_error_logs: dict[str, _LogOnce] = {}
        self.status: dict[str, Any] = {"state": "stopped", "detail": "", "polls": 0, "messages": 0}

    async def start(self, owner_id: str) -> None:
        if not self.settings.dingtalk_dws_im_mirror_enabled:
            self.status = {"state": "disabled", "detail": "DINGTALK_DWS_IM_MIRROR_ENABLED=false", "polls": 0, "messages": 0}
            return
        self._owner_id = owner_id
        self._running = True
        self._last_poll = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=24)
        # Owner-scoped: the file name carries no owner, so sharing one directory
        # let concurrent mirrors overwrite each other's downloads.
        self._download_dir = os.path.join(DOWNLOAD_ROOT, str(owner_id))
        Path(self._download_dir).mkdir(parents=True, exist_ok=True)
        self._task = asyncio.create_task(self._loop(), name="dingtalk-dws-im-mirror")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self.status = {**self.status, "state": "stopped"}

    def _backoff_delay(self) -> float:
        """Delay before the next cycle: fixed when healthy, doubling when not.

        The exponent is capped at 6 so the 300s ceiling is actually reachable
        for every interval >= 5s (5 * 2**6 = 320 > 300); capping it lower would
        make the documented ceiling dead code for small intervals.
        """
        base = max(self.settings.dingtalk_dws_im_interval, 5)
        return min(base * (2 ** min(self._consecutive_failures, 6)), 300)

    async def _poll_cycle(self) -> None:
        """One poll + status update (the body of ``_loop``, testable alone)."""
        try:
            _ok, failed = await self._poll_once()
            if failed:
                self._consecutive_failures += 1
                self.status = {
                    **self.status,
                    "state": "running",
                    "detail": f"DWS 个人 IM 轮询中（{failed} 个会话失败）",
                    "failed_conversations": failed,
                    "last_error": self._last_error[:200],
                    "polls": self.status.get("polls", 0) + 1,
                }
                # Left the hard-error state: the next whole-cycle error is a
                # new episode and must log its first occurrence again.
                self._error_log.reset()
            else:
                self._consecutive_failures = 0
                self.status = {
                    **self.status,
                    "state": "running",
                    "detail": "DWS 个人 IM 轮询中",
                    "failed_conversations": 0,
                    "polls": self.status.get("polls", 0) + 1,
                }
                self._error_log.reset()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # A whole-cycle failure (e.g. the conversation list itself failed)
            # is a hard error: nothing was ingested at all.
            signature = f"error:{type(exc).__name__}:{exc}"
            if self._error_log.allow(signature):
                logger.warning("DingTalk DWS IM mirror failed: %s", exc)
            self._consecutive_failures += 1
            self._last_error = str(exc) or exc.__class__.__name__
            self.status = {
                **self.status,
                "state": "error",
                "detail": self._last_error[:300],
                "polls": self.status.get("polls", 0) + 1,
            }

    async def _loop(self) -> None:
        await asyncio.sleep(3)
        while self._running:
            try:
                await self._poll_cycle()
            except asyncio.CancelledError:
                break
            # Back off while failing so a dead dws session is not hammered;
            # capped so recovery is still noticed within a few minutes.
            await asyncio.sleep(self._backoff_delay())

    async def _owner_profile(self) -> str:
        """Resolve this mirror's owner to a full dws profile (cached).

        Every mirror call must be scoped to the owner's own profile: without
        it dws answers as ``currentProfile``, so one user would mirror another
        user's conversations.
        """
        if not self._profile:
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
                    "该账号未绑定钉钉身份，无法镜像个人会话。",
                    code="dingtalk_dws_profile_missing_user",
                )
            self._profile = await resolve_dws_profile(
                self.settings, str(account.platform_user_id or "")
            )
        return self._profile

    async def _poll_once(self) -> tuple[int, int]:
        """Poll every recent conversation; return ``(succeeded, failed)``.

        ``_last_poll`` only advances when **every** conversation succeeded:
        a per-conversation failure would otherwise move the window past the
        messages that failed, losing them permanently. Re-polling the same
        window is safe because ``ingest_message`` dedupes on
        ``(owner_id, platform, platform_msg_id)``.
        """
        assert self._owner_id is not None
        now = datetime.now().astimezone().replace(microsecond=0)
        start = (self._last_poll or now - timedelta(hours=24)) - timedelta(seconds=90)
        start = start.replace(microsecond=0)
        profile = await self._owner_profile()
        conversations = await self._dws_json(
            [
                "chat",
                "+recent-conversations",
                "--start",
                start.isoformat(),
            ],
            profile=profile,
        )
        data = conversations.get("data") if isinstance(conversations.get("data"), dict) else {}
        rows = data.get("conversations") or []
        succeeded = 0
        failed = 0
        for conversation in rows[:30]:
            if not self._running:
                return succeeded, failed
            chat_id = str(conversation.get("conversationId") or "")
            if not chat_id:
                continue
            try:
                await self._sync_conversation(
                    chat_id,
                    str(conversation.get("name") or ""),
                    str(conversation.get("type") or "group"),
                    start,
                )
                succeeded += 1
                self._conv_error_logs.pop(chat_id, None)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                self._last_error = str(exc) or exc.__class__.__name__
                gate = self._conv_error_logs.setdefault(chat_id, _LogOnce())
                if gate.allow(f"{type(exc).__name__}:{exc}"):
                    logger.warning("DingTalk DWS conversation sync failed %s: %s", chat_id, exc)
            await asyncio.sleep(0.1)
        if failed == 0:
            self._last_poll = now
        return succeeded, failed

    async def _sync_conversation(self, chat_id: str, title: str, kind: str, start: datetime) -> None:
        payload = await self._dws_json(
            [
                "chat",
                "+chat-messages",
                "--group",
                chat_id,
                "--start",
                start.isoformat(),
                "--no-reactions",
            ],
            profile=await self._owner_profile(),
        )
        messages = payload.get("messages") or []
        async with self.db.session() as session:
            owner = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.user_id == self._owner_id,
                    PlatformAccount.platform == "dingtalk",
                )
            )
            if owner is None:
                return
            if not self._owner_open_id:
                self._owner_open_id = await self._resolve_owner_open_id(owner)
            for item in reversed(messages):
                if not self._running:
                    return
                message_id = str(item.get("messageId") or "")
                if not message_id:
                    continue
                exists = await session.scalar(
                    select(Message.id).where(
                        Message.owner_id == self._owner_id,
                        Message.platform == "dingtalk",
                        Message.platform_msg_id == message_id,
                    )
                )
                if exists:
                    continue
                sender_id = str(item.get("senderId") or "")
                direction = "outbound" if sender_id and sender_id == self._owner_open_id else "inbound"
                text = str(item.get("text") or "")
                content_type = "text"
                attachments: list[AttachmentData] = []
                refs = item.get("resourceRefs") or []
                image_ref = next(
                    (
                        ref
                        for ref in refs
                        if str(ref.get("contentType") or "").lower() == "image"
                    ),
                    None,
                )
                file_ref = next(
                    (
                        ref
                        for ref in refs
                        if str(ref.get("contentType") or "").lower() == "file"
                        or str(ref.get("resourceIdType") or "").lower() == "fileid"
                    ),
                    None,
                )
                if image_ref:
                    content_type = "image"
                    text = "[图片]"
                    attachment = await self._download_ref(
                        chat_id, message_id, image_ref, f"image-{message_id[:10]}"
                    )
                    if attachment:
                        attachments.append(attachment)
                elif file_ref:
                    content_type = "file"
                    filename = str(file_ref.get("name") or "钉钉文件")
                    text = filename
                    attachment = await self._download_ref(
                        chat_id, message_id, file_ref, filename
                    )
                    if attachment:
                        attachment.filename = filename
                        attachments.append(attachment)
                elif text.startswith("[图片消息]"):
                    content_type = "image"
                    text = "[图片]"
                elif text.startswith("[文件]"):
                    content_type = "file"

                created = self._parse_time(str(item.get("createTime") or ""))
                if direction == "outbound" and await self._has_relay_duplicate(
                    session, chat_id, text, created
                ):
                    continue
                raw = dict(item)
                if title:
                    raw["conversation_title"] = title
                raw["mirror"] = True
                await ingest_message(
                    session,
                    settings=self.settings,
                    bus=self.bus,
                    owner_id=self._owner_id,
                    adapters=self.adapters,
                    data=InboundMessageData(
                        platform="dingtalk",
                        platform_msg_id=message_id,
                        text=text,
                        chat_id=chat_id,
                        chat_type="group" if kind == "group" else "direct",
                        sender_platform_id=sender_id,
                        sender_name=str(item.get("sender") or ("我" if direction == "outbound" else "钉钉用户")),
                        content_type=content_type,
                        direction=direction,
                        platform_created_at=created,
                        raw=raw,
                        attachments=attachments,
                    ),
                )
                self.status = {
                    **self.status,
                    "messages": self.status.get("messages", 0) + 1,
                }

    async def _has_relay_duplicate(
        self,
        session,
        chat_id: str,
        text: str,
        created: datetime | None,
    ) -> bool:
        if not text.strip():
            return False
        normalized = re.sub(r"\s+", "", text)
        rows = (
            await session.scalars(
                select(Message).where(
                    Message.owner_id == self._owner_id,
                    Message.platform == "dingtalk",
                    Message.platform_chat_id == chat_id,
                    Message.direction == "outbound",
                )
            )
        ).all()
        for row in rows:
            if '"mirror"' in (row.raw_json or ""):
                continue
            if re.sub(r"\s+", "", row.text or "") != normalized:
                continue
            if created is None or row.created_at is None:
                return True
            left = row.created_at
            right = created
            if left.tzinfo is None:
                left = left.replace(tzinfo=UTC)
            if right.tzinfo is None:
                right = right.replace(tzinfo=UTC)
            if abs((left - right).total_seconds()) <= 300:
                return True
        return False

    async def _download_ref(
        self, chat_id: str, message_id: str, ref: dict[str, Any], filename: str
    ) -> AttachmentData | None:
        resource_id = str(ref.get("resourceId") or "")
        resource_type = str(ref.get("resourceIdType") or "mediaId")
        if not resource_id:
            return None
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)[:80] or "resource.bin"
        relative = os.path.join(self._download_dir, f"{message_id[:16]}-{safe}")
        payload = await self._dws_json(
            [
                "chat",
                "+messages-resource-download",
                "--resource-id",
                resource_id,
                "--message-id",
                message_id,
                "--open-conversation-id",
                chat_id,
                "--type",
                "fileId" if resource_type.lower() == "fileid" else "mediaId",
                "--output",
                relative,
            ],
            profile=await self._owner_profile(),
        )
        local_path = str(payload.get("localPath") or relative)
        path = Path(local_path)
        if not path.exists():
            return None
        data = path.read_bytes()
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if mime == "application/octet-stream":
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif data.startswith((b"GIF87a", b"GIF89a")):
                mime = "image/gif"
            elif data.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
                mime = "image/webp"
        return AttachmentData(
            filename=filename,
            mime_type=mime,
            size_bytes=len(data),
            platform_file_key=resource_id,
            content=data,
        )

    async def _resolve_owner_open_id(self, owner: PlatformAccount) -> str:
        # ``contact +me`` answers for the profile it is asked about, so it must
        # be scoped: without ``--profile`` it reports ``currentProfile``, i.e.
        # possibly another user's account.
        profile = await self._owner_profile()
        me = await self._dws_json(["contact", "+me"], profile=profile)
        data = me.get("data") if isinstance(me.get("data"), dict) else {}
        keyword = pick_resolve_keyword(
            str(data.get("mobile") or ""),
            str(data.get("name") or ""),
            owner.display_name,
        )
        result = await self._dws_json(
            ["contact", "user", "search", "--query", keyword], profile=profile
        )
        for row in result.get("result") or []:
            if str(row.get("userId") or "") == owner.platform_user_id:
                return str(row.get("openDingTalkId") or "")
        return ""

    async def _dws_json(
        self, args: list[str], *, profile: str | None = None
    ) -> dict[str, Any]:
        """Run a read-only dws query and return its JSON payload.

        Failures are ``PlatformError`` with a *distinguishable* code so the
        mirror path can be classified the same way as the send path (a
        ``RuntimeError`` erased the difference between "not logged in",
        "timed out" and "the CLI is not installed").
        """
        command = self.settings.dingtalk_dws_command
        env = dws_env(self.settings)
        argv = list(args)
        if profile:
            argv += ["--profile", profile]
        argv += ["--format", "json"]
        try:
            proc = await asyncio.create_subprocess_exec(
                command,
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await communicate_or_kill(proc, timeout=45)
        except FileNotFoundError as exc:
            raise PlatformError(
                f"找不到 dws 命令：{command}", code="dingtalk_dws_missing"
            ) from exc
        except asyncio.TimeoutError as exc:
            raise PlatformError(
                "DWS 个人 IM 查询超时",
                code="dingtalk_dws_timeout",
                retryable=True,
            ) from exc
        if proc.returncode != 0:
            detail = (
                stderr.decode("utf-8", "ignore").strip()
                or stdout.decode("utf-8", "ignore").strip()
            )
            code, _message, retryable = classify_dws_failure(detail)
            if code == "dingtalk_dws_not_logged_in":
                raise PlatformError(
                    "DWS 个人 IM 查询失败：dws 未登录或登录态已失效。"
                    "请在「平台配置」页用钉钉扫码重新授权后重试"
                    "（服务器管理员也可以执行 "
                    '$env:DWS_CONFIG_DIR="<DINGTALK_DWS_CONFIG_DIR>"; '
                    "dws auth login --profile <corpId:userId> 重新授权；"
                    "不带 --profile 登录会把 currentProfile 切到新账号；"
                    "不设 DWS_CONFIG_DIR 会登录到默认目录，Relay 读不到新登录态）。"
                    f"（{detail[:400]}）",
                    code=code,
                    retryable=retryable,
                )
            # A send-oriented classification ("dws send failed") is wrong for a
            # read; report the query-specific code instead.
            raise PlatformError(
                f"DWS 个人 IM 查询失败: {detail[:400]}",
                code="dingtalk_dws_im_query",
                retryable=retryable,
            )
        try:
            return json.loads(stdout.decode("utf-8", "ignore").strip() or "{}")
        except ValueError as exc:
            raise PlatformError(
                "DWS 个人 IM 返回非 JSON", code="dingtalk_dws_bad_json"
            ) from exc

    @staticmethod
    def _parse_time(value: str) -> datetime | None:
        """Parse a dws ``createTime`` into an aware datetime.

        dws emits ``"2026-12-15 20:03:00"`` — a Beijing wall-clock string with no
        timezone. Assuming the HOST's local zone (UTC inside the container) put
        every mirrored DingTalk message 8 hours in the future, which then sorted
        above messages Relay had just sent. The zone is fixed to Asia/Shanghai,
        matching what the CLI prints, not to whatever the host happens to be.
        """
        if not value:
            return None
        for text in (value, value.replace(" ", "T")):
            try:
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=DINGTALK_TZ)
                return parsed
            except ValueError:
                continue
        return None
