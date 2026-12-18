"""Cross-account event isolation.

Production bug: in a multi-user deployment, right after user A sent a Feishu
message (and the send succeeded), A's browser still popped a "新消息" toast for
that same message.

Chain of events (reconstructed from the production DB and the logs):

* Every connected owner runs its own ``FeishuUserMirror``. A message A sends
  appears in the platform chat list of B's mirror too; for B it is a message
  from another person, so B's mirror ingests it as an **inbound** row owned by B
  (this is what the 64 same-``platform_msg_id`` pairs in production were:
  outbound for A + inbound for B).
* ``ingest_message`` published ``message.created`` for that inbound row.
* ``EventBus.publish`` fanned the event out to EVERY WebSocket subscriber, and
  ``Layout.tsx`` shows a toast for ``direction === "inbound"``. So A got
  "新消息 · 管理员：测试1" for the message A had just sent.

Two independent defects, both fixed here:

1. events carried no owner, and the bus had no per-user routing
   -> ``EventBus.subscribe(owner_id=...)`` + owner-scoped ``publish`` +
      ``ws.py`` subscribing with the authenticated user id;
2. every publish site had to pass the owning user, or the event would silently
   vanish for owner-scoped subscribers
   -> a source-level invariant test fails if a call site omits it.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from backend.app.api import ws as ws_api
from backend.app.security import create_session_token
from backend.app.services.events import EventBus


# --------------------------------------------------------------------------
# EventBus: routing semantics
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_scoped_subscriber_gets_only_its_own_events():
    bus = EventBus()
    alice = await bus.subscribe(owner_id="alice")
    bob = await bus.subscribe(owner_id="bob")

    await bus.publish("message.created", {"text": "from alice"}, owner_id="alice")

    first = alice.get_nowait()
    assert first["type"] == "message.created"
    assert first["data"]["text"] == "from alice"
    assert bob.empty(), "another user's event must never reach bob's socket"


@pytest.mark.asyncio
async def test_publish_reaches_both_parties_only_through_their_own_events():
    bus = EventBus()
    alice = await bus.subscribe(owner_id="alice")
    bob = await bus.subscribe(owner_id="bob")

    await bus.publish("message.created", {"text": "for alice"}, owner_id="alice")
    await bus.publish("message.created", {"text": "for bob"}, owner_id="bob")

    assert alice.get_nowait()["data"]["text"] == "for alice"
    assert bob.get_nowait()["data"]["text"] == "for bob"
    assert alice.empty() and bob.empty()


@pytest.mark.asyncio
async def test_unowned_publish_never_leaks_to_owner_scoped_subscribers():
    """Forgetting owner_id fails toward "not delivered", not "delivered to all"."""
    bus = EventBus()
    alice = await bus.subscribe(owner_id="alice")

    await bus.publish("message.created", {"text": "mystery"})

    assert alice.empty(), "an event with no owner must not reach an owner's socket"


@pytest.mark.asyncio
async def test_unowned_subscriber_is_backwards_compatible():
    """``subscribe()`` with no owner still sees everything (tests / internal)."""
    bus = EventBus()
    everyone = await bus.subscribe()
    await bus.publish("message.created", {"text": "x"}, owner_id="alice")
    await bus.publish("message.created", {"text": "y"})
    assert [e["data"]["text"] for e in _drain(everyone)] == ["x", "y"]


def _drain(queue: asyncio.Queue) -> list[dict]:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


@pytest.mark.asyncio
async def test_unsubscribe_drops_the_queue():
    bus = EventBus()
    queue = await bus.subscribe(owner_id="alice")
    await bus.unsubscribe(queue)
    await bus.publish("message.created", {"text": "x"}, owner_id="alice")
    assert queue.empty()


@pytest.mark.asyncio
async def test_slow_subscriber_drops_oldest_without_blocking_publish():
    bus = EventBus(max_queue=2)
    queue = await bus.subscribe(owner_id="alice")
    for index in range(5):
        await bus.publish("message.created", {"n": index}, owner_id="alice")
    assert [item["data"]["n"] for item in _drain(queue)] == [3, 4]


@pytest.mark.asyncio
async def test_no_owner_events_are_never_delivered_to_scoped_subscribers():
    """A publish without an owner is dropped for scoped queues but keeps working
    for owner-less queues, so a missed annotation is visible in tests."""
    bus = EventBus()
    scoped = await bus.subscribe(owner_id="alice")
    unscoped = await bus.subscribe()

    await bus.publish("task.updated", {"id": "t1"})

    assert scoped.empty()
    assert len(_drain(unscoped)) == 1


# --------------------------------------------------------------------------
# WebSocket endpoint: subscription is bound to the session user
# --------------------------------------------------------------------------


def _ws_app(settings, bus: EventBus) -> FastAPI:
    app = FastAPI()
    app.state.settings = settings
    app.state.bus = bus
    app.include_router(ws_api.router)
    return app


def _connect(app: FastAPI, settings, user_id: str) -> TestClient:
    """A TestClient whose cookie jar carries ``user_id``'s session cookie."""
    client = TestClient(app)
    client.cookies.set(settings.session_cookie, create_session_token(user_id, settings))
    return client


