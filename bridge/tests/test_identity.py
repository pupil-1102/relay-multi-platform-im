"""Identity invariants: stable ``sc:`` ids, send receipts, restart survival.

These are the hard contract requirements from taskboard section 1.2 and design
section 4.4. They are tested both in-process (new app over the same SQLite file)
and against a real uvicorn process that is killed and restarted.
"""
from __future__ import annotations

import uuid
from dataclasses import replace

from support import TOKEN_HEADER, assert_envelope, assert_msg_id

from bridge.app.drivers.base import DriverMessagePage
from bridge.app.drivers.mock import MockDriver


def send_body(text: str, client_msg_id: str | None = None, **extra):
    body = {"chat_id": "zhangsan", "chat_type": "direct", "text": text}
    if client_msg_id is not None:
        body["client_msg_id"] = client_msg_id
    body.update(extra)
    return body


def message_ids(client, auth) -> list[str]:
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
    )
    assert response.status_code == 200, response.text
    return [item["msg_id"] for item in response.json()["items"]]


def find_message(client, auth, msg_id: str) -> dict | None:
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
    )
    for item in response.json()["items"]:
        if item["msg_id"] == msg_id:
            return item
    return None


# ------------------------------------------------------------------ stability


def test_msg_id_is_prefixed_and_stable_across_reads(client, auth):
    first = message_ids(client, auth)
    second = message_ids(client, auth)
    assert first == second
    for msg_id in first:
        assert_msg_id(msg_id)


def test_msg_id_stable_across_app_restart(client_factory, settings, auth):
    first = client_factory(settings=settings)
    before = message_ids(first, auth)
    first.close()

    second = client_factory(settings=settings)
    after = message_ids(second, auth)
    assert before == after


def test_msg_id_allocated_by_registry_is_stable_across_restart(
    client_factory, settings, auth
):
    """No native client id: the SQLite registry must still keep ids stable."""

    class LogicalOnlyDriver(MockDriver):
        async def list_messages(self, *, chat_id, since, limit, cursor):
            page = await super().list_messages(
                chat_id=chat_id, since=since, limit=limit, cursor=cursor
            )
            items = [
                replace(
                    message,
                    native_id=None,
                    logical_key=(
                        f"{message.chat_id}|{message.sender_id}|"
                        f"{message.ts.isoformat()}"
                    ),
                )
                for message in page.items
            ]
            return DriverMessagePage(items=items, next_cursor=page.next_cursor)

    first = client_factory(
        settings=settings,
        driver=LogicalOnlyDriver(db_path=settings.db_path),
    )
    before = message_ids(first, auth)
    assert before and all(msg_id.startswith("sc:") for msg_id in before)
    first.close()

    second = client_factory(
        settings=settings,
        driver=LogicalOnlyDriver(db_path=settings.db_path),
    )
    after = message_ids(second, auth)
    assert before == after


# --------------------------------------------------------------- send receipt


def test_send_response_matches_readback_message_id(client, auth):
    response = client.post(
        "/v1/send", json=send_body("回执一致性", "receipt-1"), headers=auth
    )
    assert response.status_code == 200, response.text
    msg_id = response.json()["msg_id"]

    message = find_message(client, auth, msg_id)
    assert message is not None, "POST /v1/send 返回的 msg_id 未出现在 GET /v1/messages"
    assert message["text"] == "回执一致性"
    assert message["is_self"] is True


def test_send_without_client_msg_id_still_reads_back(client, auth):
    response = client.post("/v1/send", json=send_body("没有幂等键"), headers=auth)
    assert response.status_code == 200
    msg_id = response.json()["msg_id"]
    assert find_message(client, auth, msg_id) is not None


def test_repeated_send_with_same_client_msg_id_is_idempotent(client, auth):
    body = send_body("幂等发送", "idem-1")
    first = client.post("/v1/send", json=body, headers=auth)
    second = client.post("/v1/send", json=body, headers=auth)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json() == second.json()
    msg_id = first.json()["msg_id"]
    matches = [
        item
        for item in client.get(
            "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
        ).json()["items"]
        if item["msg_id"] == msg_id
    ]
    assert len(matches) == 1, "同一 client_msg_id 不应产生两个气泡"


def test_repeated_send_file_with_same_client_msg_id_replays_first_result(client, auth):
    kwargs = dict(
        headers=auth,
        data={"chat_id": "zhangsan", "text": "重复文件", "client_msg_id": "file-idem-1"},
        files={"file": ("幂等.txt", b"idem-file", "text/plain")},
    )
    first = client.post("/v1/send-file", **kwargs)
    second = client.post("/v1/send-file", **kwargs)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json() == second.json()
    msg_id = first.json()["msg_id"]
    matches = [
        item
        for item in client.get(
            "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
        ).json()["items"]
        if item["msg_id"] == msg_id
    ]
    assert len(matches) == 1


# -------------------------------------------------------------------- quoting


def test_quote_applied_only_when_reply_target_exists(client, auth):
    target = message_ids(client, auth)[0]
    applied = client.post(
        "/v1/send",
        json=send_body("引用回复", "quote-1", reply_to_msg_id=target),
        headers=auth,
    )
    assert applied.status_code == 200
    assert applied.json()["quote_applied"] is True


def test_unknown_reply_target_degrades_to_plain_send(client, auth):
    """F6: format-valid but unknown target is a normal send with
    ``quote_applied=false`` (contract 1.2's explicit degradation), not 400."""
    unknown = client.post(
        "/v1/send",
        json=send_body("引用未知消息", "quote-2", reply_to_msg_id="sc:missing"),
        headers=auth,
    )
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["quote_applied"] is False


# -------------------------------------------------------- real process restart


def test_msg_id_survives_uvicorn_process_restart(running_bridge, bridge_http, tmp_root):
    db_path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    body = send_body("跨进程重启", "restart-1")

    with running_bridge(db_path) as (base_url, token):
        headers = {TOKEN_HEADER: token}
        before = bridge_http.get(
            f"{base_url}/v1/messages",
            headers=headers,
            params={"chat_id": "zhangsan", "limit": 50},
        ).json()["items"]
        sent = bridge_http.post(f"{base_url}/v1/send", json=body, headers=headers)
        assert sent.status_code == 200, sent.text
        sent_payload = sent.json()
        echo = [
            item
            for item in bridge_http.get(
                f"{base_url}/v1/messages",
                headers=headers,
                params={"chat_id": "zhangsan", "limit": 50},
            ).json()["items"]
            if item["msg_id"] == sent_payload["msg_id"]
        ]
        assert len(echo) == 1

    # The process is gone; a brand-new one opens the same SQLite registry.
    with running_bridge(db_path) as (base_url, token):
        headers = {TOKEN_HEADER: token}
        after = bridge_http.get(
            f"{base_url}/v1/messages",
            headers=headers,
            params={"chat_id": "zhangsan", "limit": 50},
        ).json()["items"]
        resent = bridge_http.post(f"{base_url}/v1/send", json=body, headers=headers)

    before_ids = [item["msg_id"] for item in before]
    after_by_id = {item["msg_id"]: item for item in after}
    assert set(before_ids) <= set(after_by_id), "重启后种子消息的 msg_id 发生了变化"
    assert sent_payload["msg_id"] in after_by_id, "重启后已发送消息的 msg_id 丢失"
    # The send journal is durable too, so a retry replays the first receipt.
    assert resent.status_code == 200
    assert resent.json() == sent_payload
