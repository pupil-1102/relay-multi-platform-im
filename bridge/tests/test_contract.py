"""Happy path for all ten frozen endpoints, field-set exact.

Every assertion goes through ``support.assert_*``, which compares the complete
JSON key set and the JSON type of every value against taskboard section 1.2 —
missing fields, invented fields and ``bool``/``int`` swaps all fail.
"""
from __future__ import annotations

from support import (
    assert_capabilities,
    assert_contact,
    assert_conversation,
    assert_health,
    assert_member,
    assert_message,
    assert_self,
    assert_send,
    assert_send_file,
)


def seed_image_message(client, auth):
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    assert response.status_code == 200
    items = response.json()["items"]
    for item in items:
        if item["resources"]:
            return item
    raise AssertionError("mock 种子数据里应有带资源的消息")


# 1 ---------------------------------------------------------------- /v1/health
def test_health_happy_path(client, auth):
    response = client.get("/v1/health", headers=auth)
    assert response.status_code == 200
    payload = response.json()
    assert_health(payload)
    assert payload["ok"] is True
    assert payload["state"] == "running"
    assert payload["logged_in"] is True
    assert payload["queue_depth"] == 0
    assert response.headers["content-type"].startswith("application/json")


# 2 ------------------------------------------------------------------ /v1/self
def test_self_happy_path(client, auth):
    response = client.get("/v1/self", headers=auth)
    assert response.status_code == 200
    payload = response.json()
    assert_self(payload)
    assert payload["userid"] == "owner_wx"
    assert payload["name"] == "演示用户"


# 3 ---------------------------------------------------------- /v1/capabilities
def test_capabilities_happy_path(client, auth):
    response = client.get("/v1/capabilities", headers=auth)
    assert response.status_code == 200
    payload = response.json()
    assert_capabilities(payload)
    assert payload == {
        "profile": "bridge",
        "stable_ids": True,
        "per_message_ts": True,
        "history_backfill": "full",
        "file_original": True,
        "send_receipt": True,
        "quote_reply": True,
        "mentions": True,
        "contacts": "directory",
        "group_members": True,
    }


# 4 --------------------------------------------------------- /v1/conversations
def test_conversations_happy_path(client, auth):
    response = client.get("/v1/conversations", headers=auth, params={"limit": 50})
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"items", "next_cursor"}
    assert isinstance(payload["items"], list) and payload["items"]
    assert payload["next_cursor"] is None
    for item in payload["items"]:
        assert_conversation(item)
    chat_ids = {item["chat_id"] for item in payload["items"]}
    assert {"zhangsan", "group_demo"} <= chat_ids


# 5 -------------------------------------------------------------- /v1/messages
def test_messages_happy_path(client, auth):
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
    )
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"items", "next_cursor"}
    assert payload["next_cursor"] is None
    assert len(payload["items"]) == 3
    for item in payload["items"]:
        assert_message(item)
    # Chronological order is what the mirror expects to ingest.
    timestamps = [item["ts"] for item in payload["items"]]
    assert timestamps == sorted(timestamps)
    assert payload["items"][0]["text"] == "在吗"
    assert payload["items"][1]["is_self"] is True
    assert payload["items"][2]["type"] == "image"


# 6 --------------------------------------------------------------- resources
def test_resource_download_happy_path(client, auth):
    message = seed_image_message(client, auth)
    resource = message["resources"][0]
    url = f"/v1/messages/{message['msg_id']}/resources/{resource['resource_id']}"
    response = client.get(url, headers=auth)
    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "filename*=UTF-8''" in disposition
    assert "%E6%8A%A5%E8%A1%A8.png" in disposition  # 报表.png
    assert "\r" not in disposition and "\n" not in disposition
    assert response.headers["content-type"].startswith("image/png")
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(response.content) == resource["size"]


# 7 ------------------------------------------------------------------ /v1/send
def test_send_happy_path(client, auth):
    body = {
        "chat_id": "zhangsan",
        "chat_type": "direct",
        "text": "契约 happy path",
        "client_msg_id": "contract-send-1",
    }
    response = client.post("/v1/send", json=body, headers=auth)
    assert response.status_code == 200
    payload = response.json()
    assert_send(payload)
    assert payload["quote_applied"] is False


# 8 ------------------------------------------------------------- /v1/send-file
def test_send_file_happy_path(client, auth):
    response = client.post(
        "/v1/send-file",
        headers=auth,
        data={"chat_id": "zhangsan", "text": "文件说明", "client_msg_id": "contract-file-1"},
        files={"file": ("契约.txt", b"bridge-contract-file", "text/plain")},
    )
    assert response.status_code == 200
    payload = response.json()
    assert_send_file(payload)
    assert payload["caption_msg_id"] is not None

    read = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
    ).json()
    messages = {item["msg_id"]: item for item in read["items"]}
    assert payload["msg_id"] in messages
    file_message = messages[payload["msg_id"]]
    assert file_message["is_self"] is True
    assert file_message["resources"], "发出的文件消息应带 resources"
    assert payload["caption_msg_id"] in messages
    assert messages[payload["caption_msg_id"]]["text"] == "文件说明"

    resource = file_message["resources"][0]
    download = client.get(
        f"/v1/messages/{file_message['msg_id']}/resources/{resource['resource_id']}",
        headers=auth,
    )
    assert download.status_code == 200
    assert download.content == b"bridge-contract-file"
    assert download.headers["content-type"].startswith("text/plain")


# 9 -------------------------------------------------------------- /v1/contacts
def test_contacts_happy_path(client, auth):
    response = client.get("/v1/contacts", headers=auth, params={"limit": 200})
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"items"}
    assert len(payload["items"]) == 3
    for item in payload["items"]:
        assert_contact(item)
    kinds = {item["userid"]: item["kind"] for item in payload["items"]}
    assert kinds == {
        "lisi": "internal",
        "wangwu": "external",
        "zhangsan": "internal",
    }


# 10 ---------------------------------------------- /v1/conversations/{id}/members
def test_members_happy_path(client, auth):
    response = client.get(
        "/v1/conversations/group_demo/members", headers=auth
    )
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"items"}
    assert len(payload["items"]) == 3
    for item in payload["items"]:
        assert_member(item)
    assert {item["userid"] for item in payload["items"]} == {
        "owner_wx",
        "lisi",
        "wangwu",
    }

    direct = client.get("/v1/conversations/zhangsan/members", headers=auth)
    assert direct.status_code == 200
    assert {item["userid"] for item in direct.json()["items"]} == {
        "owner_wx",
        "zhangsan",
    }
