"""Driver abstraction: the only thing that knows how to talk to a WeCom client.

Contract layer (``bridge.app.service`` + ``bridge.app.api``) is implementation
agnostic. A driver supplies raw facts — the client's own message identity, raw
timestamps, resource bytes — and the contract layer turns them into wire models
and stable ``sc:`` msg ids.

Swapping implementations is meant to be a one-line deployment change: implement
:class:`Driver`, register it in ``bridge.app.drivers`` and set ``BRIDGE_DRIVER``.
All methods are ``async`` so a real driver can await UIA automation, client IPC
or its own event queue without changing the contract layer.

Identity contract (read this before writing a driver):

* every :class:`DriverMessage` must have a poll-stable identity — either the
  client's real ``native_id`` or a ``logical_key`` derived deterministically
  from fields that do not change between polls;
* every :class:`DriverSendResult` / :class:`DriverSendFileResult` must return the
  **same** ``native_id`` (or, without one, the same ``logical_key``) that the
  echoed message will expose from ``list_messages``. This is what makes
  ``POST /v1/send`` and the later ``GET /v1/messages`` agree on one ``msg_id``;
* a driver that cannot honour the send half must advertise
  ``send_receipt=False`` in ``/v1/capabilities`` so Relay enables its content
  window fallback. That declaration does **not** buy the bridge a fallback
  identity: a send that returns neither ``native_id`` nor ``logical_key`` gets
  ``502 send_failed`` with the fixed ``[driver_contract_violation] `` message
  prefix and leaves an ``unknown`` receipt (the message may already be in the
  client; the same key will never call the driver again);
* **retryable means not delivered**: a ``send_text`` / ``send_file`` that raises
  a *retryable* ``BridgeError`` (``retryable=true``, e.g. ``client_not_running``
  or ``ui_not_found``) **must** guarantee the message was not handed to the
  client. If it may already have been delivered, raise a non-retryable
  ``send_failed`` instead — otherwise the bridge records ``unknown`` and a
  caller following ``retryable=true`` would be invited to duplicate the message.
  ``429 rate_limited`` is the only retryable code the write path treats as an
  unambiguous pre-delivery rejection (it may reopen the same ``client_msg_id``).
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable


@dataclass(frozen=True, slots=True)
class DriverHealth:
    """Raw liveness facts; the contract layer derives ``ok`` from them."""

    state: str
    logged_in: bool
    version: str
    last_event_at: datetime | None
    queue_depth: int = 0


@dataclass(frozen=True, slots=True)
class DriverSelf:
    userid: str
    name: str
    avatar_url: str = ""
    corp_id: str = ""
    corp_name: str = ""


@dataclass(frozen=True, slots=True)
class DriverCapabilities:
    """What this driver can actually promise; Relay degrades on top of it."""

    profile: str
    stable_ids: bool
    per_message_ts: bool
    history_backfill: str
    file_original: bool
    send_receipt: bool
    quote_reply: bool
    mentions: bool
    contacts: str
    group_members: bool


@dataclass(frozen=True, slots=True)
class DriverConversation:
    chat_id: str
    chat_type: str
    title: str
    last_msg_at: datetime | None
    unread: int = 0


@dataclass(frozen=True, slots=True)
class DriverResource:
    resource_id: str
    kind: str
    filename: str
    size: int
    mime: str


@dataclass(frozen=True, slots=True)
class DriverMessage:
    """One message as the client sees it.

    ``native_id`` is the client data-layer id when the driver has one (the
    ``bridge`` profile). ``uia``-style drivers without one must supply a
    ``logical_key`` that is stable across polls, because the SQLite registry
    assigns the public ``msg_id`` on first sight and must recognise the message
    on every later poll.
    """

    chat_id: str
    chat_type: str
    sender_id: str
    sender_name: str
    is_self: bool
    type: str
    text: str
    ts: datetime
    ts_precision: str
    resources: tuple[DriverResource, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)
    native_id: str | None = None
    logical_key: str | None = None

    def __post_init__(self) -> None:
        if not self.native_id and not self.logical_key:
            raise ValueError(
                "DriverMessage 必须提供 native_id 或 logical_key，否则 msg_id 无法跨轮询稳定"
            )
        if self.ts.tzinfo is None:
            raise ValueError("DriverMessage.ts 必须带时区")


@dataclass(frozen=True, slots=True)
class DriverMessagePage:
    items: Sequence[DriverMessage]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class DriverResourceBytes:
    """Whole-resource payload for genuinely small in-memory resources.

    Prefer :class:`DriverResourceStream` for anything that may approach
    ``BRIDGE_MAX_DOWNLOAD_BYTES``: the contract layer enforces the download cap
    while a stream is being read, so an oversized resource is aborted mid-read
    instead of being buffered first (R8). The bytes form is still accepted and
    capped, but the driver has already paid the memory cost by then.
    """

    data: bytes
    filename: str
    mime: str = "application/octet-stream"


@dataclass(frozen=True, slots=True)
class DriverResourceStream:
    """Incrementally delivered resource bytes (R8).

    ``chunks`` is an async generator owned by the driver. The contract layer
    counts every chunk against ``BRIDGE_MAX_DOWNLOAD_BYTES`` and closes the
    generator as soon as the cap is exceeded, so the rest of the resource is
    never pulled into memory. Exceptions raised mid-stream are mapped like any
    other read-path driver failure.
    """

    chunks: AsyncGenerator[bytes, None]
    filename: str
    mime: str = "application/octet-stream"


@dataclass(frozen=True, slots=True)
class DriverSendResult:
    """Native identity of the message that was just sent.

    A driver that cannot expose a stable ``native_id`` **must** fill
    ``logical_key`` with the exact same value it will return from
    ``list_messages`` for the echoed message (same ``DriverMessage.logical_key``
    formula). The contract layer then allocates the public ``msg_id`` from that
    key, which is what keeps ``POST /v1/send`` and the later
    ``GET /v1/messages`` in agreement. If the driver can do neither, the bridge
    answers ``502 send_failed`` with the ``[driver_contract_violation] `` prefix
    and keeps an ``unknown`` receipt instead of fabricating an identity;
    declaring ``send_receipt=False`` tells Relay to use its content window for
    the messages that do exist, but does not replace the send identity.
    """

    native_id: str | None
    ts: datetime
    quote_applied: bool = False
    logical_key: str | None = None


@dataclass(frozen=True, slots=True)
class DriverSendFileResult:
    """Native identity of the uploaded file message.

    ``logical_key`` carries the same requirement as :class:`DriverSendResult`.
    ``caption_native_id`` is the native id of the optional caption text message;
    when it is omitted the response carries ``caption_msg_id=null``, which means
    "caption unbound — Relay must not use it for dedupe". The bridge never
    fabricates a fallback key for the caption (F11).
    """

    native_id: str | None
    ts: datetime
    caption_native_id: str | None = None
    logical_key: str | None = None


@dataclass(frozen=True, slots=True)
class DriverContact:
    userid: str
    name: str
    kind: str
    avatar_url: str = ""


@dataclass(frozen=True, slots=True)
class DriverMember:
    userid: str
    name: str


@runtime_checkable
class Driver(Protocol):
    """Async protocol every bridge driver implements."""

    name: str

    async def close(self) -> None: ...

    async def health(self) -> DriverHealth: ...

    async def self_info(self) -> DriverSelf: ...

    async def capabilities(self) -> DriverCapabilities: ...

    async def list_conversations(
        self, *, since: datetime | None, limit: int
    ) -> Sequence[DriverConversation]: ...

    async def list_messages(
        self,
        *,
        chat_id: str,
        since: datetime | None,
        limit: int,
        cursor: str | None,
    ) -> DriverMessagePage: ...

    async def read_resource(
        self, *, native_msg_id: str, resource_id: str
    ) -> DriverResourceBytes | DriverResourceStream: ...

    async def send_text(
        self,
        *,
        chat_id: str,
        chat_type: str,
        text: str,
        reply_to_native_id: str | None,
        mentions: Sequence[Mapping[str, str]],
        client_msg_id: str | None,
    ) -> DriverSendResult: ...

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
    ) -> DriverSendFileResult: ...

    async def list_contacts(
        self, *, query: str, limit: int
    ) -> Sequence[DriverContact]: ...

    async def list_members(self, *, chat_id: str) -> Sequence[DriverMember]: ...


__all__ = [
    "Driver",
    "DriverCapabilities",
    "DriverContact",
    "DriverConversation",
    "DriverHealth",
    "DriverMember",
    "DriverMessage",
    "DriverMessagePage",
    "DriverResource",
    "DriverResourceBytes",
    "DriverResourceStream",
    "DriverSelf",
    "DriverSendFileResult",
    "DriverSendResult",
]
