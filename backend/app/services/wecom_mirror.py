"""Mirror the operator's own WeCom chats through the personal bridge.

Structural sibling of ``dingtalk_mirror``: poll recent conversations, dedupe,
decide direction, ingest. The important difference is that the bridge — not
Relay — owns message identity, so ``msg_id`` is trusted verbatim.

Why a bridge at all: an unverified WeCom tenant has no official user-identity
surface. There is no user token to mint, no session archive to read and no API
that sends "as the operator". The only way in is to read and drive the official
desktop client, which necessarily lives outside Relay.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import Database
from ..models import Message, PlatformAccount, ProcessedEvent
from ..platform.base import PlatformError
from ..platform.registry import AdapterRegistry
from .events import EventBus
from .ingest import AttachmentData, InboundMessageData, ingest_message
from .resilience import platform_gate
from .send import legacy_sent_marker, sent_marker

logger = logging.getLogger(__name__)

# Must match the dedicated PlatformGate entry. Reusing "wecom" would inherit
# the 2.5s official-app-API interval and turn one poll into minutes.
GATE_KEY = "wecom_personal"
OWNER_ACCOUNT_PLATFORM = "wecom"

MAX_CONVERSATIONS = 30
MAX_PAGES = 3
MESSAGE_LIMIT = 50
# Re-read a little before the last poll so a slow bridge cannot skip messages.
OVERLAP_SECONDS = 90

PLACEHOLDERS = {
    "image": "[图片]",
    "file": "[文件]",
    "voice": "[语音]",
    "video": "[视频]",
    "link": "[链接]",
    "system": "[系统消息]",
    "other": "[消息]",
}

CONTENT_TYPES = {"text", "image", "file", "voice", "video", "link", "system"}


class WeComPersonalMirror:
    """Poller for the WeCom personal bridge."""

    platform = "wecom"

    def __init__(
        self,
        settings: Settings,
        db: Database,
        adapters: AdapterRegistry,
        bus: EventBus,
    ) -> None:
        self.settings = settings
        self.db = db
        self.adapters = adapters
        self.bus = bus
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._owner_id: str | None = None
        self._self_id = ""
        self._self_name = ""
        self._last_poll: datetime | None = None
        self._last_event_at: datetime | None = None
        self._capabilities: dict[str, Any] = {}
        self.status: dict[str, Any] = {
            "state": "stopped",
            "detail": "",
            "polls": 0,
            "messages": 0,
            "ambiguous": 0,
        }

    # ------------------------------------------------------------- lifecycle

    async def start(self, owner_id: str) -> None:
        """Start polling. Never raises.

        ``main.py``'s lifespan calls ``realtime.start()`` without a try/except,
        so an exception escaping here would stop the whole application from
        booting — exactly what happens when the bridge is still coming up.
        Every failure is therefore reported through ``status`` instead.
        """
        if not self.settings.wecom_personal_enabled:
            self.status = {
                "state": "disabled",
                "detail": "WECOM_PERSONAL_ENABLED=false",
                "polls": 0,
                "messages": 0,
                "ambiguous": 0,
            }
            return
        self._owner_id = owner_id
        try:
            self_id = await self._ensure_self()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - startup must not propagate
            logger.warning("WeCom personal mirror preflight failed: %s", exc)
            self.status = {
                "state": "error",
                "detail": str(exc)[:300],
                "polls": 0,
                "messages": 0,
                "ambiguous": 0,
            }
            return
        if not self_id:
            return
        self._running = True
        self._last_poll = datetime.now(UTC) - timedelta(hours=24)
        self._task = asyncio.create_task(self._loop(), name="wecom-personal-mirror")
        # The first poll is a few seconds away (warm-up + interval); without
        # this the status reads "stopped" while the poller is already alive.
        self._set_status("starting", "企微个人通道启动中")

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.status = {**self.status, "state": "stopped"}

    @property
    def task_done(self) -> bool:
        return self._task is None or self._task.done()

    def _set_status(self, state: str, detail: str) -> None:
        self.status = {**self.status, "state": state, "detail": detail}

    async def _ensure_self(self) -> str:
        adapter = self.adapters.get("wecom")
        try:
            payload = await platform_gate.idempotent(
                GATE_KEY, lambda: adapter.personal_self()
            )
            capabilities = await platform_gate.idempotent(
                GATE_KEY, lambda: adapter.personal_capabilities(refresh=True)
            )
        except PlatformError as exc:
            if exc.code == "wecom_bridge_logged_out":
                self._set_status(
                    "login_required",
                    "企微客户端未登录，需在通道机重新扫码",
                )
            else:
                self._set_status("reconnecting", exc.message[:300])
            return ""
        userid = str((payload or {}).get("userid") or "").strip()
        if not userid:
            self._set_status("error", "通道桥未返回 userid，无法判定消息方向")
            return ""
        self._self_id = userid
        self._self_name = str(payload.get("name") or "")
        self._capabilities = capabilities if isinstance(capabilities, dict) else {}
        await self._ensure_owner_account(userid, self._self_name)
        return userid

    async def _ensure_owner_account(self, userid: str, name: str) -> None:
        """Bind the operator's own WeCom identity.

        Sending needs ``PlatformAccount.platform_user_id`` to exist, otherwise
        ``_send_context`` raises ``account_missing``. The bridge knows the real
        userid, so bind from there instead of waiting for an inbound message.
        """
        if not self._owner_id:
            return
        async with self.db.session() as session:
            owned = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.user_id == self._owner_id,
                    PlatformAccount.platform == OWNER_ACCOUNT_PLATFORM,
                )
            )
            if owned is not None:
                if not owned.platform_user_id and userid:
                    owned.platform_user_id = userid
                if name and not owned.display_name:
                    owned.display_name = name
                await session.commit()
                await self._backfill_attribution(session)
                return
            taken = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.platform == OWNER_ACCOUNT_PLATFORM,
                    PlatformAccount.platform_user_id == userid,
                )
            )
            if taken is not None:
                # Another local user already owns this handle; do not steal it.
                logger.warning(
                    "WeCom identity %s is already bound to user %s", userid, taken.user_id
                )
                return
            session.add(
                PlatformAccount(
                    user_id=self._owner_id,
                    platform=OWNER_ACCOUNT_PLATFORM,
                    platform_user_id=userid,
                    display_name=name or userid,
                    status="connected",
                )
            )
            await session.commit()
            logger.info("WeCom personal mirror bound operator identity %s", userid)
            await self._backfill_attribution(session)

    async def _backfill_attribution(self, session) -> None:
        """Attribute historical inbound mail to the operator after binding.

        The personal mirror creates the operator's own ``wecom`` account from
        the bridge's ``/v1/self``; messages mirrored before that binding have
        ``sender_user_id = NULL``. Best effort: the mirror must keep polling
        even if the repair fails. Delegates to the shared savepoint-based
        helper so a failure cannot expire the caller's committed ORM objects
        (reviewer T1).
        """
        if not self._owner_id:
            return
        from .people import backfill_all_sender_attribution_best_effort

        await backfill_all_sender_attribution_best_effort(session, context="wecom bridge bind")

    # ------------------------------------------------------------------ loop

    async def _loop(self) -> None:
        await asyncio.sleep(3)
        while self._running:
            try:
                await self._poll_once()
                self.status = {
                    **self.status,
                    "state": "running",
                    "detail": "企微个人通道轮询中",
                    "polls": int(self.status.get("polls") or 0) + 1,
                    "last_event_at": self._last_event_at.isoformat()
                    if self._last_event_at
                    else None,
                }
            except asyncio.CancelledError:
                break
            except PlatformError as exc:
                state = (
                    "login_required"
                    if exc.code == "wecom_bridge_logged_out"
                    else "reconnecting"
                )
                self._set_status(state, exc.message[:300])
                logger.warning("WeCom personal mirror failed: %s", exc.message)
            except Exception as exc:  # noqa: BLE001
                self._set_status("error", str(exc)[:300])
                logger.warning("WeCom personal mirror crashed a cycle: %s", exc)
            await asyncio.sleep(max(int(self.settings.wecom_personal_interval or 8), 5))

    async def _poll_once(self) -> None:
        if not self._owner_id:
            return
        now = datetime.now(UTC)
        since = (self._last_poll or now - timedelta(hours=24)) - timedelta(
            seconds=OVERLAP_SECONDS
        )
        adapter = self.adapters.get("wecom")
        payload = await platform_gate.idempotent(
            GATE_KEY, lambda: adapter.list_personal_conversations(since, limit=MESSAGE_LIMIT)
        )
        conversations = payload.get("items") or []
        for conversation in conversations[:MAX_CONVERSATIONS]:
            if not self._running:
                return
            if not isinstance(conversation, dict):
                continue
            await self._sync_conversation(conversation, since)
            await asyncio.sleep(0)
        self._last_poll = now
        self._last_event_at = now

    async def _sync_conversation(
        self, conversation: dict[str, Any], since: datetime
    ) -> None:
        chat_id = str(conversation.get("chat_id") or "").strip()
        if not chat_id:
            return
        title = str(conversation.get("title") or "").strip()
        chat_type = str(conversation.get("chat_type") or "direct")
        adapter = self.adapters.get("wecom")
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            page = await platform_gate.idempotent(
                GATE_KEY,
                lambda cursor=cursor: adapter.list_personal_messages(
                    chat_id, since, cursor, limit=MESSAGE_LIMIT
                ),
            )
            items = page.get("items") or []
            for raw in items:
                if not self._running:
                    return
                try:
                    await self._ingest_one(raw, chat_id, title, chat_type)
                except PlatformError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "WeCom personal ingest failed for %s: %s", chat_id, exc
                    )
            cursor = page.get("next_cursor")
            if not cursor:
                return

    # --------------------------------------------------------------- ingest

    async def _ingest_one(
        self,
        raw: Any,
        chat_id: str,
        title: str,
        chat_type: str,
    ) -> None:
        if not isinstance(raw, dict):
            return
        msg_id = str(raw.get("msg_id") or "").strip()
        if not msg_id:
            return
        direction = self._direction(raw)
        if direction is None:
            self.status = {
                **self.status,
                "ambiguous": int(self.status.get("ambiguous") or 0) + 1,
            }
            logger.warning(
                "WeCom personal mirror skipped an ambiguous message %s in %s",
                msg_id,
                chat_id,
            )
            return
        kind = str(raw.get("type") or "text").lower()
        content_type = kind if kind in CONTENT_TYPES else "text"
        text = str(raw.get("text") or "")
        if not text:
            text = PLACEHOLDERS.get(kind, PLACEHOLDERS["other"])
        created = self._parse_ts(raw)
        data_raw = dict(raw)
        if title:
            # conversations.py reads this key first when labelling a chat.
            data_raw["conversation_title"] = title
        data_raw["mirror"] = True

        async with self.db.session() as session:
            if await self._message_exists(session, msg_id):
                return
            if await self._sent_marker_exists(session, msg_id):
                return
            if (
                direction == "outbound"
                and self._needs_fuzzy_dedupe()
                and await self._has_relay_duplicate(session, chat_id, text, created)
            ):
                return
            await ingest_message(
                session,
                settings=self.settings,
                bus=self.bus,
                owner_id=self._owner_id or "",
                adapters=self.adapters,
                data=InboundMessageData(
                    platform="wecom",
                    platform_msg_id=msg_id,
                    text=text,
                    chat_id=chat_id,
                    chat_type=chat_type if chat_type in {"direct", "group"} else "direct",
                    sender_platform_id=str(raw.get("sender_id") or "") or None,
                    sender_name=str(raw.get("sender_name") or "")
                    or ("我" if direction == "outbound" else "企微用户"),
                    content_type=content_type,
                    direction=direction,
                    platform_created_at=created,
                    raw=data_raw,
                    attachments=self._attachments(raw, msg_id),
                ),
            )
        self.status = {
            **self.status,
            "messages": int(self.status.get("messages") or 0) + 1,
        }

    def _direction(self, raw: dict[str, Any]) -> str | None:
        """Decide inbound/outbound, or None when it cannot be decided.

        Never defaults to inbound: a misclassified outbound message would fire
        the auto-reply rules at the operator's own message and loop.
        """
        if raw.get("is_self") is True:
            return "outbound"
        sender = str(raw.get("sender_id") or "").strip()
        if self._self_id and sender == self._self_id:
            return "outbound"
        if not sender:
            return None
        return "inbound"

    def _parse_ts(self, raw: dict[str, Any]) -> datetime | None:
        if str(raw.get("ts_precision") or "ms") == "batch":
            # Batched timestamps are not per-message; faking one would reorder
            # history, so let ingest fall back to arrival time.
            return None
        value = str(raw.get("ts") or "")
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    def _attachments(self, raw: dict[str, Any], msg_id: str) -> list[AttachmentData]:
        base = (self.settings.wecom_personal_base_url or "").strip().rstrip("/")
        out: list[AttachmentData] = []
        for resource in raw.get("resources") or []:
            if not isinstance(resource, dict):
                continue
            resource_id = str(resource.get("resource_id") or "").strip()
            if not resource_id:
                continue
            kind = str(resource.get("kind") or "file")
            # mime is left as octet-stream on purpose: files.ensure_ready sniffs
            # the real type on the lazy-download path, which is the only path
            # that ever sees the bytes.
            out.append(
                AttachmentData(
                    filename=str(resource.get("filename") or f"{kind}-{resource_id}"),
                    mime_type="application/octet-stream",
                    size_bytes=int(resource.get("size") or 0),
                    platform_file_key=resource_id,
                    source_url=(
                        f"{base}/v1/messages/{quote(msg_id, safe='')}"
                        f"/resources/{quote(resource_id, safe='')}"
                    )
                    if base
                    else None,
                    content=None,
                )
            )
        return out

    # ------------------------------------------------------------- dedupe

    def _needs_fuzzy_dedupe(self) -> bool:
        """Fuzzy dedupe only when the bridge cannot promise a stable receipt."""
        return self._capabilities.get("send_receipt") is False

    async def _message_exists(self, session: AsyncSession, msg_id: str) -> bool:
        found = await session.scalar(
            select(Message.id).where(
                Message.owner_id == self._owner_id,
                Message.platform == "wecom",
                Message.platform_msg_id == msg_id,
            )
        )
        return found is not None

    async def _sent_marker_exists(self, session: AsyncSession, msg_id: str) -> bool:
        """Whether Relay itself sent this message (either marker spelling).

        The writer is owner-scoped (``sent:{owner}:{msg}``, see
        ``services/send.sent_marker``); the pre-R-08 rows used
        ``sent:{msg}``. Querying only the legacy form meant the echo of a
        message Relay had just sent looked like a brand-new inbound message.
        """
        found = await session.scalar(
            select(ProcessedEvent.id).where(
                ProcessedEvent.platform == "wecom",
                ProcessedEvent.event_id.in_(
                    [
                        sent_marker(self._owner_id or "", msg_id),
                        legacy_sent_marker(msg_id),
                    ]
                ),
            )
        )
        return found is not None

    async def _has_relay_duplicate(
        self,
        session: AsyncSession,
        chat_id: str,
        text: str,
        created: datetime | None,
    ) -> bool:
        """Skip an outbound echo Relay already recorded under a different id."""
        if not text.strip():
            return False
        normalized = "".join(text.split())
        rows = (
            await session.scalars(
                select(Message).where(
                    Message.owner_id == self._owner_id,
                    Message.platform == "wecom",
                    Message.platform_chat_id == chat_id,
                    Message.direction == "outbound",
                )
            )
        ).all()
        for row in rows:
            if '"mirror"' in (row.raw_json or ""):
                continue
            if "".join((row.text or "").split()) != normalized:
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


__all__ = ["WeComPersonalMirror"]
