"""Opaque MCP member ids <-> WeCom display names.

Background (verified on the live deployment 2026-12-18): the official
「消息」 MCP tool schemas describe a single chat's ``chat_id`` as the member's
``userid``. That wording is misleading: a *directory* userid (``TestUserA``,
``TestUserB``, ``TestUserC``, ``9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d`` …) is rejected by
both ``message_send`` and ``chat_messages_list`` with ``errcode 40073``. What
actually works is the member's **opaque MCP userid** (``woswjTestAA…``) — the
same value that ``chat_messages_list`` returns in each message's ``userid``
field, and the ``chat_id`` of a single-chat row in
``message_aibot_sessions_list``.

The mapping Relay must therefore key on is **display name <-> opaque userid**,
never plain userid -> opaque userid: for some members the two strings are
different (测试庚: directory ``17605f…`` vs opaque ``woswjTestAARcg…``), for others
the opaque id merely looks similar to what a user might remember.

Where the pairs come from (all read-only MCP calls):

* ``message_aibot_sessions_list`` — only the bot's most recent (max 20)
  sessions. A brand-new private chat between two people does NOT show up here.
* ``chat_groups_list`` + ``chat_messages_list`` for each group — every message
  carries ``{userid: opaque, user_name: display name}``. This is the only source
  that lets Relay find a member who never talked to the bot directly.
* ``chat_messages_list`` for known single chats — same pairs.

Consequence: ``message_send`` can only address a member who appeared in an
MCP-visible conversation in the last 7 days (MCP refuses windows older than 7
days). For a member who never did, Relay fails with an actionable error instead
of silently downgrading to the application identity (which is what showed the
recipient 「多IM集成」 instead of the operator).
"""
from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ..config import Settings
from ..platform.base import PlatformError

logger = logging.getLogger(__name__)

#: MCP only serves the last 7 days; stay one day inside the limit so a clock
#: skew or a slightly late request never trips ``850016 begin_time too early``.
DISCOVERY_WINDOW_DAYS = 6
#: A group list is cheap; reading every group's messages is not. Bound both.
MAX_DISCOVERY_GROUPS = 10
MAX_DISCOVERY_PAGES = 2

#: MCP opaque chat ids are base64url strings (32 chars in this tenant) that
#: contain mixed case and/or ``-``/``_``. Plain userids here are short ASCII
#: tokens or lowercase hex. This helper is only a *fallback* for ids handed to
#: Relay's own payloads (e.g. a reply to a previously seen ``mcp_chat_id``); the
#: primary resolution is always the explicit directory index below.
_OPAQUE_MIN_LENGTH = 24
_OPAQUE_CHARS = re.compile(r"^[A-Za-z0-9_\-]+$")