def test_websocket_only_receives_events_owned_by_the_session_user():
    settings = _SettingsStub()
    bus = EventBus()
    app = _ws_app(settings, bus)

    with _connect(app, settings, "alice") as alice_client, _connect(
        app, settings, "bob"
    ) as bob_client:
        with alice_client.websocket_connect("/ws") as alice_ws, bob_client.websocket_connect(
            "/ws"
        ) as bob_ws:
            hello = alice_ws.receive_json()
            assert hello["type"] == "hello"
            assert hello["data"]["user_id"] == "alice"
            bob_ws.receive_json()  # bob's hello

            # Produce in the app's event loop, the way a service would.
            portal = alice_client.portal
            assert portal is not None

            async def _send() -> None:
                await bus.publish(
                    "message.created", {"text": "for alice"}, owner_id="alice"
                )

            portal.call(_send)

            assert alice_ws.receive_json() == {
                "type": "message.created",
                "data": {"text": "for alice"},
            }
            # Bob must not receive a frame for alice's event: a ping answered
            # with pong proves the loop is alive and no message was queued.
            bob_ws.send_json("ping")
            assert bob_ws.receive_json()["type"] == "pong"


def test_websocket_without_a_session_is_closed():
    settings = _SettingsStub()
    app = _ws_app(settings, EventBus())
    client = TestClient(app)
    with pytest.raises(Exception):
        with client.websocket_connect("/ws") as socket:
            socket.receive_json()


class _SettingsStub:
    session_cookie = "relay_session"
    demo_mode = False
    session_ttl_seconds = 3600
    secret_key = "test-secret-key-for-websocket-isolation"


# --------------------------------------------------------------------------
# Invariant: every publish site must carry the owning user id
# --------------------------------------------------------------------------

from pathlib import Path  # noqa: E402

_APP = Path(__file__).resolve().parents[1] / "app"


def test_every_publish_call_passes_an_owner():
    """A new event site that forgets owner_id would silently never be shown."""
    import ast

    offenders: list[str] = []
    for path in _APP.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr != "publish":
                continue
            if not isinstance(func.value, ast.Name) or func.value.id != "bus":
                continue
            if not any(keyword.arg == "owner_id" for keyword in node.keywords):
                offenders.append(f"{path.relative_to(_APP)}:{node.lineno}")
    assert not offenders, (
        "bus.publish must pass owner_id=<owning user id> so events only reach "
        f"that user's browser: {offenders}"
    )


def test_websocket_subscribes_with_the_authenticated_user():
    source = (ws_api.__file__ and Path(ws_api.__file__).read_text(encoding="utf-8")) or ""
    assert "bus.subscribe(owner_id=user_id)" in source
