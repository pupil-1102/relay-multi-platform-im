"""Hardening: pre-router auth, upload pre-check, docs off, size caps, id policy."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from support import assert_envelope

from bridge.app.drivers.base import DriverMessagePage
from bridge.app.drivers.mock import MockDriver


def seed_image(client, auth):
    items = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    ).json()["items"]
    return next(item for item in items if item["resources"])


# --------------------------------------------------- auth before body parsing


def test_missing_token_beats_malformed_json(client):
    response = client.post(
        "/v1/send",
        content=b"{this-is-not-json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 401, response.text
    assert_envelope(response.json(), code="unauthorized", retryable=False)


def test_wrong_token_beats_malformed_json(client):
    response = client.post(
        "/v1/send",
        content=b"{this-is-not-json",
        headers={"Content-Type": "application/json", "X-Relay-Token": "wrong"},
    )
    assert response.status_code == 401
    assert_envelope(response.json(), code="unauthorized", retryable=False)


def test_missing_token_beats_oversized_body(client):
    response = client.post(
        "/v1/send",
        content=b"x" * 70_000,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 401, "鉴权应先于请求体大小检查"
    assert_envelope(response.json(), code="unauthorized", retryable=False)


def test_oversized_body_is_rejected_before_parsing(client_factory, auth):
    client = client_factory(max_file_bytes=8)
    body = json.dumps({"chat_id": "zhangsan", "text": "x" * 70_000}).encode()
    response = client.post(
        "/v1/send",
        content=body,
        headers={**auth, "Content-Type": "application/json"},
    )
    assert response.status_code == 413, response.text
    assert_envelope(response.json(), code="file_too_large", retryable=False)


def test_normal_body_passes_through_guard(client, auth):
    response = client.post(
        "/v1/send",
        headers=auth,
        json={"chat_id": "zhangsan", "chat_type": "direct", "text": "正常大小"},
    )
    assert response.status_code == 200, response.text


# --------------------------------------------------------------- docs disabled


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_interactive_docs_are_disabled(client, auth, path):
    response = client.get(path, headers=auth)
    assert response.status_code == 404, (path, response.status_code)
    assert_envelope(response.json(), code="not_found", retryable=False)


# ------------------------------------------------------------ download size cap


def test_download_over_cap_returns_413(client_factory, auth):
    client = client_factory(max_download_bytes=4)
    message = seed_image(client, auth)
    resource = message["resources"][0]
    response = client.get(
        f"/v1/messages/{message['msg_id']}/resources/{resource['resource_id']}",
        headers=auth,
    )
    assert response.status_code == 413, response.text
    assert_envelope(response.json(), code="file_too_large", retryable=False)


# --------------------------------------------------- no fallback for unknown id


class RecordingDriver(MockDriver):
    def __init__(self, **kwargs):  # noqa: ANN003
        super().__init__(**kwargs)
        self.read_calls = 0

    async def read_resource(self, **kwargs):  # noqa: ANN003
        self.read_calls += 1
        return await super().read_resource(**kwargs)


def test_unallocated_msg_id_is_404_without_calling_driver(
    client_factory, settings, auth
):
    driver = RecordingDriver(db_path=settings.db_path)
    client = client_factory(settings=settings, driver=driver)
    response = client.get(
        "/v1/messages/sc:never-allocated/resources/anything", headers=auth
    )
    assert response.status_code == 404, response.text
    assert_envelope(response.json(), code="resource_missing", retryable=False)
    assert driver.read_calls == 0, "未分配的 msg_id 不应到达 driver（防止猜测式访问）"


# ------------------------------------------------------- over-long id policy


class OverlongChatIdDriver(MockDriver):
    async def list_messages(self, **kwargs):  # noqa: ANN003
        page = await super().list_messages(**kwargs)
        items = [replace(message, chat_id="x" * 181) for message in page.items]
        return DriverMessagePage(items=items, next_cursor=page.next_cursor)

    async def list_conversations(self, **kwargs):  # noqa: ANN003
        rows = await super().list_conversations(**kwargs)
        return [replace(row, chat_id="y" * 181) for row in rows]


class OverlongSenderIdDriver(MockDriver):
    async def list_messages(self, **kwargs):  # noqa: ANN003
        page = await super().list_messages(**kwargs)
        items = [replace(message, sender_id="s" * 161) for message in page.items]
        return DriverMessagePage(items=items, next_cursor=page.next_cursor)


def test_overlong_driver_ids_are_skipped_not_truncated(
    client_factory, settings, auth
):
    client = client_factory(
        settings=settings, driver=OverlongChatIdDriver(db_path=settings.db_path)
    )
    messages = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    assert messages.status_code == 200
    assert messages.json()["items"] == [], "超 180 的 chat_id 应跳过而不是截断"
    conversations = client.get("/v1/conversations", headers=auth)
    assert conversations.status_code == 200
    assert conversations.json()["items"] == []


def test_overlong_sender_id_is_skipped(client_factory, settings, auth):
    client = client_factory(
        settings=settings, driver=OverlongSenderIdDriver(db_path=settings.db_path)
    )
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_overlong_chat_id_request_is_rejected(client, auth):
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "x" * 181}
    )
    assert response.status_code == 400, response.text
    assert_envelope(response.json(), code="bad_request", retryable=False)


# ------------------------------------------------- validation message hygiene


def test_validation_error_never_echoes_input_value(client, auth):
    response = client.post(
        "/v1/send",
        headers=auth,
        json={"chat_id": "zhangsan", "text": {"secret": "leak-me-please"}},
    )
    assert response.status_code == 400, response.text
    payload = response.json()
    assert_envelope(payload, code="bad_request", retryable=False)
    body = response.text
    assert "leak-me-please" not in body, "校验错误不得回显 input_value"
    assert "input" not in payload["error"]["message"]
    assert "body.text" in payload["error"]["message"]
