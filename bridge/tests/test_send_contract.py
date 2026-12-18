"""Send-path repair coverage: identity, validation, receipts and error mapping."""
from __future__ import annotations

from dataclasses import replace

import pytest

from support import assert_envelope, no_traceback

from bridge.app.drivers.base import DriverMessagePage, DriverSendResult
from bridge.app.drivers.mock import SELF_USERID, MockDriver
from bridge.app.timefmt import to_rfc3339


def send_body(**overrides):
    body = {
        "chat_id": "zhangsan",
        "chat_type": "direct",
        "text": "repair-round-2",
    }
    body.update(overrides)
    return body


# --------------------------------------------------------- logical-key identity


class LogicalOnlyDriver(MockDriver):
    """A ``uia``-style driver: no native ids, only poll-stable logical keys."""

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

    async def send_text(self, **kwargs):  # noqa: ANN003
        result = await super().send_text(**kwargs)
        return DriverSendResult(
            native_id=None,
            ts=result.ts,
            quote_applied=result.quote_applied,
            logical_key=self.logical_key(kwargs["chat_id"], SELF_USERID, result.ts),
        )


def test_logical_only_driver_send_receipt_is_consistent(client_factory, settings, auth):
    client = client_factory(
        settings=settings, driver=LogicalOnlyDriver(db_path=settings.db_path)
    )
    sent = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(text="逻辑键回执", client_msg_id="logical-1"),
    )
    assert sent.status_code == 200, sent.text
    msg_id = sent.json()["msg_id"]

    readback = client.get(
        "/v1/messages",
        headers=auth,
        params={"chat_id": "zhangsan", "limit": 50},
    )
    assert readback.status_code == 200
    ids = [item["msg_id"] for item in readback.json()["items"]]
    assert msg_id in ids, "logical-only driver 下 send 响应 msg_id 未出现在 messages 中"
    assert ids.count(msg_id) == 1


# --------------------------------------------------------- chat/mentions guards


@pytest.mark.parametrize(
    "chat_id",
    ["a/b", "a\\b", "../zhangsan", "zhangsan/..", "a\x00b", "x" * 181],
    ids=["slash", "backslash", "dotdot", "trailing-dotdot", "nul", "overlong"],
)
def test_send_rejects_dangerous_chat_id(client, auth, chat_id):
    response = client.post(
        "/v1/send", headers=auth, json=send_body(chat_id=chat_id)
    )
    assert response.status_code == 400, response.text
    assert_envelope(response.json(), code="bad_request", retryable=False)


@pytest.mark.parametrize(
    "userid", ["lisi/../x", "lisi\\x", "..", "lisi\x00x", "x" * 181]
)
def test_send_rejects_dangerous_mention_userid(client, auth, userid):
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(mentions=[{"userid": userid, "name": "李四"}]),
    )
    assert response.status_code == 400, response.text
    assert_envelope(response.json(), code="bad_request", retryable=False)


def test_send_accepts_normal_mention(client, auth):
    response = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(mentions=[{"userid": "lisi", "name": "李四"}]),
    )
    assert response.status_code == 200, response.text


# --------------------------------------------------------------- receipt kinds


class CountingDriver(MockDriver):
    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.send_file_calls = 0

    async def send_file(self, **kwargs):  # noqa: ANN003
        self.send_file_calls += 1
        return await super().send_file(**kwargs)


def test_same_client_msg_id_across_endpoints_is_conflict(
    client_factory, settings, auth
):
    driver = CountingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)

    text = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(text="文本先发", client_msg_id="cross-endpoint-1"),
    )
    assert text.status_code == 200, text.text

    file_response = client.post(
        "/v1/send-file",
        headers=auth,
        data={
            "chat_id": "zhangsan",
            "text": "文件后发",
            "client_msg_id": "cross-endpoint-1",
        },
        files={"file": ("cross.txt", b"cross", "text/plain")},
    )
    assert file_response.status_code == 409, file_response.text
    assert_envelope(file_response.json(), code="bad_request", retryable=False)
    assert driver.send_file_calls == 0, "冲突时不应把消息交给 driver"

    replay = client.post(
        "/v1/send",
        headers=auth,
        json=send_body(text="文本先发", client_msg_id="cross-endpoint-1"),
    )
    assert replay.status_code == 200
    assert replay.json() == text.json()


def test_same_client_msg_id_same_endpoint_still_replays(client, auth):
    first = client.post(
        "/v1/send", headers=auth, json=send_body(client_msg_id="same-endpoint-1")
    )
    second = client.post(
        "/v1/send", headers=auth, json=send_body(client_msg_id="same-endpoint-1")
    )
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


# ------------------------------------------------------- write failure mapping


class SendBoomDriver(MockDriver):
    def __init__(self, exc_type, *, file_operation: bool = False, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.exc_type = exc_type
        self.file_operation = file_operation

    async def send_text(self, **kwargs):  # noqa: ANN003
        if not self.file_operation:
            raise self.exc_type("driver boom secret-text")
        return await super().send_text(**kwargs)

    async def send_file(self, **kwargs):  # noqa: ANN003
        if self.file_operation:
            raise self.exc_type("driver boom secret-file")
        return await super().send_file(**kwargs)


@pytest.mark.parametrize("exc_type", [RuntimeError, OSError], ids=["runtime", "oserror"])
def test_send_failure_maps_to_send_failed(client_factory, settings, auth, exc_type):
    driver = SendBoomDriver(exc_type, db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post("/v1/send", headers=auth, json=send_body())
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    no_traceback(response.text)
    assert "secret-text" not in response.text
    assert "OSError" not in response.text


def test_send_file_failure_maps_to_send_failed(client_factory, settings, auth):
    driver = SendBoomDriver(RuntimeError, file_operation=True, db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send-file",
        headers=auth,
        data={"chat_id": "zhangsan"},
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    no_traceback(response.text)
    assert "secret-file" not in response.text


def test_driver_bridge_error_still_passes_through(client_factory, settings, auth):
    """A driver-raised BridgeError must not be relabelled as send_failed."""

    class RateLimitedDriver(MockDriver):
        async def send_text(self, **kwargs):  # noqa: ANN003
            from bridge.app.errors import BridgeError

            raise BridgeError.rate_limited(retry_after=3)

    client = client_factory(
        settings=settings, driver=RateLimitedDriver(db_path=settings.db_path)
    )
    response = client.post("/v1/send", headers=auth, json=send_body())
    assert response.status_code == 429
    assert response.headers.get("Retry-After") == "3"
    assert_envelope(response.json(), code="rate_limited", retryable=True)
