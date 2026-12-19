from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import func, select

from ..config import Settings
from ..db import Database
from ..models import Message, PlatformAccount, ProcessedEvent, User
from ..platform.base import PlatformError
from ..platform.feishu import message_type_label, normalize_feishu_chat_type
from ..platform.registry import AdapterRegistry
from .accounts import context_for_user
from .conversation_isolation import reconcile_feishu_conversations
from .emoji import normalize_feishu_emoji
from .events import EventBus
from .feishu_quota import is_quota_error, quota_guard, quota_reset_at
from .ingest import AttachmentData, InboundMessageData, ingest_message
from .resilience import platform_gate
from .send import legacy_sent_marker, sent_marker

logger = logging.getLogger(__name__)

# How many consecutive "all chats failed" polls before the mirror declares an
# error state instead of silently reporting "running".
POLL_FAILURE_THRESHOLD = 3

# Polling floor. The old deployment ran FEISHU_USER_MIRROR_INTERVAL=5 and
# every chat was re-read from the newest message all the way back through its
# whole history, which is how a 1,000,000-call monthly tenant quota disappeared
# within days. The floor makes a leftover 5s env value harmless.
MIN_POLL_INTERVAL = 15
# First sync of a chat that has no Relay row yet: newest N pages only. Reading
# the entire history once per chat on every start was the other half of the
# burn; 4 pages (200 messages) is enough for the inbox's recent view.
FIRST_SYNC_MAX_PAGES = 4
# Incremental polls read at most this many pages (250 messages) of the window.
INCREMENTAL_MAX_PAGES = 5
# Ask the API for messages starting this far before the newest known message.
# Covers clock skew and the API's second-granularity start_time without
# re-reading the whole chat.
WATERMARK_LOOKBACK_MS = 300_000