def mcp_time(value: datetime) -> str:
    """Format a datetime the way chat_messages_list wants (Beijing, naive)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return (value.astimezone(UTC) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def looks_like_mcp_chat_id(value: str) -> bool:
    """Heuristic: is ``value`` an MCP opaque id rather than a directory userid?

    Plain directory userids seen in this tenant (``TestUserA``, ``TestUserB``,
    ``testee``, ``9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d``, ``d41d8cd9…``) are either
    short or all-lowercase hex. Opaque MCP ids are long and contain uppercase
    letters and/or ``-``/``_``.
    """
    text = (value or "").strip()
    if len(text) < _OPAQUE_MIN_LENGTH or not _OPAQUE_CHARS.match(text):
        return False
    return "-" in text or "_" in text or any(ch.isupper() for ch in text)


def _normalize_name(name: Any) -> str:
    return str(name or "").strip()


class McpMemberDirectory:
    """In-process index of opaque MCP userids and display names.

    ``remember_member`` records a ``(opaque userid, display name)`` pair.
    ``remember_chat`` records a conversation id: a single chat's chat_id *is*
    the peer's opaque userid, a group chat's id is just a group id. Keeping the
    two sets apart matters: a group id must never be looked up as a member name.
    """

    def __init__(self) -> None:
        self._name_to_ids: dict[str, set[str]] = {}
        self._id_to_name: dict[str, str] = {}
        self._chat_ids: set[str] = set()
        self._single_ids: set[str] = set()
        self._group_ids: set[str] = set()

    # --------------------------------------------------------------- record
    def remember_member(self, opaque_id: Any, name: Any) -> bool:
        """Record one pair. Returns True when it was new or changed."""
        opaque = str(opaque_id or "").strip()
        title = _normalize_name(name)
        if not opaque or not title:
            return False
        previous = self._id_to_name.get(opaque)
        if previous == title:
            # Still a known single-chat target; make sure the sets agree.
            self._chat_ids.add(opaque)
            self._single_ids.add(opaque)
            return False
        if previous:
            stale = self._name_to_ids.get(previous)
            if stale is not None:
                stale.discard(opaque)
                if not stale:
                    self._name_to_ids.pop(previous, None)
        self._id_to_name[opaque] = title
        self._name_to_ids.setdefault(title, set()).add(opaque)
        self._chat_ids.add(opaque)
        self._single_ids.add(opaque)
        return True

    def remember_chat(self, chat_id: Any, chat_name: Any = "", chat_type: str = "single") -> None:
        """Record a conversation id learned from MCP metadata.

        ``chat_type`` is ``"single"`` (default) or ``"group"``. For a single
        chat, ``chat_id`` is the peer's opaque userid, so the pair is recorded
        as a member as well.
        """
        cid = str(chat_id or "").strip()
        if not cid:
            return
        self._chat_ids.add(cid)
        if str(chat_type or "").lower().startswith("group"):
            self._group_ids.add(cid)
            return
        self._single_ids.add(cid)
        title = _normalize_name(chat_name)
        if title:
            self.remember_member(cid, title)

    # ---------------------------------------------------------------- query
    def name_for(self, opaque_id: str) -> str:
        return self._id_to_name.get(str(opaque_id or "").strip(), "")

    def candidates_for_name(self, name: str) -> set[str]:
        return set(self._name_to_ids.get(_normalize_name(name), set()))

    def opaque_for_name(self, name: str) -> str:
        """Single opaque userid for a display name, or '' (none or ambiguous)."""
        candidates = self._name_to_ids.get(_normalize_name(name), set())
        if len(candidates) != 1:
            return ""
        return next(iter(candidates))

    def is_ambiguous_name(self, name: str) -> bool:
        return len(self._name_to_ids.get(_normalize_name(name), set())) > 1

    def is_known_chat(self, chat_id: Any) -> bool:
        return str(chat_id or "").strip() in self._chat_ids

    @property
    def single_chat_ids(self) -> set[str]:
        return set(self._single_ids)

    @property
    def group_chat_ids(self) -> set[str]:
        return set(self._group_ids)

    def member_pairs(self) -> list[tuple[str, str]]:
        return list(self._id_to_name.items())

    def reset(self) -> None:
        """Drop everything learned so far (tests / operator diagnostics)."""
        self._name_to_ids.clear()
        self._id_to_name.clear()
        self._chat_ids.clear()
        self._single_ids.clear()
        self._group_ids.clear()


_SHARED_DIRECTORY = McpMemberDirectory()


def shared_directory() -> McpMemberDirectory:
    """Process-wide directory shared by the send path and the MCP mirror.

    One Relay process has a single WeCom MCP authorisation, so the adapter
    (send path) and the mirror (receive path) must share what either of them
    learns: the mirror sees member pairs in every polled message while the
    adapter needs the same pairs the instant an operator sends a message.
    """
    return _SHARED_DIRECTORY


async def discover_members(
    settings: Settings,
    directory: McpMemberDirectory,
    *,
    now: datetime | None = None,
    window_days: int = DISCOVERY_WINDOW_DAYS,
    max_groups: int = MAX_DISCOVERY_GROUPS,
) -> int:
    """Learn member pairs from MCP-visible groups and their recent messages.

    Only ``chat_groups_list`` and ``chat_messages_list`` are used, both read
    only. Errors for one group are logged and skipped; an error from the group
    list itself propagates so the caller can report it. Returns the number of
    pairs newly learned.
    """
    from . import wecom_mcp

    end = now or datetime.now(UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    # Keep the whole window strictly inside MCP's 7-day limit (850016).
    begin = end - timedelta(days=max(1, min(window_days, DISCOVERY_WINDOW_DAYS)))
    begin_s = mcp_time(begin)
    end_s = mcp_time(end)

    chats: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(MAX_DISCOVERY_PAGES):
        args: dict[str, Any] = {"begin_time": begin_s, "end_time": end_s}
        if cursor:
            args["cursor"] = cursor
        page = await wecom_mcp.call_tool(settings, "chat_groups_list", args)
        for item in page.get("chats") or []:
            if isinstance(item, dict):
                chats.append(item)
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
        if not cursor:
            break

    learned = 0
    for chat in chats[:max_groups]:
        chat_id = str(chat.get("chat_id") or "").strip()
        if not chat_id:
            continue
        directory.remember_chat(chat_id, str(chat.get("chat_name") or ""), "group")
        msg_cursor: str | None = None
        for _ in range(MAX_DISCOVERY_PAGES):
            try:
                msg_page = await wecom_mcp.list_messages(
                    settings,
                    chat_id=chat_id,
                    begin=begin_s,
                    end=end_s,
                    cursor=msg_cursor,
                )
            except PlatformError as exc:
                logger.warning(
                    "WeCom MCP member discovery could not read group %s: %s",
                    chat_id,
                    exc.message,
                )
                break
            for raw in msg_page.get("messages") or []:
                if not isinstance(raw, dict):
                    continue
                if directory.remember_member(raw.get("userid"), raw.get("user_name")):
                    learned += 1
            if not msg_page.get("has_more"):
                break
            msg_cursor = msg_page.get("next_cursor")
            if not msg_cursor:
                break
    return learned


__all__ = [
    "DISCOVERY_WINDOW_DAYS",
    "MAX_DISCOVERY_GROUPS",
    "MAX_DISCOVERY_PAGES",
    "McpMemberDirectory",
    "discover_members",
    "looks_like_mcp_chat_id",
    "mcp_time",
]
