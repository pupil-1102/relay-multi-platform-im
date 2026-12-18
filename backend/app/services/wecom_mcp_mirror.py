"""Mirror the operator's WeCom chats through the official MCP 「消息」 capability.

This is the receive half of the MCP integration: ``chat_messages_list`` returns
both the member's own messages and the peer's, so Relay can ingest a personal
chat without the aibot WebSocket (which only sees conversations the *bot* is in).

Verified on the live deployment:
  * ``message_aibot_sessions_list`` -> [{chat_id, chat_name, chat_type}]
  * ``chat_messages_list`` -> messages with ``userid`` / ``user_name`` /
    ``send_time`` / ``msg_type`` / ``text.content``
  * a peer message (测试壬, 22:05) shows up with the peer's own opaque userid,
    which is exactly how a message from the authorised member is distinguished.

Two quirks drive the implementation:

**No msgid.** The MCP list does not return a message id, so dedupe uses a
deterministic key derived from (chat_id, sender, send_time, msg_type, content).
The same message re-read in a later poll yields the same key, so the second
read is skipped.

**Opaque chat ids.** MCP addresses a conversation by ``woswjTest…``; Relay stores
the member userid (``TestUserB``) as ``platform_chat_id``. Single chats are keyed
session -> member userid (via the WeCom directory name -> userid), groups by
their group id.

**New private chats are not in the bot's session list.**
``message_aibot_sessions_list`` only returns the bot's most recent (max 20)
conversations — a private chat between two colleagues that the bot was never
part of does not appear there (2026-12-18: only 3 stale sessions, while 测试庚 had
11 messages in a private chat with the operator). The fix: ``chat_messages_list``
accepts a member's **opaque MCP userid** as the single-chat ``chat_id`` (a plain
directory userid gets 40073). Member pairs (opaque userid <-> display name) are
harvested from every message the poller reads — group messages included — and
the poll set is: bot sessions + groups from ``chat_groups_list`` + every known
member's single chat. A newly discovered conversation is backfilled over the
last 6 days (MCP refuses windows older than 7 days with 850016), then only read
from the previous poll onward.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import Database
from ..models import Message, PlatformAccount, ProcessedEvent
from ..platform.base import PlatformError
from ..platform.registry import AdapterRegistry
from .events import EventBus
from .ingest import AttachmentData, InboundMessageData, ingest_message
from .send import legacy_sent_marker, sent_marker

logger = logging.getLogger(__name__)

GATE_KEY = "wecom_mcp"
OWNER_ACCOUNT_PLATFORM = "wecom"

#: MCP only serves the last 7 days. Poll a little less than that so a restart
#: never asks for a window the server will reject.
MAX_WINDOW_DAYS = 7
#: Re-read a little before the last poll so a slow cycle cannot skip a message.
OVERLAP_SECONDS = 120
LIMIT_PAGES = 3
#: Bound on conversations polled per cycle: sessions + groups + known single
#: chats. Each conversation costs one MCP call (usually one page).
MAX_POLL_CHATS = 40
#: A single chat discovered from a group (never in the bot's session list) is
#: polled on a slower cadence than the bot's own sessions: there can be a
#: handful of them and each poll costs an MCP call. 15s still delivers a peer
#: reply well within one UI refresh.
SINGLE_CHAT_POLL_SECONDS = 15
#: chat_groups_list is one more call per cycle; new groups appear rarely, so
#: refresh the group set once a minute instead of every 10s tick.
GROUPS_REFRESH_SECONDS = 60

CONTENT_TYPES = {"text", "image", "file", "voice", "video", "link", "system"}
PLACEHOLDERS = {
    "image": "[图片]",
    "file": "[文件]",
    "voice": "[语音]",
    "video": "[视频]",
    "link": "[链接]",
    "system": "[系统消息]",
    "other": "[消息]",
}


def _mcp_time(value: datetime) -> str:
    """Format a datetime the way chat_messages_list expects (Beijing, naive).

    MCP speaks Beijing wall-clock time. Relay stores UTC, so convert before
    formatting — a naive UTC string would silently look 8 hours in the past.
    """
    return (value.astimezone(UTC) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


class WeComMcpMirror:
    """Poller for the official MCP 「消息」 capability (receive half)."""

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
        #: MCP userid of the authorised member (the operator). A message whose
        #: sender equals this is outbound; anyone else is inbound.
        self._self_id = ""
        self._self_name = ""
        self._last_poll: datetime | None = None
        #: session chat_id -> Relay chat key (member userid / group id)
        self._chat_keys: dict[str, str] = {}
        #: session chat_id -> chat_type
        self._chat_types: dict[str, str] = {}
        #: session chat_id -> chat_name (the peer's display name for a 1:1)
        self._chat_names: dict[str, str] = {}
        #: session chat_id -> last time it was synced (newly discovered chats
        #: are backfilled over the last 6 days; known ones only from the
        #: previous poll minus the overlap window).
        self._chat_last_sync: dict[str, datetime] = {}
        #: Last poll in which we refreshed member pairs via discovery.
        self._members_refreshed_at: datetime | None = None
        #: Last time chat_groups_list was refreshed (throttled).
        self._groups_refreshed_at: datetime | None = None
        self.status: dict[str, Any] = {
            "state": "stopped",
            "detail": "",
            "polls": 0,
            "messages": 0,
        }

    def _directory(self):
        from .wecom_mcp_members import shared_directory

        return shared_directory()

    # ------------------------------------------------------------- lifecycle

    async def start(self, owner_id: str) -> None:
        """Start polling. Never raises (lifespan must keep booting)."""
        from . import wecom_mcp

        if not self.settings.wecom_mcp_enabled:
            self.status = {
                "state": "disabled",
                "detail": "未配置 WECOM_MCP_API_KEY",
                "polls": 0,
                "messages": 0,
            }
            return
        self._owner_id = owner_id
        try:
            await self._ensure_self()
        except Exception as exc:  # noqa: BLE001 - startup must not propagate
            logger.warning("WeCom MCP mirror preflight failed: %s", exc)
            self.status = {
                "state": "error",
                "detail": str(exc)[:300],
                "polls": 0,
                "messages": 0,
            }
            return
        if not self._self_id:
            return
        self._running = True
        self._last_poll = datetime.now(UTC) - timedelta(hours=6)
        self._task = asyncio.create_task(self._loop(), name="wecom-mcp-mirror")
        self.status = {**self.status, "state": "starting", "detail": "企微 MCP 轮询启动中"}
        _ = wecom_mcp  # imported for side-effect-free module check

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

    async def _ensure_self(self) -> str:
        """Resolve the authorised member: the MCP identity context names them."""
        from . import wecom_mcp

        try:
            sessions = await wecom_mcp.list_sessions(self.settings)
        except PlatformError as exc:
            if exc.code in {"wecom_mcp_unconfigured", "wecom_mcp_850001"}:
                self.status = {**self.status, "state": "error", "detail": exc.message[:300]}
                return ""
            raise
        self._remember_sessions(sessions)
        self._self_id, self._self_name = await wecom_mcp.authorised_identity(self.settings)
        if not self._self_id:
            self.status = {
                **self.status,
                "state": "error",
                "detail": "未能确定企微授权成员身份",
            }
            return ""
        # The authorised member's own opaque userid is a valid single-chat
        # chat_id too; recording it makes the self-chat pollable and gives the
        # display-name index one more anchor.
        if self._self_name:
            self._directory().remember_member(self._self_id, self._self_name)
        await self._load_known_members()
        await self._ensure_owner_account(self._self_id, self._self_name)
        return self._self_id

    async def _load_known_members(self) -> None:
        """Rebuild the opaque-id <-> display-name pairs from Relay's own rows.

        A restart empties every in-process cache; the messages table still has
        the ``wecom_mcp`` rows that recorded ``userid``/``user_name`` per
        message and ``mcp_chat_id`` per conversation. Reading them costs one
        query and lets a restarted mirror poll known single chats immediately
        instead of waiting for a session list that never contains them.
        """
        if self.db is None:
            return
        try:
            async with self.db.session() as session:
                rows = (
                    await session.execute(
                        select(
                            Message.platform_chat_id,
                            Message.chat_type,
                            Message.raw_json,
                        ).where(
                            Message.platform == "wecom",
                            Message.raw_json.like("%wecom_mcp%"),
                        )
                    )
                ).all()
        except Exception:  # noqa: BLE001 - best effort, never blocks startup
            logger.warning("WeCom MCP member directory could not load known rows", exc_info=True)
            return
        directory = self._directory()
        for chat_key, chat_type, raw_json in rows:
            try:
                raw = json.loads(raw_json or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            mcp_chat_id = str(raw.get("mcp_chat_id") or "").strip()
            sender_id = str(raw.get("userid") or "").strip()
            sender_name = str(raw.get("user_name") or "").strip()
            if sender_id and sender_name:
                directory.remember_member(sender_id, sender_name)
            if not mcp_chat_id:
                continue
            # Rows keyed by the opaque id itself are groups (or a self-chat
            # recorded under the opaque id); rows keyed by a member userid are
            # single chats whose peer opaque id lives in raw.mcp_chat_id.
            key = str(chat_key or "").strip()
            if chat_type == "group":
                directory.remember_chat(key or mcp_chat_id, "", "group")
                self._chat_types.setdefault(key or mcp_chat_id, "group")
                self._chat_names.setdefault(key or mcp_chat_id, "")
                continue
            peer_name = str(raw.get("conversation_title") or "").strip()
            if not peer_name and sender_id == mcp_chat_id:
                peer_name = sender_name
            if not peer_name:
                peer_name = directory.name_for(mcp_chat_id)
            if peer_name:
                directory.remember_member(mcp_chat_id, peer_name)
                self._chat_names.setdefault(mcp_chat_id, peer_name)
            self._chat_types.setdefault(mcp_chat_id, "direct")

    async def _ensure_owner_account(self, userid: str, name: str) -> None:
        if not self._owner_id:
            return
        async with self.db.session() as session:
            owned = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.user_id == self._owner_id,
                    PlatformAccount.platform == OWNER_ACCOUNT_PLATFORM,
                )
            )
            filled_handle = False
            if owned is not None:
                if not owned.platform_user_id and userid:
                    owned.platform_user_id = userid
                    filled_handle = True
            await session.commit()
        if filled_handle:
            # A previously empty handle just got bound: historical inbound rows
            # sent by this member can now be attributed (R3). Must run after the
            # account commit and outside the session block above; best-effort so
            # a repair failure never stops the mirror poll loop.
            await self._backfill_attribution()

    async def _backfill_attribution(self) -> None:
        """Best-effort repair of historical sender attribution (R3).

        Uses its own short-lived session and the shared savepoint helper; a
        repair failure logs a warning and never stops the mirror poll loop.
        """
        from .people import backfill_all_sender_attribution_best_effort

        try:
            async with self.db.session() as session:
                await backfill_all_sender_attribution_best_effort(
                    session, context="wecom mcp owner bind"
                )
        except Exception:  # noqa: BLE001 - mirror loop must keep running
            logger.warning("Sender attribution backfill after MCP owner bind failed", exc_info=True)

    def _remember_sessions(self, sessions: list[dict[str, Any]]) -> None:
        """Cache session chat_type and chat_name (the title shown in the inbox)

        and feed the shared MCP member directory: a single-chat session row's
        ``chat_id`` is the peer's opaque userid and ``chat_name`` is the peer's
        display name, so the pair is directly usable for sending back.
        """
        directory = self._directory()
        for item in sessions:
            chat_id = str(item.get("chat_id") or "").strip()
            if not chat_id:
                continue
            raw_type = str(item.get("chat_type") or "single")
            chat_type = "group" if raw_type == "group" else "direct"
            self._chat_types[chat_id] = chat_type
            name = str(item.get("chat_name") or "").strip()
            if name:
                self._chat_names[chat_id] = name
            directory.remember_chat(chat_id, name, raw_type)

    async def _chat_key(self, session_id: str) -> str:
        """Relay conversation key: the peer's userid for a 1:1, the session id for a group.

        The personal chat and Relay's other threads for the same member must end
        up in ONE conversation, otherwise a message Relay sends (recorded under
        the member userid) and the same message read back by the mirror (under
        the opaque MCP id) would show as two conversations and never dedupe.

        The session's ``chat_name`` is the peer's display name; the directory
        turns that into the userid. A single chat discovered directly by the
        member's opaque userid (never in the bot's session list) gets its name
        from the shared member directory. Falls back to the opaque id when the
        directory is unavailable, so nothing is ever dropped.
        """
        if self._chat_types.get(session_id) == "group":
            return session_id
        cached = self._chat_keys.get(session_id)
        if cached:
            return cached
        name = self._chat_names.get(session_id, "")
        if not name:
            # A single chat polled by the member's opaque userid: the pair was
            # learned from group messages or a previous poll.
            name = self._directory().name_for(session_id)
            if name:
                self._chat_names[session_id] = name
        if name:
            userid = await self._userid_for_name(name)
            if userid:
                self._chat_keys[session_id] = userid
                return userid
        self._chat_keys[session_id] = session_id
        return session_id

    async def _userid_for_name(self, name: str) -> str:
        """Display name -> userid via the app API (empty when unavailable)."""
        if not name:
            return ""
        adapter = self.adapters.get("wecom")
        helper = getattr(adapter, "member_userid_by_name", None)
        if helper is None:
            return ""
        try:
            return await helper(name)  # type: ignore[misc,no-any-return]
        except Exception:  # noqa: BLE001
            return ""

    # ----------------------------------------------------------------- loop

    async def _loop(self) -> None:
        await asyncio.sleep(3)
        while self._running:
            try:
                await self._poll_once()
                self.status = {
                    **self.status,
                    "state": "running",
                    "detail": "企微 MCP 轮询中",
                    "polls": int(self.status.get("polls") or 0) + 1,
                    "last_event_at": datetime.now(UTC).isoformat(),
                }
            except asyncio.CancelledError:
                break
            except PlatformError as exc:
                self.status = {
                    **self.status,
                    "state": "reconnecting",
                    "detail": exc.message[:300],
                }
                logger.warning("WeCom MCP mirror failed: %s", exc.message)
            except Exception as exc:  # noqa: BLE001
                self.status = {**self.status, "state": "error", "detail": str(exc)[:300]}
                logger.warning("WeCom MCP mirror crashed a cycle: %s", exc)
            await asyncio.sleep(max(int(self.settings.wecom_mcp_interval or 10), 5))

    async def _poll_once(self) -> None:
        if not self._owner_id or not self._self_id:
            return
        from . import wecom_mcp
        from .wecom_mcp_members import DISCOVERY_WINDOW_DAYS, MAX_DISCOVERY_GROUPS

        now = datetime.now(UTC)
        sessions = await wecom_mcp.list_sessions(self.settings)
        self._remember_sessions(sessions)

        directory = self._directory()
        targets: list[str] = []
        seen: set[str] = set()

        def _add(chat_id: str) -> None:
            cid = (chat_id or "").strip()
            if cid and cid not in seen:
                seen.add(cid)
                targets.append(cid)

        for item in sessions[:30]:
            _add(str(item.get("chat_id") or ""))

        # Groups can hold members the bot never chatted with; chat_groups_list
        # is the read-only way to find them (the session list only knows the
        # bot's own recent conversations). A failure here must not stop the
        # session polling below. Refreshed once a minute: groups rarely change.
        last_groups = self._groups_refreshed_at
        if last_groups is None or (now - last_groups).total_seconds() >= GROUPS_REFRESH_SECONDS:
            try:
                groups = await self._list_recent_groups(
                    now, DISCOVERY_WINDOW_DAYS, MAX_DISCOVERY_GROUPS
                )
            except PlatformError as exc:
                groups = []
                logger.warning("WeCom MCP chat_groups_list failed: %s", exc.message)
            self._groups_refreshed_at = now
        else:
            groups = [
                {"chat_id": gid, "chat_name": self._chat_names.get(gid, "")}
                for gid in sorted(directory.group_chat_ids)
            ]
        for group in groups:
            gid = str(group.get("chat_id") or "").strip()
            if not gid:
                continue
            title = str(group.get("chat_name") or "").strip()
            self._chat_types[gid] = "group"
            if title:
                self._chat_names.setdefault(gid, title)
            directory.remember_chat(gid, title, "group")
            _add(gid)

        # Every known member's single chat, addressed by the member's opaque
        # MCP userid. This is the half that was missing: a private chat that
        # is not in the bot's session list was never polled at all.
        group_ids = directory.group_chat_ids
        session_ids = {str(item.get("chat_id") or "") for item in sessions[:30]}
        for member_id in sorted(directory.single_chat_ids):
            if member_id in group_ids or self._chat_types.get(member_id) == "group":
                continue
            if member_id in session_ids:
                continue  # already in the every-cycle set
            last = self._chat_last_sync.get(member_id)
            if last is not None and (now - last).total_seconds() < SINGLE_CHAT_POLL_SECONDS:
                continue
            _add(member_id)

        for session_id in targets[:MAX_POLL_CHATS]:
            if not self._running:
                return
            await self._sync_session_safe(session_id, now)
            await asyncio.sleep(0)

        self._last_poll = now

    async def _list_recent_groups(
        self, now: datetime, window_days: int, max_groups: int
    ) -> list[dict[str, Any]]:
        """Recent group conversations from the MCP group list (read-only)."""
        from . import wecom_mcp

        begin = _mcp_time(now - timedelta(days=window_days))
        end = _mcp_time(now)
        chats: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(2):
            args: dict[str, Any] = {"begin_time": begin, "end_time": end}
            if cursor:
                args["cursor"] = cursor
            page = await wecom_mcp.call_tool(self.settings, "chat_groups_list", args)
            chats.extend(item for item in page.get("chats") or [] if isinstance(item, dict))
            if not page.get("has_more"):
                break
            cursor = str(page.get("next_cursor") or "")
            if not cursor:
                break
        return chats[:max_groups]

    async def _sync_session_safe(self, session_id: str, now: datetime) -> None:
        """Sync one conversation; a failure must not abort the whole poll."""
        try:
            await self._sync_session(session_id, now)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("WeCom MCP sync failed for %s: %s", session_id, exc)
            return
        self._chat_last_sync[session_id] = now

    async def _sync_session(self, session_id: str, now: datetime) -> None:
        from . import wecom_mcp
        from .wecom_mcp_members import DISCOVERY_WINDOW_DAYS

        oldest = now - timedelta(days=MAX_WINDOW_DAYS - 1)
        last = self._chat_last_sync.get(session_id)
        if last is None:
            # First time this conversation is polled: a private chat can
            # already contain messages Relay never saw (the session list never
            # had it), so backfill 6 days (MCP rejects >7 days with 850016).
            start = now - timedelta(days=DISCOVERY_WINDOW_DAYS)
        else:
            start = last - timedelta(seconds=OVERLAP_SECONDS)
        since = max(start, oldest)
        cursor = None
        for _ in range(LIMIT_PAGES):
            page = await wecom_mcp.list_messages(
                self.settings,
                chat_id=session_id,
                begin=_mcp_time(since),
                end=_mcp_time(now),
                cursor=cursor,
            )
            messages = [raw for raw in (page.get("messages") or []) if isinstance(raw, dict)]
            # Learn every (opaque userid, display name) pair in this page BEFORE
            # ingesting anything: _chat_key needs the peer's display name to
            # key a single chat by the member's directory userid, and the pair
            # may appear on any message in the page (not necessarily the first).
            for raw in messages:
                self._directory().remember_member(raw.get("userid"), raw.get("user_name"))
            for raw in messages:
                if not self._running:
                    return
                try:
                    await self._ingest_one(session_id, raw)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("WeCom MCP ingest failed for %s: %s", session_id, exc)
            if not page.get("has_more"):
                return
            cursor = page.get("next_cursor")
            if not cursor:
                return

    # --------------------------------------------------------------- ingest

    #: Media message kinds whose ``{media_id}`` block we download and attach.
    MEDIA_KINDS = ("image", "file", "voice", "video")

    @classmethod
    def _media_info(cls, raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """(media kind, media dict) for a media message, or ("", {}).

        Verified live 2026-12-18: an image message is
        ``{"msg_type": "image", "image": {"media_id": "…"}}``. The bytes are
        fetched separately with the MCP tool ``message_files_get`` (there is
        no URL in the list response).
        """
        for key in cls.MEDIA_KINDS:
            value = raw.get(key)
            if isinstance(value, dict) and str(value.get("media_id") or "").strip():
                return key, value
        return "", {}

    @classmethod
    def _media_id(cls, raw: dict[str, Any]) -> str:
        _kind, media = cls._media_info(raw)
        return str(media.get("media_id") or "").strip()

    async def _media_attachment(
        self, raw: dict[str, Any], kind: str
    ) -> AttachmentData | None:
        """Download one MCP media message to bytes, or return a PENDING placeholder.

        A failed download must NOT be treated as "no attachment": the PENDING
        FileRecord (keyed ``wecom_mcp_media:<media_id>``) lets the generic
        ``files.ensure_ready`` path retry through ``WeComAdapter.download_file``
        later. The placeholder is also what marks an image message as a
        previewable attachment in the UI (``MessageItem`` keys on
        ``mime_type.startswith("image/")``), so an image whose bytes failed to
        download still shows up and can be retried by opening it.
        """
        from . import wecom_mcp

        media_kind, media = self._media_info(raw)
        media_id = str(media.get("media_id") or "").strip()
        if not media_id:
            return None
        declared_name = str(
            media.get("file_name") or media.get("filename") or media.get("name") or ""
        ).strip()
        media_type = str(media.get("media_type") or media_kind or kind or "").lower()
        filename = declared_name or f"wecom-{media_type or 'media'}-{media_id[:12]}"
        platform_file_key = wecom_mcp.media_file_key(media_id)
        try:
            fetched = await wecom_mcp.fetch_media(self.settings, media_id)
        except Exception:  # noqa: BLE001 - network AND platform errors
            logger.warning(
                "WeCom MCP media download failed media=%s; keeping PENDING",
                media_id[:24],
                exc_info=True,
            )
            return AttachmentData(
                filename=filename,
                # Previewability is decided from mime_type before the bytes
                # exist; a PENDING image must still say image/.
                mime_type=wecom_mcp.media_mime_hint(media_type, filename),
                size_bytes=0,
                platform_file_key=platform_file_key,
                content=None,
            )
        return AttachmentData(
            filename=fetched.filename or filename,
            mime_type=fetched.mime_type,
            size_bytes=len(fetched.data),
            platform_file_key=platform_file_key,
            content=fetched.data,
        )

    async def _ingest_one(self, session_id: str, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        sender_id = str(raw.get("userid") or "").strip()
        sender_name = str(raw.get("user_name") or "").strip()
        direction = "outbound" if sender_id == self._self_id else "inbound"
        kind = str(raw.get("msg_type") or "text").lower()
        content_type = kind if kind in CONTENT_TYPES else "text"
        text = str(((raw.get("text") or {}) if isinstance(raw.get("text"), dict) else {}).get("content") or "")
        if not text:
            text = PLACEHOLDERS.get(kind, PLACEHOLDERS["other"])
        created = self._parse_time(raw.get("send_time"))
        msg_id = self._stable_id(session_id, raw, text)
        media_kind, media = self._media_info(raw)
        media_id = str(media.get("media_id") or "").strip()

        chat_key = await self._chat_key(session_id)
        if not chat_key:
            logger.warning("WeCom MCP mirror skipped %s: no Relay chat key", msg_id)
            return

        chat_type = self._chat_types.get(session_id, "direct")
        data_raw = {
            "mcp_chat_id": session_id,
            "mirror": True,
            "source": "wecom_mcp",
            "userid": sender_id,
            "user_name": sender_name,
            "send_time": raw.get("send_time"),
            "msg_type": kind,
        }
        if media_kind and media:
            # Keep the media block (media_id / file_name …): it is the only
            # handle for message_files_get and for retrying a failed download.
            data_raw[media_kind] = media
        title = self._chat_names.get(session_id, "")
        if title:
            # conversations.py prefers this key when labelling a chat.
            data_raw["conversation_title"] = title

        attachments: list[AttachmentData] = []
        if media_id and media_kind:
            attachment = await self._media_attachment(raw, kind)
            if attachment is not None:
                attachments.append(attachment)

        async with self.db.session() as session:
            if await self._exists(session, msg_id):
                return
            if media_id:
                legacy_id = self._stable_id_legacy(session_id, raw, text)
                legacy = await self._find_row(session, legacy_id)
                if legacy is not None:
                    # Mirrored before media was stored: upgrade the row in
                    # place (new dedupe id + raw media block + FileRecord)
                    # instead of leaving a duplicate behind.
                    await self._upgrade_legacy_row(
                        session, legacy, raw, kind, msg_id, media_id
                    )
                    await session.commit()
                    return
            if (
                direction == "outbound"
                and await self._relay_duplicate(session, chat_key, text, created)
            ):
                # Relay sent this itself (via MCP message_send, which returns no
                # msgid). Re-reading it into a second row would show every sent
                # message twice and, worse, re-fire auto-reply rules.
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
                    chat_id=chat_key,
                    chat_type=chat_type,
                    sender_platform_id=sender_id or None,
                    sender_name=sender_name or ("我" if direction == "outbound" else "企微用户"),
                    content_type=content_type,
                    direction=direction,
                    platform_created_at=created,
                    raw=data_raw,
                    attachments=attachments,
                ),
            )
        self.status = {**self.status, "messages": int(self.status.get("messages") or 0) + 1}

    async def _upgrade_legacy_row(
        self,
        session: AsyncSession,
        row: Message,
        raw: dict[str, Any],
        kind: str,
        msg_id: str,
        media_id: str,
    ) -> None:
        """Repair a media row mirrored before the media id was kept.

        The old deterministic id hashed only (chat, sender, time, type, text),
        so two images sent the same second collided and the media id was lost.
        Re-reading the message now yields the new id; this rewrites the old row
        in place (no duplicate) and downloads the attachment when missing.
        """
        from ..models import FileRecord, FileStatus
        from .files import save_bytes

        media_kind, media = self._media_info(raw)
        try:
            existing_raw = json.loads(row.raw_json or "{}")
        except (TypeError, ValueError):
            existing_raw = {}
        if not isinstance(existing_raw, dict):
            existing_raw = {}
        existing_raw.pop("legacy_msg_id", None)
        existing_raw["legacy_msg_id"] = row.platform_msg_id
        if media_kind and media:
            existing_raw[media_kind] = media
        existing_raw["msg_type"] = kind or existing_raw.get("msg_type") or "image"
        row.raw_json = json.dumps(existing_raw, ensure_ascii=False, default=str)
        row.platform_msg_id = msg_id
        if media_kind and row.content_type != media_kind:
            row.content_type = media_kind

        attachment = await self._media_attachment(raw, kind)
        if attachment is None or not media_kind:
            return
        file_key = attachment.platform_file_key
        known = await session.scalar(
            select(FileRecord.id).where(
                FileRecord.message_id == row.id,
                FileRecord.platform_file_key == file_key,
            )
        )
        if known is not None:
            return
        record = FileRecord(
            owner_id=row.owner_id,
            message_id=row.id,
            platform="wecom",
            platform_file_key=file_key,
            filename=attachment.filename,
            mime_type=attachment.mime_type,
            size_bytes=attachment.size_bytes,
            download_status=FileStatus.PENDING,
        )
        if attachment.content is not None:
            try:
                storage_key, digest, size = save_bytes(
                    self.settings, attachment.content, attachment.filename
                )
                record.storage_key = storage_key
                record.sha256 = digest
                record.size_bytes = size
                record.download_status = FileStatus.READY
            except (OSError, ValueError) as exc:
                logger.warning(
                    "Failed to store MCP media %s: %s", attachment.filename, exc
                )
                record.download_status = FileStatus.FAILED
        session.add(record)

    async def _find_row(self, session: AsyncSession, msg_id: str) -> Message | None:
        return await session.scalar(
            select(Message).where(
                Message.owner_id == self._owner_id,
                Message.platform == "wecom",
                Message.platform_msg_id == msg_id,
            )
        )

    def _stable_id(self, session_id: str, raw: dict[str, Any], text: str) -> str:
        """Deterministic message id (the MCP list exposes no msgid).

        Hashes the fields that identify a message, so a re-read in the next
        poll produces the same id and dedupe drops it. Includes the session id
        so an identical text in two chats never collides. A media message also
        hashes its ``media_id``: two images sent within the same second have
        the same placeholder text and would otherwise collide (and the second
        one would be silently dropped).
        """
        payload_obj: dict[str, Any] = {
            "c": session_id,
            "u": str(raw.get("userid") or ""),
            "t": str(raw.get("send_time") or ""),
            "m": str(raw.get("msg_type") or ""),
            "x": text,
        }
        media_id = self._media_id(raw)
        if media_id:
            payload_obj["i"] = media_id
        payload = json.dumps(payload_obj, ensure_ascii=False, sort_keys=True)
        return "mcp-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]

    def _stable_id_legacy(self, session_id: str, raw: dict[str, Any], text: str) -> str:
        """Pre-media dedupe id (same fields minus ``media_id``).

        Only used to recognise rows mirrored before the media block was kept;
        such a row is upgraded in place (see ``_upgrade_legacy_row``).
        """
        payload = json.dumps(
            {
                "c": session_id,
                "u": str(raw.get("userid") or ""),
                "t": str(raw.get("send_time") or ""),
                "m": str(raw.get("msg_type") or ""),
                "x": text,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return "mcp-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]

    @staticmethod
    def _parse_time(value: Any) -> datetime | None:
        """MCP send_time is naive Beijing time; Relay stores UTC."""
        if not value:
            return None
        try:
            parsed = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        # Beijing is fixed UTC+8 (no DST), matching dingtalk_mirror's convention.
        return (parsed - timedelta(hours=8)).replace(tzinfo=UTC)

    async def _exists(self, session: AsyncSession, msg_id: str) -> bool:
        found = await session.scalar(
            select(Message.id).where(
                Message.owner_id == self._owner_id,
                Message.platform == "wecom",
                Message.platform_msg_id == msg_id,
            )
        )
        return found is not None

    async def _relay_duplicate(
        self,
        session: AsyncSession,
        chat_key: str,
        text: str,
        created: datetime | None,
    ) -> bool:
        """Was this outbound message already recorded by Relay's own send path?

        ``message_send`` returns no msgid, so a message Relay sent looks exactly
        like a fresh MCP message on the next poll: same chat, same text, same
        minute. Match on (chat, text, time within 5 minutes) against non-mirror
        outbound rows to drop the echo.
        """
        normalized = "".join(text.split())
        if not normalized:
            return False
        rows = (
            await session.scalars(
                select(Message).where(
                    Message.owner_id == self._owner_id,
                    Message.platform == "wecom",
                    Message.platform_chat_id == chat_key,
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
            if left.tzinfo is None:
                left = left.replace(tzinfo=UTC)
            if abs((left - created).total_seconds()) <= 300:
                return True
        return False


__all__ = ["WeComMcpMirror"]