class _ResourceDownloadFailed(Exception):
    """Internal signal: a PENDING attachment was kept for lazy retry."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


def _chat_kind(chat: dict[str, Any]) -> str:
    """Feishu chat_mode/chat_type → Relay kind; unknown is not silently direct."""
    return normalize_feishu_chat_type(chat.get("chat_mode") or chat.get("chat_type") or "") or "direct"


def _content_message(content: str) -> dict[str, Any]:
    try:
        value = json.loads(content or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _post_text(content: dict[str, Any]) -> str:
    lines: list[str] = []
    title = str(content.get("title") or "").strip()
    if title:
        lines.append(title)
    for paragraph in content.get("content") or []:
        parts: list[str] = []
        for element in paragraph if isinstance(paragraph, list) else []:
            if not isinstance(element, dict):
                continue
            tag = element.get("tag")
            if tag == "text":
                parts.append(str(element.get("text") or ""))
            elif tag == "at":
                parts.append(f"@{element.get('user_name') or ''}")
            elif tag == "a":
                parts.append(str(element.get("text") or element.get("href") or ""))
            elif tag == "img":
                parts.append("[图片]")
        if parts:
            lines.append("".join(parts))
    return "\n".join(lines)


class FeishuUserMirror:
    """Poll the operator's own Feishu chats using their user OAuth token.

    Bot events only cover chats the bot participates in. This mirror is the
    supported path for the operator's personal p2p conversations; Feishu does
    not expose a personal-chat event stream, so it runs at a short poll
    interval and writes a normal inbound/outbound Message row.
    """

    def __init__(self, settings: Settings, db: Database, adapters: AdapterRegistry, bus: EventBus) -> None:
        self.settings = settings
        self.db = db
        self.adapters = adapters
        self.bus = bus
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._owner_id: str | None = None
        self.status: dict[str, Any] = {"state": "stopped", "detail": "", "polls": 0, "messages": 0}
        self._failed_polls = 0
        # Discovery is expensive (list chats + paginated search), so its
        # result is cached and refreshed on its own (slower) cadence.
        self._chats: list[dict[str, Any]] | None = None
        self._chats_at = 0.0
        self._p2p: list[dict[str, Any]] | None = None
        self._p2p_at = 0.0
        # Short-window (single page) p2p search for brand-new conversations.
        self._recent_p2p_at = 0.0
        self._known_chat_ids: set[str] = set()
        # Per-chat scheduling: quiet chats back off exponentially up to the
        # idle ceiling; a chat with new messages snaps back to the base
        # interval. Keyed by chat_id (a new chat defaults to "due now").
        self._chat_state: dict[str, dict[str, float]] = {}

    # ---- quota / interval helpers ---------------------------------------
    def _app_id(self) -> str:
        return str(getattr(self.settings, "feishu_app_id", "") or "")

    def _base_interval(self) -> float:
        configured = int(getattr(self.settings, "feishu_user_mirror_interval", 0) or 0)
        return float(max(configured, MIN_POLL_INTERVAL))

    def _idle_interval(self) -> float:
        base = self._base_interval()
        configured = int(getattr(self.settings, "feishu_user_mirror_idle_interval", 0) or 0)
        return float(max(configured, base))

    def _discovery_interval(self) -> float:
        configured = int(
            getattr(self.settings, "feishu_user_mirror_discovery_interval", 0) or 0
        )
        return float(max(configured, self._base_interval(), 60))

    def _search_interval(self) -> float:
        configured = int(
            getattr(self.settings, "feishu_user_mirror_search_interval", 0) or 0
        )
        return float(max(configured, self._discovery_interval(), 300))

    def _recent_search_interval(self) -> float:
        # Short-window search is ONE cheap page; run it on the base poll cadence
        # (bounded below by 15s) so a brand-new reviewer chat is discovered in
        # ~15-30s instead of waiting for the 5-minute full search cache.
        return float(max(self._base_interval(), MIN_POLL_INTERVAL))

    def _mark_quota_exhausted(self, status: dict[str, Any]) -> None:
        reset = str(status.get("resets_at_local") or "")
        probe = str(status.get("probe_at_local") or "")
        detail = (
            "飞书本月 API 调用额度已用尽（99991403）：免费版每月 100 万次、企业内所有自建应用共用，"
            f"{reset}（北京时间）重置或升级版本。已暂停个人会话轮询，下次探测 {probe}。"
        )
        self.status = {**self.status, "state": "quota_exhausted", "detail": detail[:300]}

    def _mark_budget_paused(self, budget: int) -> None:
        status = quota_guard.status(self._app_id())
        reset = str(status.get("resets_at_local") or "")
        used = int(status.get("month_calls") or 0)
        self.status = {
            **self.status,
            "state": "paused",
            "detail": (
                f"本月飞书调用已达预算上限（已用 {used} / 预算 {budget} 次），"
                f"已暂停个人会话轮询，{reset}（北京时间）恢复；"
                "可调整 FEISHU_API_MONTHLY_BUDGET。"
            )[:300],
        }

    def _sleep_seconds(self) -> float:
        state = self.status.get("state")
        if state == "quota_exhausted":
            remaining = quota_guard.seconds_until_probe(self._app_id())
            if remaining is not None:
                # Sleep until the probe is due; cap at an hour so a changed
                # verdict (e.g. plan upgrade) is picked up promptly.
                return max(min(remaining, 3600.0), 5.0)
            return self._base_interval()
        if state == "paused":
            reset = quota_reset_at()
            remaining = (reset - datetime.now(UTC)).total_seconds()
            return max(min(remaining + 1.0, 3600.0), 60.0)
        return self._base_interval()

    async def start(self, owner_id: str) -> None:
        if not self.settings.feishu_user_mirror_enabled:
            self.status = {"state": "disabled", "detail": "FEISHU_USER_MIRROR_ENABLED=false", "polls": 0, "messages": 0}
            return
        self._owner_id = owner_id
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="feishu-user-mirror")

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
        await asyncio.sleep(2)
        while self._running:
            try:
                await self._poll_once()
                # _poll_once reports its own degraded state; do not overwrite
                # an "error" / "quota_exhausted" / "paused" with a bogus
                # "running" just because it returned.
                if self.status.get("state") not in {"error", "quota_exhausted", "paused"}:
                    self.status = {
                        **self.status,
                        "state": "running",
                        "detail": "个人账号消息轮询中",
                        "polls": self.status.get("polls", 0) + 1,
                    }
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                if is_quota_error(exc):
                    # The monthly tenant quota is gone: every further counted
                    # call fails the same way and costs the shared budget.
                    self._note_quota_failure(exc)
                    logger.warning(
                        "Feishu user mirror paused: monthly API quota exhausted"
                    )
                else:
                    logger.warning("Feishu user mirror poll failed: %s", exc)
                    self.status = {
                        **self.status,
                        "state": "error",
                        "detail": str(exc)[:300],
                        "polls": self.status.get("polls", 0) + 1,
                    }
            await asyncio.sleep(self._sleep_seconds())

    # ---- quota helpers ----------------------------------------------------
    def _note_quota_failure(self, exc: Exception) -> None:
        detail = str(getattr(exc, "message", "") or exc)
        status = quota_guard.note_exhausted(self._app_id(), detail=detail)
        self._mark_quota_exhausted(status)

    def _check_budget(self) -> bool:
        """True when the mirror may issue another counted call this month."""
        budget = int(getattr(self.settings, "feishu_api_monthly_budget", 0) or 0)
        if budget <= 0:
            return True
        if quota_guard.month_calls(self._app_id()) >= budget:
            self._mark_budget_paused(budget)
            return False
        return True

    async def _discover_chats(
        self, account: Any, adapter: Any
    ) -> list[dict[str, Any]]:
        """List chats + p2p search, cached on their own (slow) cadence.

        Discovery used to run on every 5s poll: one ``list_user_chats`` (often
        multiple pages) plus a p2p message search of up to 20 pages, per owner,
        every five seconds. It is the most expensive part of the mirror and it
        changes rarely, so it is now cached for
        ``FEISHU_USER_MIRROR_DISCOVERY_INTERVAL`` / ``..._SEARCH_INTERVAL``.
        """
        now = time.monotonic()
        if self._chats is None or now - self._chats_at >= self._discovery_interval():
            try:
                self._chats = await platform_gate.idempotent(
                    "feishu", lambda: adapter.list_user_chats(account)
                )
                self._chats_at = now
            except Exception as exc:  # noqa: BLE001
                if is_quota_error(exc):
                    raise
                if self._chats is None:
                    raise
                logger.warning("Feishu chat discovery failed, using cached list: %s", exc)
        if self._p2p is None or now - self._p2p_at >= self._search_interval():
            try:
                self._p2p = await platform_gate.idempotent(
                    "feishu", lambda: adapter.search_user_p2p_chats(account)
                )
                self._p2p_at = now
            except Exception as exc:  # noqa: BLE001
                if is_quota_error(exc):
                    raise
                logger.warning("Feishu p2p chat discovery failed: %s", exc)
                self.status = {**self.status, "detail": f"p2p 会话发现失败：{str(exc)[:180]}"}
                if self._p2p is None:
                    self._p2p = []
        merged = list(self._chats or [])
        known = {str(chat.get("chat_id") or "") for chat in merged}
        for chat in self._p2p or []:
            chat_id = str(chat.get("chat_id") or "")
            if chat_id not in known:
                merged.append(chat)
                known.add(chat_id)
        # Fast path for brand-new contacts (e.g. a reviewer the operator just
        # added): one short-window search page on the base poll cadence. A chat
        # that was never seen before is appended so it is synced THIS round
        # instead of waiting for the 5-minute full search cache to expire.
        recent_fn = getattr(adapter, "search_recent_p2p_chats", None)
        if recent_fn is not None and (
            now - self._recent_p2p_at >= self._recent_search_interval()
        ):
            try:
                recent = await recent_fn(account)
                self._recent_p2p_at = now
                for chat in recent or []:
                    chat_id = str(chat.get("chat_id") or "")
                    if chat_id and chat_id not in known:
                        merged.append(chat)
                        known.add(chat_id)
                        # Fresh conversation: mark hot so it syncs right away
                        # and stays on the base interval initially.
                        self._chat_state[chat_id] = {"next_at": 0.0}
                        self._p2p = list(self._p2p or []) + [chat]
                        logger.info(
                            "Feishu mirror discovered new p2p chat %s (%s)",
                            chat_id,
                            chat.get("name") or "",
                        )
            except Exception as exc:  # noqa: BLE001
                if is_quota_error(exc):
                    raise
                logger.warning("Feishu recent p2p discovery failed: %s", exc)
        return merged

    async def _poll_once(self) -> None:
        assert self._owner_id is not None
        app_id = self._app_id()
        # Quota already known exhausted: do not spend a single counted call.
        if quota_guard.blocked(app_id):
            self._mark_quota_exhausted(quota_guard.status(app_id))
            return
        if not self._check_budget():
            return
        if self.status.get("state") in {"quota_exhausted", "paused"}:
            # The pause has lifted (probe succeeded or the month rolled).
            self.status = {**self.status, "state": "running", "detail": "个人账号消息轮询中"}
        try:
            await self._poll_round(app_id)
        finally:
            # Persist the month counter even when the round ends early (quota
            # hit, budget reached). The guard only flushes every 20 calls; a
            # restart otherwise loses up to 19 calls of accounting.
            quota_guard.flush()

    async def _poll_round(self, app_id: str) -> None:
        async with self.db.session() as session:
            account = await context_for_user(
                session, self._owner_id, "feishu", self.settings
            )
        adapter = self.adapters.get("feishu")
        try:
            chats = await self._discover_chats(account, adapter)
        except Exception as exc:  # noqa: BLE001
            if is_quota_error(exc):
                self._note_quota_failure(exc)
                logger.warning("Feishu user mirror paused: monthly API quota exhausted")
                return
            raise
        if not chats:
            self.status = {**self.status, "detail": "未取到个人会话列表（需要 im:chat:readonly / search:message）"}
            return
        # Account isolation: chats the *current* app cannot see are left over
        # from a previous Feishu app (open_ids are app-scoped, so they are
        # unreachable). Mark them isolated so the sidebar/unread/search stop
        # offering dead rows; every message/file/task stays in the DB.
        try:
            async with self.db.session() as session:
                visible = {
                    str(chat.get("chat_id") or "")
                    for chat in chats
                    if str(chat.get("chat_id") or "")
                }
                summary = await reconcile_feishu_conversations(
                    session,
                    owner_id=self._owner_id,
                    visible_chat_ids=visible,
                    app_id=app_id,
                )
            if summary.get("isolated") or summary.get("revived"):
                logger.info(
                    "Feishu conversation isolation: isolated=%s revived=%s visible=%s",
                    summary.get("isolated"),
                    summary.get("revived"),
                    summary.get("visible"),
                )
        except Exception as exc:  # noqa: BLE001 - isolation is best effort
            logger.warning("Feishu conversation isolation failed: %s", exc)
        now = time.monotonic()
        base = self._base_interval()
        idle_cap = self._idle_interval()
        attempted = 0
        failed = 0
        quota_hit: Exception | None = None
        for chat in chats:
            if not self._running and self._task is not None:
                return
            chat_id = str(chat.get("chat_id") or "")
            if not chat_id:
                continue
            state = self._chat_state.get(chat_id) or {}
            if float(state.get("next_at") or 0.0) > now:
                continue
            attempted += 1
            try:
                ingested = await self._sync_chat(account, chat, chat_id)
            except Exception as exc:  # noqa: BLE001
                if is_quota_error(exc):
                    quota_hit = exc
                    break
                failed += 1
                # A failing chat must stay due on the next poll; the failure
                # threshold below still escalates after repeated total failures.
                self._chat_state[chat_id] = {"next_at": 0.0}
                logger.warning("Feishu personal chat sync failed chat=%s: %s", chat_id, exc)
                await asyncio.sleep(0.15)
                continue
            interval = base
            if ingested:
                interval = base
            else:
                # Quiet chat: back off (x2) up to the idle ceiling.
                previous = float(state.get("interval") or base)
                interval = min(max(previous, base) * 2, idle_cap)
            self._chat_state[chat_id] = {
                "next_at": time.monotonic() + interval,
                "interval": interval,
            }
            await asyncio.sleep(0.15)
        if quota_hit is not None:
            self._note_quota_failure(quota_hit)
            logger.warning("Feishu user mirror paused: monthly API quota exhausted")
            return
        if attempted == 0:
            self._failed_polls = 0
            return
        if failed:
            self._failed_polls += 1
            detail = f"本轮 {failed}/{attempted} 个会话同步失败（连续 {self._failed_polls} 轮）"
            self.status = {
                **self.status,
                "detail": detail,
                "state": "error" if self._failed_polls >= POLL_FAILURE_THRESHOLD and failed == attempted else self.status.get("state", "running"),
            }
        else:
            self._failed_polls = 0
            # Only a round that saw no quota block at all proves the quota is
            # usable; a concurrent send may have marked it exhausted mid-round.
            if not quota_guard.blocked(app_id):
                quota_guard.note_success(app_id)
            if self.status.get("state") == "error":
                self.status = {**self.status, "state": "running", "detail": "个人账号消息轮询中"}

    async def _chat_watermark_ms(self, chat_id: str) -> int | None:
        """Newest known message time in this chat (ms epoch), for start_time.

        Uses plain columns (not ``func.max`` over a TypeDecorator) so the
        UTC datetime processing always applies and the value is a datetime.
        """
        async with self.db.session() as session:
            row = (
                await session.execute(
                    select(Message.platform_created_at, Message.created_at)
                    .where(
                        Message.owner_id == self._owner_id,
                        Message.platform == "feishu",
                        Message.platform_chat_id == chat_id,
                    )
                    .order_by(
                        func.coalesce(Message.platform_created_at, Message.created_at).desc(),
                        Message.id.desc(),
                    )
                    .limit(1)
                )
            ).first()
        if row is None:
            return None
        # Prefer the message's own create_time; created_at is only the relay
        # ingest time (fallback when the platform timestamp was unusable).
        newest = row[0] if row[0] is not None else row[1]
        if newest is None:
            return None
        if newest.tzinfo is None:
            newest = newest.replace(tzinfo=UTC)
        return int(newest.timestamp() * 1000)

    async def _sync_chat(self, account: Any, chat: dict[str, Any], chat_id: str) -> int:
        adapter = self.adapters.get("feishu")
        watermark = await self._chat_watermark_ms(chat_id)
        kwargs: dict[str, Any] = {}
        if watermark is None:
            # First sync for this chat: newest pages only, never the full history.
            kwargs["max_pages"] = FIRST_SYNC_MAX_PAGES
        else:
            # Incremental: ask the API for messages at/after the watermark with
            # a lookback margin, so a poll costs one page instead of re-reading
            # the whole chat from the newest message backwards.
            start_seconds = max(int((watermark - WATERMARK_LOOKBACK_MS) / 1000), 0)
            kwargs["start_time"] = start_seconds
            kwargs["max_pages"] = INCREMENTAL_MAX_PAGES
        items = await platform_gate.idempotent(
            "feishu", lambda: adapter.list_user_chat_messages(account, chat_id, **kwargs)
        )
        if not items:
            return 0
        ingested = 0
        chat_type = _chat_kind(chat)
        chat_title = str(chat.get("name") or chat.get("chat_default_name") or "").strip()
        async with self.db.session() as session:
            owner_account = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.user_id == self._owner_id,
                    PlatformAccount.platform == "feishu",
                )
            )
            owner_open_id = owner_account.platform_user_id if owner_account else ""
            for item in reversed(items):
                # One poisoned message must not skip every later message in
                # this chat for the rest of time. Isolate parsing + ingest.
                try:
                    was_new = await self._ingest_one(
                        session, adapter, account, item,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        chat_title=chat_title,
                        owner_account=owner_account,
                        owner_open_id=owner_open_id,
                    )
                    if was_new:
                        ingested += 1
                except Exception as exc:  # noqa: BLE001
                    if is_quota_error(exc):
                        # Stop the whole round: every further call would fail
                        # the same way and only burn the shared quota.
                        raise
                    logger.exception(
                        "Feishu mirror failed to ingest message %s in chat %s",
                        item.get("message_id"), chat_id,
                    )
        return ingested

    async def _ingest_one(
        self,
        session: Any,
        adapter: Any,
        account: Any,
        item: dict[str, Any],
        *,
        chat_id: str,
        chat_type: str,
        chat_title: str,
        owner_account: Any,
        owner_open_id: str,
    ) -> bool:
        """Ingest one raw message. Returns True only when it created a new row."""
        if item.get("deleted"):
            return False
        message_id = str(item.get("message_id") or "")
        if not message_id:
            return False
        exists = await session.scalar(
            select(Message.id).where(
                Message.owner_id == self._owner_id,
                Message.platform == "feishu",
                Message.platform_msg_id == message_id,
            )
        )
        if exists:
            return False
        sent_by_relay = await session.scalar(
            select(ProcessedEvent.id).where(
                ProcessedEvent.platform == "feishu",
                ProcessedEvent.event_id.in_(
                    [
                        sent_marker(self._owner_id, message_id),
                        legacy_sent_marker(message_id),
                    ]
                ),
            )
        )
        if sent_by_relay:
            return False
        sender = item.get("sender") or {}
        sender_id = str(sender.get("id") or "")
        direction = "outbound" if sender_id and sender_id == owner_open_id else "inbound"
        msg_type = str(item.get("msg_type") or "text")
        content = _content_message((item.get("body") or {}).get("content") or "{}")
        text = ""
        content_type = "text"
        attachments: list[AttachmentData] = []

        async def _resource(key: str, resource_type: str, filename_hint: str) -> None:
            """Download or keep a PENDING, lazily retryable FileRecord."""
            try:
                data, mime, filename = await adapter.download_message_resource(
                    account, message_id, key, resource_type, as_user=True,
                )
                attachments.append(
                    AttachmentData(
                        filename=filename_hint or filename,
                        mime_type=mime,
                        size_bytes=len(data),
                        platform_file_key=key,
                        content=data,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - network AND platform errors
                if is_quota_error(exc):
                    # A quota failure is not a per-file problem: keep the
                    # message pending but abort the round so the mirror stops
                    # spending calls (the guard was already marked by the
                    # adapter's _check_download).
                    logger.warning(
                        "Feishu mirror resource download hit the monthly quota msg=%s key=%s",
                        message_id, key,
                    )
                    raise
                logger.warning(
                    "Feishu mirror resource download failed msg=%s key=%s; keeping PENDING",
                    message_id, key, exc_info=True,
                )
                # A failed download must NOT be treated as "no attachment":
                # the PENDING FileRecord lets files.ensure_ready retry later.
                attachments.append(
                    AttachmentData(
                        filename=filename_hint or f"feishu-{key[:12]}.bin",
                        platform_file_key=key,
                        content=None,
                    )
                )
                raise _ResourceDownloadFailed(exc)

        if msg_type == "text":
            text = str(content.get("text") or "")
            for mention in item.get("mentions") or []:
                key = str(mention.get("key") or "")
                name = str(mention.get("name") or "")
                if key and name:
                    text = text.replace(key, f"@{name}")
            text = re.sub(r"<at\b[^>]*>(.*?)</at>", r"@\1", text)
            text = normalize_feishu_emoji(text)
        elif msg_type == "post":
            content_type = "post"
            text = normalize_feishu_emoji(_post_text(content))
        elif msg_type in {"image", "sticker"}:
            key = str(content.get("image_key") or content.get("file_key") or "")
            content_type = msg_type
            text = "[图片]" if msg_type == "image" else ""
            if key:
                try:
                    await _resource(key, "image" if msg_type == "image" else "file", "")
                except _ResourceDownloadFailed:
                    text = "[图片]" if msg_type == "image" else "[表情]"
        elif msg_type == "file":
            key = str(content.get("file_key") or "")
            text = str(content.get("file_name") or "")
            content_type = "file"
            if key:
                try:
                    await _resource(key, "file", text)
                except _ResourceDownloadFailed:
                    pass
        elif msg_type == "folder":
            name = str(content.get("file_name") or "").strip() or "未命名文件夹"
            key = str(content.get("file_key") or "")
            content_type = "folder"
            text = f"[文件夹] {name}"
            if key:
                try:
                    await _resource(key, "file", name)
                except _ResourceDownloadFailed as failure:
                    exc = failure.error
                    # Only the real 234043 means "folders are not downloadable".
                    # A 500/timeout must stay a retryable PENDING attachment.
                    if isinstance(exc, PlatformError) and "234043" in f"{exc.code} {exc.message}":
                        text = f"[文件夹] {name}（飞书接口不支持下载文件夹，请在飞书客户端查看）"
                        attachments.clear()
                    elif isinstance(exc, httpx.TimeoutException):
                        # Keep the PENDING record; no misleading "unsupported" label.
                        pass
        else:
            text = message_type_label(msg_type)
            content_type = msg_type

        sender_name = ""
        if direction == "outbound":
            sender_name = owner_account.display_name if owner_account else "我"
        else:
            mapped = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.platform == "feishu",
                    PlatformAccount.platform_user_id == sender_id,
                )
            )
            if mapped:
                user = await session.get(User, mapped.user_id)
                sender_name = user.display_name if user else mapped.display_name
            if not sender_name and chat_type == "direct" and chat_title:
                sender_name = chat_title
            if not sender_name:
                sender_name = "外部联系人" if chat_type == "direct" else "飞书成员"

        created = None
        try:
            created = datetime.fromtimestamp(int(item.get("create_time") or 0) / 1000, tz=UTC)
        except (TypeError, ValueError, OSError):
            created = None
        raw = dict(item)
        if chat_title:
            raw["conversation_title"] = chat_title
        raw["mirror"] = True
        await ingest_message(
            session,
            settings=self.settings,
            bus=self.bus,
            owner_id=self._owner_id,
            adapters=self.adapters,
            data=InboundMessageData(
                platform="feishu",
                platform_msg_id=message_id,
                text=text,
                chat_id=chat_id,
                chat_type=chat_type,
                sender_platform_id=sender_id,
                sender_name=sender_name,
                content_type=content_type,
                direction=direction,
                platform_created_at=created,
                raw=raw,
                attachments=attachments,
            ),
        )
        self.status = {**self.status, "messages": self.status.get("messages", 0) + 1}
        return True
