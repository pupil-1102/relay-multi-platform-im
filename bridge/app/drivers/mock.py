"""Mock driver: a fully functional bridge without a WeCom client.

It is not a stub that returns static JSON. Mock state is persisted in the same
SQLite file as the contract registry, so:

* a sent message is really readable back from ``GET /v1/messages`` with the same
  ``msg_id`` (send-receipt consistency, the hard contract invariant);
* seed conversations, messages, contacts, members and one downloadable image
  exist on first boot, which is enough for ``bridge/README.md``'s smoke test and
  for the P1 spike probe;
* restarting the bridge process keeps message identity, so the acceptance test
  "msg_id stable across a bridge restart" can be proven black-box.

It deliberately emulates the ``bridge`` profile: the client data-layer id is the
authority (``native_id``) and every promise in ``/v1/capabilities`` is true.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from collections.abc import AsyncGenerator
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import Settings
from ..errors import BridgeError
from ..timefmt import now_utc, parse_rfc3339, to_rfc3339
from .base import (
    DriverCapabilities,
    DriverContact,
    DriverConversation,
    DriverHealth,
    DriverMember,
    DriverMessage,
    DriverMessagePage,
    DriverResource,
    DriverResourceStream,
    DriverSelf,
    DriverSendFileResult,
    DriverSendResult,
)

SELF_USERID = "owner_wx"
SELF_NAME = "演示用户"
CORP_ID = "ww_demo"
CORP_NAME = "演示企业"

_SEED_PNG = b"\x89PNG\r\n\x1a\n" + b"wecom-bridge-mock-resource"
#: Mock resources are served as a stream in small chunks so the contract layer's
#: incremental download cap (R8) is exercised by every resource test.
_RESOURCE_CHUNK_BYTES = 64 * 1024

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_conversations (
    chat_id TEXT PRIMARY KEY,
    chat_type TEXT NOT NULL,
    title TEXT NOT NULL,
    unread INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mock_messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    native_id TEXT NOT NULL UNIQUE,
    chat_id TEXT NOT NULL,
    chat_type TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    is_self INTEGER NOT NULL,
    type TEXT NOT NULL,
    text TEXT NOT NULL,
    ts TEXT NOT NULL,
    ts_precision TEXT NOT NULL,
    resources_json TEXT NOT NULL,
    raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mock_messages_chat_ts
    ON mock_messages(chat_id, ts, seq);
CREATE TABLE IF NOT EXISTS mock_resources (
    native_msg_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (native_msg_id, resource_id)
);
CREATE TABLE IF NOT EXISTS mock_contacts (
    userid TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    avatar_url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mock_members (
    chat_id TEXT NOT NULL,
    userid TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (chat_id, userid)
);
CREATE TABLE IF NOT EXISTS mock_counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""


class MockDriver:
    """In-process fake client with durable state; emulates the bridge profile."""

    name = "mock"

    def __init__(
        self,
        *,
        db_path: str | Path,
        logged_in: bool = True,
        version: str = "1.0.0",
        seed: bool = True,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._logged_in = bool(logged_in)
        self._version = version
        self._started_at = now_utc()
        self._last_event_at: datetime | None = self._started_at
        self._lock = threading.Lock()
        self._initialize(seed=seed)

    @classmethod
    def from_settings(cls, settings: Settings) -> "MockDriver":
        return cls(
            db_path=settings.db_path,
            logged_in=settings.mock_logged_in,
            version=settings.version,
        )

    # --------------------------------------------------------------- plumbing
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._db_path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _initialize(self, *, seed: bool) -> None:
        with closing(self._connect()) as connection, connection:
            connection.executescript(_SCHEMA)
        if seed:
            self._seed()

    def _require_login(self) -> None:
        if not self._logged_in:
            raise BridgeError.logged_out()

    def _touch(self) -> None:
        self._last_event_at = now_utc()

    # ------------------------------------------------------------------- seed
    def _seed(self) -> None:
        base = (now_utc() - timedelta(minutes=30)).replace(microsecond=0)
        with self._lock, closing(self._connect()) as connection, connection:
            if connection.execute("SELECT COUNT(*) AS n FROM mock_conversations").fetchone()["n"] == 0:
                connection.executemany(
                    "INSERT OR IGNORE INTO mock_conversations"
                    "(chat_id, chat_type, title, unread) VALUES (?, ?, ?, ?)",
                    [
                        ("zhangsan", "direct", "张三", 2),
                        ("group_demo", "group", "项目群", 1),
                    ],
                )
            if connection.execute("SELECT COUNT(*) AS n FROM mock_messages").fetchone()["n"] == 0:
                resource = DriverResource(
                    resource_id="res-seed-3",
                    kind="image",
                    filename="报表.png",
                    size=len(_SEED_PNG),
                    mime="image/png",
                )
                seeded: list[tuple[str, str, str, str, str, bool, str, str, datetime, str, list[DriverResource]]] = [
                    (
                        "seed-1", "zhangsan", "direct", "zhangsan", "张三", False,
                        "text", "在吗", base, "ms", [],
                    ),
                    (
                        "seed-2", "zhangsan", "direct", SELF_USERID, SELF_NAME, True,
                        "text", "在的，稍等", base + timedelta(minutes=1), "ms", [],
                    ),
                    (
                        "seed-3", "zhangsan", "direct", "zhangsan", "张三", False,
                        "image", "[图片]", base + timedelta(minutes=2), "ms", [resource],
                    ),
                    (
                        "seed-4", "group_demo", "group", "lisi", "李四", False,
                        "text", "下午三点开会", base + timedelta(minutes=3), "ms", [],
                    ),
                ]
                for (
                    native_id, chat_id, chat_type, sender_id, sender_name, is_self,
                    kind, text, ts, precision, resources,
                ) in seeded:
                    connection.execute(
                        "INSERT OR IGNORE INTO mock_messages (native_id, chat_id, "
                        "chat_type, sender_id, sender_name, is_self, type, text, ts, "
                        "ts_precision, resources_json, raw_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            native_id,
                            chat_id,
                            chat_type,
                            sender_id,
                            sender_name,
                            int(is_self),
                            kind,
                            text,
                            to_rfc3339(ts),
                            precision,
                            json.dumps([_resource_to_dict(resource) for resource in resources], ensure_ascii=False),
                            json.dumps({"mock": True, "seeded": True}, ensure_ascii=False),
                        ),
                    )
                connection.execute(
                    "INSERT OR REPLACE INTO mock_resources "
                    "(native_msg_id, resource_id, filename, mime, size, data) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        "seed-3",
                        resource.resource_id,
                        resource.filename,
                        resource.mime,
                        resource.size,
                        _SEED_PNG,
                    ),
                )
            if connection.execute("SELECT COUNT(*) AS n FROM mock_contacts").fetchone()["n"] == 0:
                connection.executemany(
                    "INSERT OR IGNORE INTO mock_contacts(userid, name, kind, avatar_url) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        ("lisi", "李四", "internal", ""),
                        ("wangwu", "王五", "external", ""),
                        ("zhangsan", "张三", "internal", ""),
                    ],
                )
            if connection.execute("SELECT COUNT(*) AS n FROM mock_members").fetchone()["n"] == 0:
                connection.executemany(
                    "INSERT OR IGNORE INTO mock_members(chat_id, userid, name) "
                    "VALUES (?, ?, ?)",
                    [
                        ("zhangsan", SELF_USERID, SELF_NAME),
                        ("zhangsan", "zhangsan", "张三"),
                        ("group_demo", SELF_USERID, SELF_NAME),
                        ("group_demo", "lisi", "李四"),
                        ("group_demo", "wangwu", "王五"),
                    ],
                )

    # ---------------------------------------------------------------- health
    async def health(self) -> DriverHealth:
        return DriverHealth(
            state="running" if self._logged_in else "login_required",
            logged_in=self._logged_in,
            version=self._version,
            last_event_at=self._last_event_at,
            queue_depth=0,
        )

    async def self_info(self) -> DriverSelf:
        self._require_login()
        return DriverSelf(
            userid=SELF_USERID,
            name=SELF_NAME,
            avatar_url="",
            corp_id=CORP_ID,
            corp_name=CORP_NAME,
        )

    async def capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            profile="bridge",
            stable_ids=True,
            per_message_ts=True,
            history_backfill="full",
            file_original=True,
            send_receipt=True,
            quote_reply=True,
            mentions=True,
            contacts="directory",
            group_members=True,
        )

    # ------------------------------------------------------------------ reads
    async def list_conversations(
        self, *, since: datetime | None, limit: int
    ) -> Sequence[DriverConversation]:
        self._require_login()
        conversations = await asyncio.to_thread(
            self._list_conversations_sync, since, limit
        )
        self._touch()
        return conversations

    def _list_conversations_sync(
        self, since: datetime | None, limit: int
    ) -> list[DriverConversation]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT c.chat_id, c.chat_type, c.title, c.unread, "
                "(SELECT MAX(m.ts) FROM mock_messages m WHERE m.chat_id = c.chat_id) "
                "AS last_ts FROM mock_conversations c"
            ).fetchall()
        conversations: list[tuple[datetime | None, DriverConversation]] = []
        for row in rows:
            last = _safe_parse(row["last_ts"])
            if since is not None and (last is None or last < since):
                continue
            conversations.append(
                (
                    last,
                    DriverConversation(
                        chat_id=str(row["chat_id"]),
                        chat_type=str(row["chat_type"]),
                        title=str(row["title"]),
                        last_msg_at=last,
                        unread=int(row["unread"]),
                    ),
                )
            )
        conversations.sort(
            key=lambda pair: pair[0] or datetime.min.replace(tzinfo=now_utc().tzinfo),
            reverse=True,
        )
        return [conversation for _, conversation in conversations[:limit]]

    async def list_messages(
        self,
        *,
        chat_id: str,
        since: datetime | None,
        limit: int,
        cursor: str | None,
    ) -> DriverMessagePage:
        self._require_login()
        page = await asyncio.to_thread(
            self._list_messages_sync, chat_id, since, limit, cursor
        )
        self._touch()
        return page

    def _list_messages_sync(
        self,
        chat_id: str,
        since: datetime | None,
        limit: int,
        cursor: str | None,
    ) -> DriverMessagePage:
        offset = _parse_cursor(cursor)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM mock_messages WHERE chat_id = ? ORDER BY ts ASC, seq ASC",
                (chat_id,),
            ).fetchall()
        filtered = rows
        if since is not None:
            filtered = [
                row for row in rows if (parsed := _safe_parse(row["ts"])) and parsed >= since
            ]
        page = filtered[offset : offset + limit]
        next_offset = offset + len(page)
        next_cursor = str(next_offset) if next_offset < len(filtered) else None
        return DriverMessagePage(
            items=[_row_to_message(row) for row in page],
            next_cursor=next_cursor,
        )

    async def read_resource(
        self, *, native_msg_id: str, resource_id: str
    ) -> DriverResourceStream:
        self._require_login()
        data, filename, mime = await asyncio.to_thread(
            self._read_resource_sync, native_msg_id, resource_id
        )

        async def chunks() -> AsyncGenerator[bytes, None]:
            view = memoryview(data)
            for offset in range(0, len(view), _RESOURCE_CHUNK_BYTES):
                yield bytes(view[offset : offset + _RESOURCE_CHUNK_BYTES])

        return DriverResourceStream(chunks=chunks(), filename=filename, mime=mime)

    def _read_resource_sync(
        self, native_msg_id: str, resource_id: str
    ) -> tuple[bytes, str, str]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT filename, mime, data FROM mock_resources "
                "WHERE native_msg_id = ? AND resource_id = ?",
                (native_msg_id, resource_id),
            ).fetchone()
        if row is None:
            raise BridgeError.resource_missing()
        return bytes(row["data"]), str(row["filename"]), str(row["mime"])

    async def list_contacts(
        self, *, query: str, limit: int
    ) -> Sequence[DriverContact]:
        self._require_login()
        return await asyncio.to_thread(self._list_contacts_sync, query, limit)

    def _list_contacts_sync(
        self, query: str, limit: int
    ) -> list[DriverContact]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT userid, name, kind, avatar_url FROM mock_contacts ORDER BY userid"
            ).fetchall()
        needle = query.strip().lower()
        contacts = [
            DriverContact(
                userid=str(row["userid"]),
                name=str(row["name"]),
                kind=str(row["kind"]),
                avatar_url=str(row["avatar_url"]),
            )
            for row in rows
            if not needle
            or needle in str(row["name"]).lower()
            or needle in str(row["userid"]).lower()
        ]
        return contacts[:limit]

    async def list_members(self, *, chat_id: str) -> Sequence[DriverMember]:
        self._require_login()
        return await asyncio.to_thread(self._list_members_sync, chat_id)

    def _list_members_sync(self, chat_id: str) -> list[DriverMember]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT userid, name FROM mock_members WHERE chat_id = ? ORDER BY userid",
                (chat_id,),
            ).fetchall()
            if not rows:
                rows = connection.execute(
                    "SELECT sender_id AS userid, sender_name AS name FROM mock_messages "
                    "WHERE chat_id = ? ORDER BY seq ASC",
                    (chat_id,),
                ).fetchall()
        seen: set[str] = set()
        members: list[DriverMember] = []
        for row in rows:
            userid = str(row["userid"])
            if not userid or userid in seen:
                continue
            seen.add(userid)
            members.append(DriverMember(userid=userid, name=str(row["name"])))
        return members

    # ---------------------------------------------------------------- writes
    async def send_text(
        self,
        *,
        chat_id: str,
        chat_type: str,
        text: str,
        reply_to_native_id: str | None,
        mentions: Sequence[Mapping[str, str]],
        client_msg_id: str | None,
    ) -> DriverSendResult:
        self._require_login()
        result = await asyncio.to_thread(
            self._send_text_sync,
            chat_id,
            chat_type,
            text,
            reply_to_native_id,
            mentions,
            client_msg_id,
        )
        self._touch()
        return result

    def _send_text_sync(
        self,
        chat_id: str,
        chat_type: str,
        text: str,
        reply_to_native_id: str | None,
        mentions: Sequence[Mapping[str, str]],
        client_msg_id: str | None,
    ) -> DriverSendResult:
        ts = now_utc()
        with self._lock, closing(self._connect()) as connection, connection:
            native_id = _outgoing_native_id(connection, client_msg_id)
            self._ensure_conversation(connection, chat_id, chat_type, chat_id)
            existing = connection.execute(
                "SELECT ts FROM mock_messages WHERE native_id = ?", (native_id,)
            ).fetchone()
            if existing is not None:
                ts = _safe_parse(existing["ts"]) or ts
            else:
                connection.execute(
                    "INSERT INTO mock_messages (native_id, chat_id, chat_type, "
                    "sender_id, sender_name, is_self, type, text, ts, ts_precision, "
                    "resources_json, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        native_id,
                        chat_id,
                        chat_type,
                        SELF_USERID,
                        SELF_NAME,
                        1,
                        "text",
                        text,
                        to_rfc3339(ts),
                        "ms",
                        "[]",
                        json.dumps(
                            {
                                "mock": True,
                                "mentions": [dict(mention) for mention in mentions],
                                "client_msg_id": client_msg_id,
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
            quote_applied = False
            if reply_to_native_id:
                target = connection.execute(
                    "SELECT chat_id FROM mock_messages WHERE native_id = ?",
                    (reply_to_native_id,),
                ).fetchone()
                quote_applied = target is not None and str(target["chat_id"]) == chat_id
        return DriverSendResult(native_id=native_id, ts=ts, quote_applied=quote_applied)

    async def send_file(
        self,
        *,
        chat_id: str,
        chat_type: str,
        data: bytes,
        filename: str,
        mime: str,
        text: str | None,
        client_msg_id: str | None,
    ) -> DriverSendFileResult:
        self._require_login()
        result = await asyncio.to_thread(
            self._send_file_sync,
            chat_id,
            chat_type,
            data,
            filename,
            mime,
            text,
            client_msg_id,
        )
        self._touch()
        return result

    def _send_file_sync(
        self,
        chat_id: str,
        chat_type: str,
        data: bytes,
        filename: str,
        mime: str,
        text: str | None,
        client_msg_id: str | None,
    ) -> DriverSendFileResult:
        ts = now_utc()
        with self._lock, closing(self._connect()) as connection, connection:
            native_id = _outgoing_file_native_id(connection, client_msg_id)
            self._ensure_conversation(connection, chat_id, chat_type, chat_id)
            resource_id = "res-" + hashlib.sha1(
                f"{native_id}|{filename}".encode("utf-8")
            ).hexdigest()[:12]
            kind = "image" if mime.startswith("image/") else "file"
            display_text = (text or "").strip() or filename
            existing = connection.execute(
                "SELECT ts FROM mock_messages WHERE native_id = ?", (native_id,)
            ).fetchone()
            if existing is not None:
                ts = _safe_parse(existing["ts"]) or ts
            else:
                connection.execute(
                    "INSERT INTO mock_messages (native_id, chat_id, chat_type, "
                    "sender_id, sender_name, is_self, type, text, ts, ts_precision, "
                    "resources_json, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        native_id,
                        chat_id,
                        chat_type,
                        SELF_USERID,
                        SELF_NAME,
                        1,
                        kind,
                        display_text,
                        to_rfc3339(ts),
                        "ms",
                        json.dumps(
                            [
                                {
                                    "resource_id": resource_id,
                                    "kind": kind,
                                    "filename": filename,
                                    "size": len(data),
                                    "mime": mime,
                                }
                            ],
                            ensure_ascii=False,
                        ),
                        json.dumps({"mock": True, "client_msg_id": client_msg_id}, ensure_ascii=False),
                    ),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO mock_resources "
                    "(native_msg_id, resource_id, filename, mime, size, data) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (native_id, resource_id, filename, mime, len(data), data),
                )
            caption_native_id: str | None = None
            if (text or "").strip():
                caption_native_id = "cap-" + hashlib.sha1(
                    native_id.encode("utf-8")
                ).hexdigest()[:20]
                connection.execute(
                    "INSERT OR IGNORE INTO mock_messages (native_id, chat_id, chat_type, "
                    "sender_id, sender_name, is_self, type, text, ts, ts_precision, "
                    "resources_json, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        caption_native_id,
                        chat_id,
                        chat_type,
                        SELF_USERID,
                        SELF_NAME,
                        1,
                        "text",
                        (text or "").strip(),
                        to_rfc3339(ts),
                        "ms",
                        "[]",
                        json.dumps({"mock": True, "caption_of": native_id}, ensure_ascii=False),
                    ),
                )
        return DriverSendFileResult(
            native_id=native_id, ts=ts, caption_native_id=caption_native_id
        )

    def _ensure_conversation(
        self,
        connection: sqlite3.Connection,
        chat_id: str,
        chat_type: str,
        title: str,
    ) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO mock_conversations"
            "(chat_id, chat_type, title, unread) VALUES (?, ?, ?, 0)",
            (chat_id, chat_type, title or chat_id),
        )

    async def close(self) -> None:
        """No persistent connection is held; nothing to release."""


# ------------------------------------------------------------------ helpers


def _resource_to_dict(resource: DriverResource) -> dict[str, Any]:
    return {
        "resource_id": resource.resource_id,
        "kind": resource.kind,
        "filename": resource.filename,
        "size": resource.size,
        "mime": resource.mime,
    }


def _row_to_message(row: sqlite3.Row) -> DriverMessage:
    try:
        raw_resources = json.loads(str(row["resources_json"]))
    except ValueError:
        raw_resources = []
    resources: list[DriverResource] = []
    if isinstance(raw_resources, list):
        for entry in raw_resources:
            if not isinstance(entry, dict):
                continue
            resources.append(
                DriverResource(
                    resource_id=str(entry.get("resource_id") or ""),
                    kind=str(entry.get("kind") or "file"),
                    filename=str(entry.get("filename") or ""),
                    size=int(entry.get("size") or 0),
                    mime=str(entry.get("mime") or "application/octet-stream"),
                )
            )
    try:
        raw = json.loads(str(row["raw_json"]))
    except ValueError:
        raw = {}
    ts = _safe_parse(row["ts"]) or now_utc()
    return DriverMessage(
        native_id=str(row["native_id"]),
        chat_id=str(row["chat_id"]),
        chat_type=str(row["chat_type"]),
        sender_id=str(row["sender_id"]),
        sender_name=str(row["sender_name"]),
        is_self=bool(row["is_self"]),
        type=str(row["type"]),
        text=str(row["text"]),
        ts=ts,
        ts_precision=str(row["ts_precision"]),
        resources=tuple(resources),
        raw=raw if isinstance(raw, dict) else {},
    )


def _safe_parse(value: Any) -> datetime | None:
    try:
        return parse_rfc3339(str(value) if value is not None else None)
    except ValueError:
        return None


def _parse_cursor(cursor: str | None) -> int:
    if cursor is None or not str(cursor).strip():
        return 0
    try:
        offset = int(str(cursor).strip())
    except ValueError as exc:
        raise BridgeError.bad_request("cursor 无效") from exc
    if offset < 0:
        raise BridgeError.bad_request("cursor 无效")
    return offset


def _next_mock_seq(connection: sqlite3.Connection, name: str) -> int:
    row = connection.execute(
        "SELECT value FROM mock_counters WHERE name = ?", (name,)
    ).fetchone()
    value = int(row["value"]) if row is not None else 0
    value += 1
    connection.execute(
        "INSERT INTO mock_counters(name, value) VALUES(?, ?) "
        "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
        (name, value),
    )
    return value


def _outgoing_native_id(
    connection: sqlite3.Connection, client_msg_id: str | None
) -> str:
    if client_msg_id and client_msg_id.strip():
        digest = hashlib.sha1(client_msg_id.strip().encode("utf-8")).hexdigest()[:20]
        return f"out-c-{digest}"
    return f"out-{_next_mock_seq(connection, 'out_msg_seq')}"


def _outgoing_file_native_id(
    connection: sqlite3.Connection, client_msg_id: str | None
) -> str:
    if client_msg_id and client_msg_id.strip():
        digest = hashlib.sha1(client_msg_id.strip().encode("utf-8")).hexdigest()[:20]
        return f"file-c-{digest}"
    return f"file-{_next_mock_seq(connection, 'out_file_seq')}"


__all__ = ["MockDriver"]
