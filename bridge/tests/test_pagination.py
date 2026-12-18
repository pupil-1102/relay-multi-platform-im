"""Pagination, ``since`` filtering and limit clamping.

The contract says: cursor pagination with ``next_cursor`` (null when done),
``limit <= 50`` for messages/conversations and ``limit <= 200`` for contacts.
The bridge clamps oversized limits instead of failing, so a misconfigured Relay
degrades gracefully, while non-positive/malformed values are rejected.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta


def send(client, auth, text: str, client_msg_id: str):
    response = client.post(
        "/v1/send",
        headers=auth,
        json={
            "chat_id": "zhangsan",
            "chat_type": "direct",
            "text": text,
            "client_msg_id": client_msg_id,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["msg_id"]


def future() -> str:
    return (datetime.now(UTC) + timedelta(days=1)).isoformat(timespec="milliseconds")


def past() -> str:
    return (datetime.now(UTC) - timedelta(days=3650)).isoformat(timespec="milliseconds")


def test_messages_pagination_walks_every_page(client, auth):
    for index in range(3):
        send(client, auth, f"分页 {index}", f"page-{index}")

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params = {"chat_id": "zhangsan", "limit": 2}
        if cursor:
            params["cursor"] = cursor
        response = client.get("/v1/messages", headers=auth, params=params)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert len(payload["items"]) <= 2
        seen.extend(item["msg_id"] for item in payload["items"])
        pages += 1
        assert pages <= 10, "分页游标没有收敛"
        cursor = payload["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 6, f"应读到 6 条消息，实际 {len(seen)}"
    assert len(set(seen)) == 6, "分页出现重复消息"


def test_last_page_has_null_next_cursor(client, auth):
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
    )
    assert response.json()["next_cursor"] is None


def test_oversized_limit_is_clamped(client, auth):
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 500}
    )
    assert response.status_code == 200
    assert len(response.json()["items"]) <= 50

    conversations = client.get("/v1/conversations", headers=auth, params={"limit": 500})
    assert conversations.status_code == 200
    assert len(conversations.json()["items"]) <= 50


def test_since_filters_messages(client, auth):
    empty = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "since": future()}
    )
    assert empty.status_code == 200
    assert empty.json()["items"] == []

    everything = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "since": past()}
    )
    assert len(everything.json()["items"]) == 3


def test_since_accepts_z_suffix(client, auth):
    response = client.get(
        "/v1/conversations",
        headers=auth,
        params={"since": "2000-01-01T00:00:00Z"},
    )
    assert response.status_code == 200
    assert response.json()["items"]


def test_conversations_since_and_limit(client, auth):
    empty = client.get(
        "/v1/conversations", headers=auth, params={"since": future()}
    )
    assert empty.status_code == 200
    assert empty.json()["items"] == []

    limited = client.get("/v1/conversations", headers=auth, params={"limit": 1})
    assert limited.status_code == 200
    assert len(limited.json()["items"]) == 1


def test_contacts_query_and_limit(client, auth):
    by_name = client.get("/v1/contacts", headers=auth, params={"q": "李"})
    assert by_name.status_code == 200
    assert [item["userid"] for item in by_name.json()["items"]] == ["lisi"]

    by_userid = client.get("/v1/contacts", headers=auth, params={"q": "wangwu"})
    assert [item["userid"] for item in by_userid.json()["items"]] == ["wangwu"]

    missing = client.get("/v1/contacts", headers=auth, params={"q": "不存在的人"})
    assert missing.json()["items"] == []

    limited = client.get("/v1/contacts", headers=auth, params={"limit": 1})
    assert len(limited.json()["items"]) == 1


def test_members_of_unknown_conversation_is_empty(client, auth):
    response = client.get("/v1/conversations/nobody/members", headers=auth)
    assert response.status_code == 200
    assert response.json() == {"items": []}
