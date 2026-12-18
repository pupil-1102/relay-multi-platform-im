"""P3 hardening: the eight items the t6 review left for the real driver (R1-R8).

Every test names its ``R`` so the acceptance list can be replayed one by one.
The scenarios are deliberately driver-level (hostile driver output, injected
SQLite busy, interrupted migration, chunked bodies, streaming resources): these
are exactly the failure modes the mock happy path cannot show.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from dataclasses import replace

import pytest

from support import TOKEN, assert_envelope

import bridge.app.registry as registry_module
from bridge.app.drivers.base import (
    DriverMessage,
    DriverMessagePage,
    DriverResource,
    DriverResourceBytes,
    DriverResourceStream,
    DriverSendFileResult,
    DriverSendResult,
)
from bridge.app.drivers.mock import MockDriver
from bridge.app.errors import BridgeError
from bridge.app.registry import (
    RECEIPT_FAILED,
    RECEIPT_PENDING,
    RECEIPT_RETRYABLE,
    RECEIPT_SENT,
    RECEIPT_UNKNOWN,
    REGISTRY_REQUEST_BUDGET_SECONDS,
    SqliteRegistry,
    registry_request_budget,
)
from bridge.app.timefmt import now_utc, to_rfc3339

# --------------------------------------------------------------------- helpers


def seed_image(client, auth):
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    assert response.status_code == 200, response.text
    return next(item for item in response.json()["items"] if item["resources"])


def registry_of(client):
    return client.app.state.service._registry


def rows(db_path, query, params=()):
    with sqlite3.connect(db_path) as connection:
        return connection.execute(query, params).fetchall()


def send_body(**overrides):
    body = {"chat_id": "zhangsan", "chat_type": "direct", "text": "p3-hardening"}
    body.update(overrides)
    return body


class CountingDriver(MockDriver):
    """Mock driver that records how often the send path reached it."""

    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.send_text_calls = 0
        self.send_file_calls = 0

    async def send_text(self, **kwargs):  # noqa: ANN003
        self.send_text_calls += 1
        return await super().send_text(**kwargs)

    async def send_file(self, **kwargs):  # noqa: ANN003
        self.send_file_calls += 1
        return await super().send_file(**kwargs)


class LogicalOnlyDriver(MockDriver):
    """``uia``-style driver: no native ids, only poll-stable logical keys."""

    @staticmethod
    def logical_key(chat_id: str, sender_id: str, ts) -> str:  # noqa: ANN001
        return f"{chat_id}|{sender_id}|{to_rfc3339(ts)}"

    async def list_messages(self, **kwargs):  # noqa: ANN003
        page = await super().list_messages(**kwargs)
        items = [
            replace(
                message,
                native_id=None,
                logical_key=self.logical_key(
                    message.chat_id, message.sender_id, message.ts
                ),
            )
            for message in page.items
        ]
        return DriverMessagePage(items=items, next_cursor=page.next_cursor)


# ============================================= R1/F4 — driver id charset policy


class BadChatIdDriver(MockDriver):
    async def list_messages(self, **kwargs):  # noqa: ANN003
        page = await super().list_messages(**kwargs)
        items = [replace(message, chat_id="a/b") for message in page.items]
        return DriverMessagePage(items=items, next_cursor=page.next_cursor)


class BadConversationChatIdDriver(MockDriver):
    async def list_conversations(self, **kwargs):  # noqa: ANN003
        conversations = await super().list_conversations(**kwargs)
        return [replace(row, chat_id="a\\b") for row in conversations]


class BadResourceIdDriver(MockDriver):
    def __init__(self, bad_resource_id: str, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.bad_resource_id = bad_resource_id

    async def list_messages(self, **kwargs):  # noqa: ANN003
        page = await super().list_messages(**kwargs)
        items = []
        for message in page.items:
            if message.resources:
                resources = tuple(
                    replace(resource, resource_id=self.bad_resource_id)
                    for resource in message.resources
                )
                items.append(replace(message, resources=resources))
            else:
                items.append(message)
        return DriverMessagePage(items=items, next_cursor=page.next_cursor)


@pytest.mark.parametrize(
    "bad_resource_id",
    ["a/b", "a\\b", "..\\secret", "a\x00b", "a b"],
    ids=["slash", "backslash", "dotdot", "nul", "space"],
)
def test_f4_bad_resource_id_is_skipped_not_registered(
    client_factory, settings, auth, bad_resource_id
):
    """F4: one hostile resource id drops that resource only; the page stays 200.

    The skipped id is never registered, so no download URL can 404 forever.
    """
    driver = BadResourceIdDriver(bad_resource_id, db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)

    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 3, items
    image = next(item for item in items if item["msg_id"] == "sc:seed-3")
    assert image["resources"] == [], "坏 resource_id 应只跳过该资源，而不是整页失败"
    # The message itself was addressable, so it is registered; the bad resource
    # id never reaches Relay (it is not part of any response URL).
    assert (
        rows(
            settings.db_path,
            "SELECT msg_id FROM msg_ids WHERE native_id = ?",
            ("seed-3",),
        )
        != []
    )


def test_f4_bad_message_chat_id_is_skipped_without_registration(
    client_factory, settings, auth
):
    client = client_factory(
        settings=settings, driver=BadChatIdDriver(db_path=settings.db_path)
    )
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"] == [], "坏 chat_id 的消息应被跳过，页面仍 200"
    assert rows(settings.db_path, "SELECT COUNT(*) FROM msg_ids")[0][0] == 0


def test_f4_bad_conversation_chat_id_is_skipped(
    client_factory, settings, auth
):
    client = client_factory(
        settings=settings,
        driver=BadConversationChatIdDriver(db_path=settings.db_path),
    )
    response = client.get("/v1/conversations", headers=auth)
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


def test_f4_confirming_ids_still_roundtrip(client, auth):
    """The whitelist must not reject the ids real bridge-profile drivers use."""
    image = seed_image(client, auth)
    resource = image["resources"][0]
    download = client.get(
        f"/v1/messages/{image['msg_id']}/resources/{resource['resource_id']}",
        headers=auth,
    )
    assert download.status_code == 200


class AtDollarDriver(MockDriver):
    """Realistic WeCom ids: group ids end in ``@chatroom``, user ids may use ``$``."""

    CHAT_ID = "12345678@chatroom"
    RESOURCE_ID = "file@2024"
    SENDER_ID = "user$1"

    async def list_conversations(self, **kwargs):  # noqa: ANN003
        return [
            replace(
                row,
                chat_id=self.CHAT_ID if index == 0 else row.chat_id,
            )
            for index, row in enumerate(
                await super().list_conversations(**kwargs)
            )
        ]

    async def list_messages(self, **kwargs):  # noqa: ANN003
        message = DriverMessage(
            chat_id=self.CHAT_ID,
            chat_type="group",
            sender_id=self.SENDER_ID,
            sender_name="用户$1",
            is_self=False,
            type="image",
            text="[图片]",
            ts=now_utc(),
            ts_precision="ms",
            native_id="native-at-dollar-1",
            resources=(
                DriverResource(
                    resource_id=self.RESOURCE_ID,
                    kind="image",
                    filename="报表.png",
                    size=3,
                    mime="image/png",
                ),
            ),
        )
        return DriverMessagePage(items=[message], next_cursor=None)

    async def read_resource(self, *, native_msg_id, resource_id):
        return DriverResourceBytes(
            data=b"png", filename="报表.png", mime="image/png"
        )


def test_f4_at_dollar_ids_pass_outbound_inbound_and_download(
    client_factory, settings, auth
):
    """Captain decision: @/$ are legal id characters in all three paths."""
    driver = AtDollarDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)

    conversations = client.get("/v1/conversations", headers=auth)
    assert conversations.status_code == 200, conversations.text
    assert AtDollarDriver.CHAT_ID in {
        item["chat_id"] for item in conversations.json()["items"]
    }

    messages = client.get(
        "/v1/messages",
        headers=auth,
        params={"chat_id": AtDollarDriver.CHAT_ID},
    )
    assert messages.status_code == 200, messages.text
    item = messages.json()["items"][0]
    assert item["chat_id"] == AtDollarDriver.CHAT_ID
    assert item["sender_id"] == AtDollarDriver.SENDER_ID
    assert item["resources"][0]["resource_id"] == AtDollarDriver.RESOURCE_ID

    download = client.get(
        f"/v1/messages/{item['msg_id']}/resources/"
        f"{AtDollarDriver.RESOURCE_ID}",
        headers=auth,
    )
    assert download.status_code == 200, download.text
    assert download.content == b"png"


# ============================================================ R2 — busy budget


def _always_busy(*, busy_timeout=None, sleep_seconds=1.0):  # noqa: ANN001
    time.sleep(sleep_seconds)
    raise sqlite3.OperationalError("database is locked")


def test_r2_busy_registry_read_returns_client_not_running_in_bounded_time(
    client_factory, auth, monkeypatch
):
    client = client_factory()
    monkeypatch.setattr(registry_of(client), "_connect", _always_busy)

    started = time.monotonic()
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 503, response.text
    assert_envelope(response.json(), code="client_not_running", retryable=True)
    assert elapsed < REGISTRY_REQUEST_BUDGET_SECONDS + 2.5, (
        f"持续 busy 的 registry 把请求挂住了 {elapsed:.1f}s"
    )


def test_r2_busy_registry_write_returns_send_failed_in_bounded_time(
    client_factory, auth, monkeypatch
):
    client = client_factory()
    monkeypatch.setattr(registry_of(client), "_connect", _always_busy)

    started = time.monotonic()
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="r2-busy-1"),
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    assert elapsed < REGISTRY_REQUEST_BUDGET_SECONDS + 2.5


def test_r2_budget_is_shared_across_all_registry_calls_of_one_request(
    tmp_root, monkeypatch
):
    """F1: the allowance counts busy waits only, and is shared by all calls."""
    path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    registry = SqliteRegistry(path)
    original_connect = registry._connect
    attempts = {"n": 0}

    def busy_every_other_attempt(*, busy_timeout=None):  # noqa: ANN001
        attempts["n"] += 1
        if attempts["n"] % 2 == 1:
            time.sleep(0.2)
            raise sqlite3.OperationalError("database is locked")
        return original_connect(busy_timeout=busy_timeout)

    monkeypatch.setattr(registry, "_connect", busy_every_other_attempt)
    successful_calls = 0
    started = time.monotonic()
    with pytest.raises(BridgeError) as excinfo:
        with registry_request_budget(mode="read", seconds=1.0):
            for _ in range(20):
                registry.lookup_native(driver="d", msg_id="sc:nothing")
                successful_calls += 1
    elapsed = time.monotonic() - started

    assert excinfo.value.code == "client_not_running"
    # Without sharing, every call would start with a fresh 1s allowance and all
    # 20 would succeed; sharing stops the loop in a bounded number of calls.
    assert 0 < successful_calls <= 6, successful_calls
    assert elapsed < 2.0, elapsed


class SlowDriver(MockDriver):
    """A real driver may legitimately spend seconds inside one call (F1)."""

    def __init__(self, *, delay: float, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.delay = delay

    async def list_messages(self, **kwargs):  # noqa: ANN003
        await asyncio.sleep(self.delay)
        return await super().list_messages(**kwargs)

    async def send_text(self, **kwargs):  # noqa: ANN003
        await asyncio.sleep(self.delay)
        return await super().send_text(**kwargs)

    async def send_file(self, **kwargs):  # noqa: ANN003
        await asyncio.sleep(self.delay)
        return await super().send_file(**kwargs)


def test_f1_slow_driver_send_still_returns_200(
    client_factory, settings, auth
):
    delay = REGISTRY_REQUEST_BUDGET_SECONDS + 0.2
    driver = SlowDriver(delay=delay, db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)

    started = time.monotonic()
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="f1-slow-send"),
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 200, response.text
    assert elapsed > REGISTRY_REQUEST_BUDGET_SECONDS, (
        "driver 用时没有超过旧的墙钟预算，这个回归用例证明不了口径已改"
    )


def test_f1_slow_driver_messages_still_returns_200(
    client_factory, settings, auth
):
    delay = REGISTRY_REQUEST_BUDGET_SECONDS + 0.2
    driver = SlowDriver(delay=delay, db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)

    started = time.monotonic()
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 3
    assert elapsed > REGISTRY_REQUEST_BUDGET_SECONDS


class ManyMessagesDriver(MockDriver):
    """Returns a full page so many (slow but unlocked) registry ops are needed."""

    async def list_messages(self, **kwargs):  # noqa: ANN003
        base = now_utc()
        return DriverMessagePage(
            items=[
                DriverMessage(
                    chat_id="zhangsan",
                    chat_type="direct",
                    sender_id="sender",
                    sender_name="S",
                    is_self=False,
                    type="text",
                    text=f"slow-page-{index}",
                    ts=base,
                    ts_precision="ms",
                    native_id=None,
                    logical_key=f"slow-page-{index}",
                )
                for index in range(50)
            ],
            next_cursor=None,
        )


def test_f1_slow_but_idle_registry_page_is_not_503(
    client_factory, settings, auth, monkeypatch
):
    """F1: 50 messages × 40ms unlocked connections must not trip a lock budget."""
    driver = ManyMessagesDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    registry = registry_of(client)
    original_connect = registry._connect

    def slow_connect(*, busy_timeout=None):  # noqa: ANN001
        time.sleep(0.04)
        return original_connect(busy_timeout=busy_timeout)

    monkeypatch.setattr(registry, "_connect", slow_connect)
    started = time.monotonic()
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 50
    assert elapsed > REGISTRY_REQUEST_BUDGET_SECONDS, (
        "registry 总耗时没有超过旧墙钟预算，用例证明不了口径已改"
    )


def test_f1_budget_error_message_distinguishes_exhaustion_from_locked(
    tmp_root, monkeypatch
):
    # Exhausted-by-busy-waiting path: slow locked attempts.
    slow_registry = SqliteRegistry(
        tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    )
    monkeypatch.setattr(slow_registry, "_connect", _always_busy)
    with pytest.raises(BridgeError) as exhausted:
        slow_registry.lookup_native(driver="d", msg_id="sc:x")
    assert "预算" in exhausted.value.message
    assert "SQLite locked/busy 重试" not in exhausted.value.message

    # Retries-exhausted path: an instantly locked database.
    fast_registry = SqliteRegistry(
        tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    )

    def instant_busy(*, busy_timeout=None):  # noqa: ANN001
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(fast_registry, "_connect", instant_busy)
    with pytest.raises(BridgeError) as retried:
        fast_registry.lookup_native(driver="d", msg_id="sc:x")
    assert "SQLite locked/busy 重试" in retried.value.message
    assert "预算" not in retried.value.message


def test_r2_locked_registry_write_maps_to_send_failed(tmp_root, monkeypatch):
    registry = SqliteRegistry(
        tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    )
    monkeypatch.setattr(registry, "_connect", _always_busy)
    started = time.monotonic()
    with pytest.raises(BridgeError) as excinfo:
        registry.put_receipt(
            driver="d",
            client_msg_id="locked-write",
            kind="text",
            msg_id="sc:x",
            response={"msg_id": "sc:x", "ts": "x", "quote_applied": False},
        )
    assert excinfo.value.code == "send_failed"
    assert excinfo.value.status_code == 502
    assert time.monotonic() - started < REGISTRY_REQUEST_BUDGET_SECONDS + 2.5


# ================================================= R3 — non conforming driver


class NonConformingDriver(MockDriver):
    """Returns neither ``native_id`` nor ``logical_key`` on send."""

    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.send_calls = 0

    async def send_text(self, **kwargs):  # noqa: ANN003
        self.send_calls += 1
        result = await super().send_text(**kwargs)
        return DriverSendResult(
            native_id=None, ts=result.ts, quote_applied=result.quote_applied
        )

    async def send_file(self, **kwargs):  # noqa: ANN003
        self.send_calls += 1
        result = await super().send_file(**kwargs)
        return DriverSendFileResult(
            native_id=None, ts=result.ts, caption_native_id=None
        )


def _assert_unknown_502(response) -> None:
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    message = response.json()["error"]["message"]
    assert "消息可能已送达" in message
    assert "换一个" not in message and "换新" not in message
    assert "client_msg_id" not in message


def test_f2_non_conforming_text_send_is_unknown_not_failed(
    client_factory, settings, auth
):
    driver = NonConformingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    body = send_body(client_msg_id="r3-text-1")

    response = client.post("/v1/send", headers=auth, json=body)
    _assert_unknown_502(response)
    assert response.json()["error"]["message"].startswith(
        "[driver_contract_violation]"
    )
    assert driver.send_calls == 1

    # The message was already delivered; the receipt must be "unknown", never
    # "failed", and a retry with the same id must not call the driver again.
    stored = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("r3-text-1",),
    )
    assert stored == [(RECEIPT_UNKNOWN,)]
    assert rows(settings.db_path, "SELECT COUNT(*) FROM msg_ids")[0][0] == 0

    retry = client.post("/v1/send", headers=auth, json=body)
    _assert_unknown_502(retry)
    assert driver.send_calls == 1


def test_f2_non_conforming_file_send_is_unknown(
    client_factory, settings, auth
):
    driver = NonConformingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send-file",
        headers=auth,
        data={"chat_id": "zhangsan", "client_msg_id": "r3-file-1"},
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    _assert_unknown_502(response)
    assert driver.send_calls == 1
    stored = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("r3-file-1",),
    )
    assert stored == [(RECEIPT_UNKNOWN,)]


# ============================================ R4/F6 — reply_to_msg_id checks


@pytest.mark.parametrize(
    "reply_to",
    [
        "not-an-id",
        "sc:",
        "sc:../x",
        "sc:a\x00b",
        "sc:" + "x" * 178,
        "sc:中文",
    ],
    ids=["no-prefix", "empty-stem", "dotdot", "nul", "too-long", "non-ascii"],
)
def test_f6_malformed_reply_to_msg_id_is_bad_request(client, auth, reply_to):
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(reply_to_msg_id=reply_to),
    )
    assert response.status_code == 400, response.text
    assert_envelope(response.json(), code="bad_request", retryable=False)
    assert "reply_to_msg_id" in response.json()["error"]["message"]


def test_f6_unknown_but_wellformed_reply_target_degrades(
    client_factory, settings, auth
):
    """F6: a valid id this bridge no longer knows means quote_unsupported."""
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(
            reply_to_msg_id="sc:never-allocated", client_msg_id="f6-unknown-1"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["quote_applied"] is False
    assert driver.send_text_calls == 1, "降级后应正常发送，而不是 400 拒绝"
    stored = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("f6-unknown-1",),
    )
    assert stored == [(RECEIPT_SENT,)]


def test_f6_malformed_quote_never_calls_driver_or_writes_a_receipt(
    client_factory, settings, auth
):
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(reply_to_msg_id="sc:../bad", client_msg_id="f6-bad-1"),
    )
    assert response.status_code == 400
    assert driver.send_text_calls == 0
    assert rows(settings.db_path, "SELECT COUNT(*) FROM send_receipts")[0][0] == 0


def test_f6_retention_purged_target_degrades_to_plain_send(
    client_factory, settings, auth, monkeypatch
):
    """A target allocated before a registry purge/DB switch must not fail 400."""
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    target = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    ).json()["items"][0]["msg_id"]
    registry = registry_of(client)

    def forget_target(**kwargs):  # noqa: ANN003 - simulate retention/DB rebuild
        return (False, None)

    monkeypatch.setattr(registry, "lookup_target", forget_target)
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(reply_to_msg_id=target, client_msg_id="f6-purged-1"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["quote_applied"] is False
    assert driver.send_text_calls == 1


class AlwaysClaimsQuoteDriver(MockDriver):
    """Misbehaving driver: claims a quote even when it was given no target."""

    async def send_text(self, **kwargs):  # noqa: ANN003
        result = await super().send_text(**kwargs)
        return DriverSendResult(
            native_id=result.native_id,
            ts=result.ts,
            quote_applied=True,
            logical_key=result.logical_key,
        )


def test_f6_unknown_target_forces_quote_applied_false_even_if_driver_claims_true(
    client_factory, settings, auth
):
    driver = AlwaysClaimsQuoteDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(
            reply_to_msg_id="sc:never-allocated", client_msg_id="f6-claim-1"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["quote_applied"] is False


def test_r4_valid_quote_target_still_quotes(client, auth):
    target = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    ).json()["items"][0]["msg_id"]
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(reply_to_msg_id=target),
    )
    assert response.status_code == 200, response.text
    assert response.json()["quote_applied"] is True


def test_r4_known_target_without_native_identity_degrades_explicitly(
    client_factory, settings, auth
):
    """Existence passes (the id was allocated here) but this driver has no
    native id to quote with, so the driver reports ``quote_applied=false``."""
    driver = LogicalOnlyDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    target = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    ).json()["items"][0]["msg_id"]
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(reply_to_msg_id=target),
    )
    assert response.status_code == 200, response.text
    assert response.json()["quote_applied"] is False


# ==================================================== R5 — atomic migration

_LEGACY_RECEIPTS_DDL = """
CREATE TABLE send_receipts (
    driver TEXT NOT NULL,
    client_msg_id TEXT NOT NULL,
    msg_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (driver, client_msg_id)
);
"""

_V2_RECEIPTS_DDL = """
CREATE TABLE send_receipts (
    driver TEXT NOT NULL,
    client_msg_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    msg_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (driver, client_msg_id, kind)
);
"""


def _create_legacy_db(path) -> None:  # noqa: ANN001
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.executescript(_LEGACY_RECEIPTS_DDL)
        connection.executemany(
            "INSERT INTO send_receipts VALUES (?, ?, ?, ?, ?)",
            [
                (
                    "mock",
                    "legacy-text",
                    "sc:legacy-text",
                    json.dumps(
                        {
                            "msg_id": "sc:legacy-text",
                            "ts": "2026-01-01T00:00:00.000+00:00",
                            "quote_applied": False,
                        }
                    ),
                    "2026-01-01T00:00:00.000+00:00",
                ),
                (
                    "mock",
                    "legacy-file",
                    "sc:legacy-file",
                    json.dumps(
                        {
                            "msg_id": "sc:legacy-file",
                            "ts": "2026-01-01T00:00:00.000+00:00",
                            "caption_msg_id": "sc:legacy-caption",
                        }
                    ),
                    "2026-01-01T00:00:00.000+00:00",
                ),
            ],
        )
        connection.commit()


def test_r5_interrupted_migration_rolls_back_and_restart_completes(
    tmp_root, monkeypatch
):
    path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    _create_legacy_db(path)
    real_iter = registry_module._iter_legacy_receipts

    def interrupted(connection):  # noqa: ANN001 - generator under test
        for index, row in enumerate(real_iter(connection)):
            if index == 1:
                raise RuntimeError("simulated crash during receipt migration")
            yield row

    with monkeypatch.context() as patch:
        patch.setattr(registry_module, "_iter_legacy_receipts", interrupted)
        with pytest.raises(RuntimeError):
            SqliteRegistry(path)

    # Nothing half-migrated: the legacy table is intact, the copy never committed.
    with sqlite3.connect(path) as connection:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "send_receipts" in tables
        assert "send_receipts_legacy" not in tables
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(send_receipts)")
        }
        assert "kind" not in columns, "失败的迁移留下了半迁移表结构"
        assert (
            connection.execute("SELECT COUNT(*) FROM send_receipts").fetchone()[0]
            == 2
        )

    # A restart migrates again from the untouched legacy table: no receipt lost.
    registry = SqliteRegistry(path)
    text = registry.get_receipt(driver="mock", client_msg_id="legacy-text")
    file_receipt = registry.get_receipt(driver="mock", client_msg_id="legacy-file")
    assert text is not None and text["kind"] == "text"
    assert text["status"] == RECEIPT_SENT
    assert text["response"]["msg_id"] == "sc:legacy-text"
    assert file_receipt is not None and file_receipt["kind"] == "file"
    assert file_receipt["response"]["caption_msg_id"] == "sc:legacy-caption"


def test_r5_v2_receipts_gain_state_columns_and_keep_working(tmp_root):
    path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.executescript(_V2_RECEIPTS_DDL)
        connection.execute(
            "INSERT INTO send_receipts VALUES (?, ?, ?, ?, ?, ?)",
            (
                "mock",
                "v2-text",
                "text",
                "sc:v2-text",
                json.dumps(
                    {
                        "kind": "text",
                        "response": {
                            "msg_id": "sc:v2-text",
                            "ts": "2026-01-01T00:00:00.000+00:00",
                            "quote_applied": False,
                        },
                    }
                ),
                "2026-01-01T00:00:00.000+00:00",
            ),
        )
        connection.commit()

    registry = SqliteRegistry(path)
    receipt = registry.get_receipt(driver="mock", client_msg_id="v2-text")
    assert receipt is not None
    assert receipt["status"] == RECEIPT_SENT
    assert receipt["response"]["msg_id"] == "sc:v2-text"

    registry.begin_receipt(
        driver="mock", client_msg_id="v2-pending", kind="text"
    )
    pending = registry.get_receipt(driver="mock", client_msg_id="v2-pending")
    assert pending is not None and pending["status"] == RECEIPT_PENDING


# ====================================================== R6 — chunked body cap


def _http_scope(
    app,  # noqa: ANN001
    path: str = "/v1/send",
    *,
    token: str | None = TOKEN,
    content_type: bytes = b"application/json",
    extra_headers: list[tuple[bytes, bytes]] | None = None,
    method: str = "POST",
) -> dict:
    headers = [
        (b"host", b"bridge.test"),
        (b"content-type", content_type),
    ]
    if token is not None:
        headers.append((b"x-relay-token", token.encode()))
    headers.extend(extra_headers or [])
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("bridge.test", 80),
        "app": app,
    }


def _run_asgi(
    app,  # noqa: ANN001
    chunks,
    *,
    path: str = "/v1/send",
    token: str | None = TOKEN,
    content_type: bytes = b"application/json",
    extra_headers: list[tuple[bytes, bytes]] | None = None,
    method: str = "POST",
):
    """Drive the ASGI app with a request body supplied chunk by chunk."""

    state = {"index": 0}

    async def receive():
        index = state["index"]
        state["index"] = index + 1
        if index >= len(chunks):
            return {"type": "http.request", "body": b"", "more_body": False}
        return {
            "type": "http.request",
            "body": chunks[index],
            "more_body": index + 1 < len(chunks),
        }

    async def run():
        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        await app(
            _http_scope(
                app,
                path=path,
                token=token,
                content_type=content_type,
                extra_headers=extra_headers,
                method=method,
            ),
            receive,
            send,
        )
        status = next(
            message["status"]
            for message in messages
            if message["type"] == "http.response.start"
        )
        body = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )
        return status, body, state["index"]

    return asyncio.run(run())


def test_r6_chunked_body_is_cut_off_while_being_read(client_factory):
    client = client_factory(max_file_bytes=8)
    limit = 8 + 64 * 1024
    chunk = b"x" * 16384
    total_chunks = 512  # 8 MiB declared nowhere: no Content-Length on purpose

    status, body, reads = _run_asgi(client.app, [chunk] * total_chunks)

    assert status == 413, body
    payload = json.loads(body.decode("utf-8"))
    assert_envelope(payload, code="file_too_large", retryable=False)
    assert reads < total_chunks, "chunked 请求体被整块读完才拒绝"
    assert reads * len(chunk) <= limit + len(chunk), (
        f"读取了 {reads * len(chunk)} 字节才中断（上限 {limit}）"
    )


def test_r6_chunked_body_within_limit_is_accepted(client_factory):
    client = client_factory()
    body = json.dumps(
        {"chat_id": "zhangsan", "chat_type": "direct", "text": "chunked-ok"}
    ).encode()
    chunks = [body[:5], body[5:11], body[11:17], body[17:]]
    status, raw, _ = _run_asgi(client.app, chunks)
    assert status == 200, raw
    payload = json.loads(raw.decode("utf-8"))
    assert payload["msg_id"].startswith("sc:")


def _chunked_multipart(file_bytes: bytes) -> tuple[bytes, list[bytes]]:
    boundary = b"----bridgeP3Boundary"
    head = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="chat_id"\r\n\r\n'
        b"zhangsan\r\n"
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="file"; filename="chunked.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
    )
    tail = b"\r\n--" + boundary + b"--\r\n"
    body = head + file_bytes + tail
    chunks = [body[offset : offset + 16384] for offset in range(0, len(body), 16384)]
    return b"multipart/form-data; boundary=" + boundary, chunks


def test_r6_chunked_multipart_upload_is_cut_off_while_parsing(client_factory):
    client = client_factory(max_file_bytes=1024)
    content_type, chunks = _chunked_multipart(b"x" * (2 * 1024 * 1024))

    status, raw, reads = _run_asgi(
        client.app,
        chunks,
        path="/v1/send-file",
        content_type=content_type,
    )

    assert status == 413, raw
    assert_envelope(json.loads(raw.decode("utf-8")), code="file_too_large")
    limit = 1024 + 64 * 1024
    assert reads * 16384 <= limit + 16384, "multipart chunked body 未在超限处中断"


def test_r6_chunked_multipart_upload_within_limit_is_accepted(client_factory):
    client = client_factory(max_file_bytes=1024)
    content_type, chunks = _chunked_multipart(b"y" * 300)
    status, raw, _ = _run_asgi(
        client.app,
        chunks,
        path="/v1/send-file",
        content_type=content_type,
    )
    assert status == 200, raw
    payload = json.loads(raw.decode("utf-8"))
    assert payload["msg_id"].startswith("sc:")


def test_r6_missing_token_beats_chunked_body(client_factory):
    """The body guard sits inside auth: 401 without pulling a single byte (R6)."""
    client = client_factory(max_file_bytes=8)
    chunk = b"x" * 16384
    status, raw, reads = _run_asgi(
        client.app, [chunk] * 512, token="wrong-token"
    )
    assert status == 401, raw
    assert_envelope(json.loads(raw.decode("utf-8")), code="unauthorized")
    assert reads == 0, "鉴权失败时不应读取 chunked 请求体"


def test_f5_lying_content_length_is_still_cut_off(client_factory):
    """F5: a declared length smaller than the real body must still hit 413.

    The auth guard accepts ``content-length: 10`` as the fast pre-check; the
    streaming counter is what actually enforces the cap.
    """
    client = client_factory(max_file_bytes=8)
    limit = 8 + 64 * 1024
    chunk = b"x" * 16384
    status, raw, reads = _run_asgi(
        client.app,
        [chunk] * 512,
        extra_headers=[(b"content-length", b"10")],
    )
    assert status == 413, raw
    assert_envelope(json.loads(raw.decode("utf-8")), code="file_too_large")
    assert reads * len(chunk) <= limit + len(chunk), (
        f"CL 谎报时仍读取了 {reads * len(chunk)} 字节才中断"
    )


def test_f5_honest_content_length_over_limit_is_rejected_before_body(
    client_factory,
):
    client = client_factory(max_file_bytes=8)
    status, raw, reads = _run_asgi(
        client.app,
        [b"x" * 16384] * 8,
        extra_headers=[(b"content-length", b"99999999")],
    )
    assert status == 413, raw
    assert reads == 0, "合法的大 Content-Length 应快速失败，不读取 body"


def test_g2_get_with_large_body_is_not_read_or_rejected(client_factory):
    """G2: the size guarantee covers body bytes the router actually reads.

    ``GET /v1/health`` never consumes a request body, so the middleware never
    pulls one: the request stays 200 and the bridge does not pretend to enforce
    an upload cap for it. The unread body is bounded by the ASGI server's
    high-water mark (uvicorn/h11 ~64 KiB), not buffered by the bridge.
    """
    client = client_factory(max_file_bytes=8)
    chunk = b"x" * 16384
    status, raw, reads = _run_asgi(
        client.app,
        [chunk] * 64,  # 1 MiB, deliberately larger than max_file_bytes
        method="GET",
        path="/v1/health",
    )
    assert status == 200, raw
    assert json.loads(raw.decode("utf-8"))["ok"] is True
    assert reads == 0, "路由不读 body 时中间件不应主动拉取/计数（G2 契约）"


# ==================================================== R7 — receipt state machine


class FlakySendDriver(MockDriver):
    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.send_calls = 0

    async def send_text(self, **kwargs):  # noqa: ANN003
        self.send_calls += 1
        if self.send_calls == 1:
            raise OSError("client pipe closed mid-send")
        return await super().send_text(**kwargs)


def test_r7_failed_send_is_journaled_and_replayed(client_factory, settings, auth):
    driver = FlakySendDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    body = send_body(text="retry-me", client_msg_id="r7-fail-1")

    first = client.post("/v1/send", headers=auth, json=body)
    assert first.status_code == 502, first.text
    assert_envelope(first.json(), code="send_failed", retryable=False)
    assert driver.send_calls == 1

    stored = rows(
        settings.db_path,
        "SELECT status, error_payload FROM send_receipts WHERE client_msg_id = ?",
        ("r7-fail-1",),
    )
    assert len(stored) == 1
    assert stored[0][0] == RECEIPT_FAILED
    assert json.loads(stored[0][1])["code"] == "send_failed"

    # Retry with the same id replays the failure instead of calling the driver
    # again (the first "failed" write may already have reached the client).
    retry = client.post("/v1/send", headers=auth, json=body)
    assert retry.status_code == 502
    assert_envelope(retry.json(), code="send_failed", retryable=False)
    assert driver.send_calls == 1

    # A fresh key is an explicit new attempt and works.
    fresh = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(text="retry-me", client_msg_id="r7-fail-1b"),
    )
    assert fresh.status_code == 200, fresh.text
    assert driver.send_calls == 2


class DeliveredThenRetryableDriver(MockDriver):
    """UIA-style hazard: the bubble is already sent, then the client vanishes (G1).

    The bubble uses an outbound native id that is **independent of
    ``client_msg_id``**, so a second send would be visible as a second row
    (mock's normal outbound ids derive from ``client_msg_id`` and would collapse
    the two sends into one row).
    """

    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.send_calls = 0

    async def send_text(self, **kwargs):  # noqa: ANN003
        self.send_calls += 1
        await asyncio.to_thread(
            self._deliver_unique_bubble,
            kwargs["chat_id"],
            kwargs["chat_type"],
            kwargs["text"],
        )
        raise BridgeError.client_not_running("客户端在发送后失联")

    def _deliver_unique_bubble(
        self, chat_id: str, chat_type: str, text: str
    ) -> None:
        ts = now_utc()
        unique = f"delivered-{self.send_calls}"
        with sqlite3.connect(self._db_path) as connection:
            self._ensure_conversation(connection, chat_id, chat_type, chat_id)
            connection.execute(
                "INSERT INTO mock_messages (native_id, chat_id, chat_type, "
                "sender_id, sender_name, is_self, type, text, ts, ts_precision, "
                "resources_json, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    unique,
                    chat_id,
                    chat_type,
                    "owner_wx",
                    "演示用户",
                    1,
                    "text",
                    text,
                    to_rfc3339(ts),
                    "ms",
                    "[]",
                    json.dumps({"test": True}, ensure_ascii=False),
                ),
            )
            connection.commit()


def _delivered_bubble_count(db_path) -> int:  # noqa: ANN001
    return rows(
        db_path,
        "SELECT COUNT(*) FROM mock_messages WHERE native_id LIKE 'delivered-%'",
    )[0][0]


def test_g1_delivered_then_client_not_running_is_unknown_and_not_resent(
    client_factory, settings, auth
):
    driver = DeliveredThenRetryableDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    body = send_body(
        text="delivered-then-client-not-running",
        client_msg_id="g1-delivered-1",
    )

    first = client.post("/v1/send", headers=auth, json=body)
    # post-delivery retryable must NOT reopen the key: unknown + 502 + verify.
    assert first.status_code == 502, first.text
    assert_envelope(first.json(), code="send_failed", retryable=False)
    assert "消息可能已送达" in first.json()["error"]["message"]
    assert driver.send_calls == 1
    stored = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("g1-delivered-1",),
    )
    assert stored == [(RECEIPT_UNKNOWN,)]
    assert _delivered_bubble_count(settings.db_path) == 1

    retry = client.post("/v1/send", headers=auth, json=body)
    assert retry.status_code == 502, retry.text
    assert "消息可能已送达" in retry.json()["error"]["message"]
    assert driver.send_calls == 1, "投递后的 retryable 不得允许同 id 再调 driver"
    assert _delivered_bubble_count(settings.db_path) == 1, (
        "同 id 重试不得产生第二条气泡（outbound id 与 client_msg_id 无关）"
    )


def test_g1_legacy_non_rate_limited_retryable_row_is_not_reopened(
    client_factory, settings, auth
):
    """A stale retryable receipt from a non-429 code must not auto-resend."""
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    registry = registry_of(client)
    registry.begin_receipt(
        driver="mock", client_msg_id="g1-legacy-ui", kind="text"
    )
    registry.mark_receipt_retryable(
        driver="mock",
        client_msg_id="g1-legacy-ui",
        kind="text",
        error={
            "code": "ui_not_found",
            "message": "界面元素未找到",
            "status_code": 500,
            "retryable": True,
        },
    )
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="g1-legacy-ui"),
    )
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    assert "不是 429" in response.json()["error"]["message"]
    assert driver.send_text_calls == 0


def test_r7_pending_receipt_blocks_duplicate_driver_call(
    client_factory, settings, auth
):
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    registry_of(client).begin_receipt(
        driver="mock", client_msg_id="r7-pending-1", kind="text"
    )

    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="r7-pending-1"),
    )
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    message = response.json()["error"]["message"]
    assert "pending" in message
    assert "消息可能已送达" in message
    assert "换一个" not in message and "换新" not in message
    assert driver.send_text_calls == 0, "pending 回执下不得重复调用 driver"


class InspectingDriver(MockDriver):
    """Records whether the journal is already ``pending`` when the driver runs."""

    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.db_path = str(kwargs["db_path"])
        self.pending_seen = False

    async def send_text(self, **kwargs):  # noqa: ANN003
        with sqlite3.connect(self.db_path) as connection:
            row = connection.execute(
                "SELECT status FROM send_receipts WHERE client_msg_id = ?",
                (kwargs["client_msg_id"],),
            ).fetchone()
        self.pending_seen = row is not None and row[0] == RECEIPT_PENDING
        return await super().send_text(**kwargs)


def test_r7_pending_is_written_before_the_driver_is_called(
    client_factory, settings, auth
):
    driver = InspectingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send", headers=auth, json=send_body(client_msg_id="r7-order-1")
    )
    assert response.status_code == 200, response.text
    assert driver.pending_seen, "driver 被调用前应先落下 pending 回执"


def test_r7_successful_send_is_journaled_sent(client, auth):
    response = client.post(
        "/v1/send", headers=auth, json=send_body(client_msg_id="r7-sent-1")
    )
    assert response.status_code == 200, response.text
    stored = rows(
        client.app.state.settings.db_path,
        "SELECT status, msg_id, payload FROM send_receipts "
        "WHERE client_msg_id = ?",
        ("r7-sent-1",),
    )
    assert len(stored) == 1
    assert stored[0][0] == RECEIPT_SENT
    assert stored[0][1] == response.json()["msg_id"]
    replay = json.loads(stored[0][2])
    assert replay["response"] == response.json()


def test_f2_journal_write_failure_after_send_keeps_pending_and_blocks_resend(
    client_factory, settings, auth, monkeypatch, caplog
):
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    registry = registry_of(client)
    original_mark = registry.mark_receipt_sent
    failures = {"count": 0}

    def flaky_mark(**kwargs):  # noqa: ANN003
        failures["count"] += 1
        if failures["count"] == 1:
            raise BridgeError.internal_error("模拟回执落盘失败")
        return original_mark(**kwargs)

    monkeypatch.setattr(registry, "mark_receipt_sent", flaky_mark)
    body = send_body(client_msg_id="r7-journal-1")

    with caplog.at_level("ERROR", logger="bridge"):
        first = client.post("/v1/send", headers=auth, json=body)
    # Post-send failure -> honest "unknown", not a 500 and not "failed".
    assert first.status_code == 502, first.text
    assert_envelope(first.json(), code="send_failed", retryable=False)
    assert "消息可能已送达" in first.json()["error"]["message"]
    assert driver.send_text_calls == 1
    stored = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("r7-journal-1",),
    )
    assert stored == [(RECEIPT_PENDING,)], "发送成功但回执写失败时必须留在 pending"
    assert any(
        "msg_id=sc:" in record.getMessage() and "r7-journal-1" in record.getMessage()
        for record in caplog.records
    ), "mark_sent 失败时必须把已算出的 msg_id 记入日志便于对账"

    retry = client.post("/v1/send", headers=auth, json=body)
    assert retry.status_code == 502, retry.text
    assert_envelope(retry.json(), code="send_failed", retryable=False)
    message = retry.json()["error"]["message"]
    assert "消息可能已送达" in message
    assert "换一个" not in message and "换新" not in message
    assert driver.send_text_calls == 1, "pending 回执下重试不得再次调用 driver"


def test_f2_post_send_resolve_failure_is_unknown_not_failed(
    client_factory, settings, auth, monkeypatch
):
    """F2: failure *after* the driver returned must never be journalled failed."""
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    registry = registry_of(client)

    def broken_resolve(**kwargs):  # noqa: ANN003
        raise BridgeError.send_failed("模拟注册表写入失败")

    monkeypatch.setattr(registry, "resolve", broken_resolve)
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="f2-post-send-1"),
    )
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    assert "消息可能已送达" in response.json()["error"]["message"]
    assert driver.send_text_calls == 1
    stored = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("f2-post-send-1",),
    )
    assert stored == [(RECEIPT_UNKNOWN,)], "driver 已返回后的失败必须落 unknown"
    retry = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="f2-post-send-1"),
    )
    assert retry.status_code == 502
    assert "换一个" not in retry.json()["error"]["message"]
    assert driver.send_text_calls == 1


class RateLimitedOnceDriver(MockDriver):
    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.send_calls = 0

    async def send_text(self, **kwargs):  # noqa: ANN003
        self.send_calls += 1
        if self.send_calls == 1:
            raise BridgeError.rate_limited(retry_after=1)
        return await super().send_text(**kwargs)


def test_f3_429_with_same_client_msg_id_really_retries(
    client_factory, settings, auth
):
    """F3: a retryable driver error must not freeze the key as ``failed``."""
    driver = RateLimitedOnceDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    body = send_body(text="429-retry", client_msg_id="f3-429-1")

    first = client.post("/v1/send", headers=auth, json=body)
    assert first.status_code == 429, first.text
    assert first.headers.get("Retry-After") == "1"
    assert first.json()["error"]["retryable"] is True
    assert driver.send_calls == 1
    stored = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("f3-429-1",),
    )
    assert stored == [(RECEIPT_RETRYABLE,)]

    second = client.post("/v1/send", headers=auth, json=body)
    assert second.status_code == 200, second.text
    assert driver.send_calls == 2, "同一 client_msg_id 的重试应真正再调用 driver"
    stored_after = rows(
        settings.db_path,
        "SELECT status FROM send_receipts WHERE client_msg_id = ?",
        ("f3-429-1",),
    )
    assert stored_after == [(RECEIPT_SENT,)]


def test_f3_legacy_retryable_failed_receipt_is_downgraded_on_replay(
    client_factory, settings, auth
):
    """A stale failed row with retryable=true must replay as non-retryable."""
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    registry = registry_of(client)
    registry.begin_receipt(driver="mock", client_msg_id="f3-legacy-1", kind="text")
    registry.mark_receipt_failed(
        driver="mock",
        client_msg_id="f3-legacy-1",
        kind="text",
        error={
            "code": "rate_limited",
            "message": "触发限速",
            "status_code": 429,
            "retryable": True,
            "retry_after": 5,
        },
    )
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="f3-legacy-1"),
    )
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    message = response.json()["error"]["message"]
    assert "该 client_msg_id 已终结" in message
    assert "请用新 id" in message
    assert response.headers.get("Retry-After") is None
    assert driver.send_text_calls == 0


def test_f8_begin_receipt_reports_whether_it_inserted(tmp_root):
    registry = SqliteRegistry(tmp_root / uuid.uuid4().hex / "registry.sqlite3")
    assert (
        registry.begin_receipt(
            driver="d", client_msg_id="f8-key", kind="text"
        )
        is True
    )
    # Same key, still pending: the second caller must not get permission.
    assert (
        registry.begin_receipt(
            driver="d", client_msg_id="f8-key", kind="text"
        )
        is False
    )
    registry.mark_receipt_retryable(
        driver="d",
        client_msg_id="f8-key",
        kind="text",
        error={
            "code": "rate_limited",
            "message": "later",
            "status_code": 429,
            "retryable": True,
        },
    )
    # Retryable is the one state that may be reopened for a genuine retry.
    assert (
        registry.begin_receipt(
            driver="d", client_msg_id="f8-key", kind="text"
        )
        is True
    )


def test_f8_lost_insert_race_does_not_call_driver(
    client_factory, settings, auth, monkeypatch
):
    """If another worker created the receipt first, this worker must not send."""
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    registry = registry_of(client)
    original_begin = registry.begin_receipt

    def begin_but_lose(args_driver, client_msg_id, kind):  # noqa: ANN001
        # Simulate the other worker inserting the pending row between our
        # _cached_send read and our INSERT.
        original_begin(
            driver=args_driver, client_msg_id=client_msg_id, kind=kind
        )
        return False

    def begin_positional(**kwargs):  # noqa: ANN003
        return begin_but_lose(
            kwargs["driver"], kwargs["client_msg_id"], kwargs["kind"]
        )

    monkeypatch.setattr(registry, "begin_receipt", begin_positional)
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(client_msg_id="f8-race-1"),
    )
    assert response.status_code == 502, response.text
    assert "消息可能已送达" in response.json()["error"]["message"]
    assert driver.send_text_calls == 0, "回执已被其他 worker 占用时不得调用 driver"


def test_f9_housekeeping_purges_receipts_periodically(
    client_factory, monkeypatch
):
    import bridge.app.service as service_module

    client = client_factory()
    service = client.app.state.service
    monkeypatch.setattr(service_module, "RECEIPT_PURGE_INTERVAL_SECONDS", 0.02)
    calls = {"n": 0}

    async def fake_purge() -> None:
        calls["n"] += 1

    monkeypatch.setattr(service, "_purge_registry", fake_purge)

    async def scenario() -> None:
        await service.startup()
        await asyncio.sleep(0.09)
        await service.close()

    asyncio.run(scenario())
    assert calls["n"] >= 2, "启动后应有周期性回执清理，而不是只在启动时清一次"


def test_g3_housekeeping_loop_survives_a_failed_sweep(
    client_factory, monkeypatch, caplog
):
    import bridge.app.service as service_module

    client = client_factory()
    service = client.app.state.service
    monkeypatch.setattr(service_module, "RECEIPT_PURGE_INTERVAL_SECONDS", 0.02)
    calls = {"n": 0}

    async def flaky_purge() -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full during purge")

    monkeypatch.setattr(service, "_purge_registry", flaky_purge)

    async def scenario() -> None:
        await service.startup()  # sweep #1
        await asyncio.sleep(0.12)
        assert service._housekeeping_task is not None
        assert not service._housekeeping_task.done(), "单次 OSError 不应终止循环"
        await service.close()

    with caplog.at_level("ERROR", logger="bridge"):
        asyncio.run(scenario())

    assert calls["n"] >= 3, "失败的清理后循环必须继续执行下一周期"
    assert any(
        "housekeeping" in record.getMessage().lower()
        for record in caplog.records
    ), "单次清理失败必须留 logger.exception 日志"


def test_g3_startup_recreates_a_stopped_housekeeping_task(
    client_factory, monkeypatch
):
    import bridge.app.service as service_module

    client = client_factory()
    service = client.app.state.service
    monkeypatch.setattr(service_module, "RECEIPT_PURGE_INTERVAL_SECONDS", 60.0)

    async def scenario() -> None:
        await service.startup()
        first = service._housekeeping_task
        assert first is not None
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass
        assert first.done()
        await service.startup()  # done → rebuild
        second = service._housekeeping_task
        assert second is not None and second is not first
        assert not second.done()
        await service.close()

    asyncio.run(scenario())


# ====================================================== R8 — streaming download


class StreamingResourceDriver(MockDriver):
    def __init__(
        self,
        *,
        chunk_size: int = 1024,
        chunk_count: int = 4,
        fail_after: int | None = None,
        **kwargs,  # noqa: ANN003
    ) -> None:
        super().__init__(**kwargs)
        self.chunk_size = chunk_size
        self.chunk_count = chunk_count
        self.fail_after = fail_after
        self.yielded = 0
        self.closed = False

    async def read_resource(self, *, native_msg_id, resource_id):
        async def chunks():
            try:
                for index in range(self.chunk_count):
                    if self.fail_after is not None and index == self.fail_after:
                        raise OSError("stream broke mid-read")
                    self.yielded += 1
                    yield b"z" * self.chunk_size
            finally:
                self.closed = True

        return DriverResourceStream(
            chunks=chunks(), filename="stream.bin", mime="application/octet-stream"
        )


def _download_stream(client, auth):
    message = seed_image(client, auth)
    resource = message["resources"][0]
    return client.get(
        f"/v1/messages/{message['msg_id']}/resources/{resource['resource_id']}",
        headers=auth,
    )


def test_r8_oversized_stream_is_aborted_mid_read(client_factory, settings, auth):
    driver = StreamingResourceDriver(
        chunk_size=4096, chunk_count=1000, db_path=settings.db_path
    )
    client = client_factory(
        settings=replace(settings, max_download_bytes=4096), driver=driver
    )

    response = _download_stream(client, auth)

    assert response.status_code == 413, response.text
    assert_envelope(response.json(), code="file_too_large", retryable=False)
    assert driver.yielded <= 2, (
        f"超限后仍继续读取了 {driver.yielded} 个 chunk（应先中断再拒绝）"
    )
    assert driver.closed is True, "超限后应立即关闭 driver 的流"


def test_r8_stream_within_limit_downloads_whole_resource(
    client_factory, settings, auth
):
    driver = StreamingResourceDriver(
        chunk_size=1024, chunk_count=3, db_path=settings.db_path
    )
    client = client_factory(
        settings=replace(settings, max_download_bytes=4096), driver=driver
    )
    response = _download_stream(client, auth)
    assert response.status_code == 200, response.text
    assert response.content == b"z" * 3072
    assert driver.yielded == 3
    assert driver.closed is True


def test_r8_stream_error_maps_to_client_not_running(
    client_factory, settings, auth
):
    driver = StreamingResourceDriver(
        chunk_size=1024, chunk_count=5, fail_after=2, db_path=settings.db_path
    )
    client = client_factory(settings=settings, driver=driver)
    response = _download_stream(client, auth)
    assert response.status_code == 503, response.text
    assert_envelope(response.json(), code="client_not_running", retryable=True)


class EmptyChunkDriver(MockDriver):
    async def read_resource(self, *, native_msg_id, resource_id):
        async def chunks():  # noqa: ANN202 - deliberately never finishes
            while True:
                yield b""

        return DriverResourceStream(
            chunks=chunks(),
            filename="empty.bin",
            mime="application/octet-stream",
        )


class SlowTrickleDriver(MockDriver):
    def __init__(self, *, chunk_count: int, delay: float, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.chunk_count = chunk_count
        self.delay = delay

    async def read_resource(self, *, native_msg_id, resource_id):
        async def chunks():  # noqa: ANN202
            for _ in range(self.chunk_count):
                await asyncio.sleep(self.delay)
                yield b"z" * 16

        return DriverResourceStream(
            chunks=chunks(),
            filename="trickle.bin",
            mime="application/octet-stream",
        )


def test_f7_infinite_empty_chunks_do_not_hang(
    client_factory, settings, auth
):
    driver = EmptyChunkDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    started = time.monotonic()
    response = _download_stream(client, auth)
    elapsed = time.monotonic() - started
    assert response.status_code == 500, response.text
    assert_envelope(response.json(), code="internal_error", retryable=True)
    assert "空 chunk" in response.json()["error"]["message"]
    assert elapsed < 2.0, f"空 chunk 把请求挂住了 {elapsed:.2f}s"


def test_f7_slow_but_never_ending_stream_hits_total_time_limit(
    client_factory, settings, auth
):
    driver = SlowTrickleDriver(
        chunk_count=20, delay=0.06, db_path=settings.db_path
    )
    client = client_factory(
        settings=replace(settings, read_timeout=0.1), driver=driver
    )
    started = time.monotonic()
    response = _download_stream(client, auth)
    elapsed = time.monotonic() - started
    assert response.status_code == 503, response.text
    assert_envelope(response.json(), code="client_not_running", retryable=True)
    assert elapsed < 2.0, f"慢而不断的流没有总时限（{elapsed:.2f}s）"


class NoCaptionBindingDriver(MockDriver):
    async def send_file(self, **kwargs):  # noqa: ANN003
        result = await super().send_file(**kwargs)
        return DriverSendFileResult(
            native_id=result.native_id,
            ts=result.ts,
            caption_native_id=None,
            logical_key=result.logical_key,
        )


def test_f11_unbound_caption_is_null_and_never_fabricated(
    client_factory, settings, auth
):
    driver = NoCaptionBindingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send-file",
        headers=auth,
        data={
            "chat_id": "zhangsan",
            "text": "有文案但 driver 未给 caption 身份",
            "client_msg_id": "f11-caption-1",
        },
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["caption_msg_id"] is None
    # No ``caption:<msg_id>`` fallback key may be allocated (F11).
    assert (
        rows(
            settings.db_path,
            "SELECT COUNT(*) FROM msg_ids WHERE logical_key LIKE 'caption:%'",
        )[0][0]
        == 0
    )
