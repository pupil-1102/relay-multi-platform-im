from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class EventBus:
    """Small in-process pub/sub used by the WebSocket hub.

    Slow consumers are protected by a bounded queue: the oldest event is dropped
    rather than blocking message ingestion.

    Events are **owner-scoped**: a subscriber registered for user X receives
    only events published with ``owner_id=X``. Before this, one global queue per
    WebSocket fanned every event out to every logged-in browser. In multi-user
    deployments the Feishu personal mirror runs once per connected owner, so a
    message operator A sent through Relay was re-ingested by operator B's mirror
    as an *inbound* message and its ``message.created`` event reached A's
    browser too — the "sent a message, then a 'new message' toast popped up"
    bug (and a cross-account message-preview leak).

    Semantics:

    * ``subscribe(owner_id="alice")`` -> receives events published with
      ``owner_id="alice"`` only.
    * ``subscribe()`` (no owner) -> receives everything. Used by tests and
      internal consumers; the production WebSocket endpoint always passes the
      authenticated user id.
    * ``publish(..., owner_id=None)`` -> only reaches owner-less subscribers and
      logs a warning when owner-scoped subscribers exist. Forgetting ``owner_id``
      therefore fails toward "not delivered" instead of leaking to everyone.
    """

    def __init__(self, max_queue: int = 200) -> None:
        self._max_queue = max_queue
        # queue -> owner id (None = receives every event)
        self._subscribers: dict[asyncio.Queue[dict[str, Any]], str | None] = {}
        self._lock = asyncio.Lock()

    async def subscribe(self, owner_id: str | None = None) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue)
        async with self._lock:
            self._subscribers[queue] = owner_id
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            self._subscribers.pop(queue, None)

    async def publish(
        self, event_type: str, data: dict[str, Any], *, owner_id: str | None = None
    ) -> None:
        event = {"type": event_type, "data": data}
        async with self._lock:
            subscribers = list(self._subscribers.items())
        if owner_id is None and any(owner is not None for _, owner in subscribers):
            logger.warning(
                "event %s published without owner_id; owner-scoped subscribers skipped it",
                event_type,
            )
        for queue, owner in subscribers:
            if owner is not None and owner != owner_id:
                continue
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass
