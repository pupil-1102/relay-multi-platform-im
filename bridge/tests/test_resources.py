"""Resource downloads: binary body, headers and path-traversal rejection.

``GET /v1/messages/{msg_id}/resources/{rid}`` is the one endpoint that hands raw
bytes to Relay. The filename reaches an HTTP header, so it is encoded per
RFC5987, and identifiers must never be able to address anything outside the
driver's resource store.
"""
from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from support import assert_envelope

from bridge.app.drivers.base import DriverMessagePage
from bridge.app.drivers.mock import MockDriver
from bridge.app.errors import BridgeError
from bridge.app.factory import create_app
from bridge.app.service import (
    content_disposition,
    sanitize_filename,
    sanitize_mime,
    validate_path_component,
)


def seed_image(client, auth):
    items = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    ).json()["items"]
    return next(item for item in items if item["resources"])


# ------------------------------------------------------------------ downloads


def test_download_returns_binary_with_headers(client, auth):
    message = seed_image(client, auth)
    resource = message["resources"][0]
    response = client.get(
        f"/v1/messages/{message['msg_id']}/resources/{resource['resource_id']}",
        headers=auth,
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/png")
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(response.content) == resource["size"]
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    # RFC5987: UTF-8 + percent-encoded, plus an ASCII fallback filename.
    assert "filename*=UTF-8''" in disposition
    assert "%E6%8A%A5%E8%A1%A8.png" in disposition
    assert "\r" not in disposition and "\n" not in disposition


def test_download_roundtrips_sent_file_bytes(client, auth):
    payload = b"\x00\x01bridge-file-\xe4\xb8\xad\xe6\x96\x87"
    sent = client.post(
        "/v1/send-file",
        headers=auth,
        data={"chat_id": "zhangsan"},
        files={"file": ("二进制.bin", payload, "application/octet-stream")},
    )
    assert sent.status_code == 200
    msg_id = sent.json()["msg_id"]
    message = next(
        item
        for item in client.get(
            "/v1/messages", headers=auth, params={"chat_id": "zhangsan", "limit": 50}
        ).json()["items"]
        if item["msg_id"] == msg_id
    )
    resource = message["resources"][0]
    response = client.get(
        f"/v1/messages/{msg_id}/resources/{resource['resource_id']}", headers=auth
    )
    assert response.status_code == 200
    assert response.content == payload
    assert "filename*=UTF-8''" in response.headers["content-disposition"]


def test_unknown_resource_returns_envelope(client, auth):
    response = client.get(
        "/v1/messages/sc:seed-3/resources/does-not-exist", headers=auth
    )
    assert response.status_code == 404
    assert_envelope(response.json(), code="resource_missing", retryable=False)


# ------------------------------------------------------------- attack surface


def test_backslash_traversal_is_rejected(client, auth):
    response = client.get(
        "/v1/messages/sc:seed-3/resources/..%5C..%5Cwindows%5Cwin.ini", headers=auth
    )
    assert response.status_code == 400, response.text
    assert_envelope(response.json(), code="bad_request", retryable=False)
    assert b"[" not in response.content


def test_encoded_slash_traversal_never_returns_file(client, auth):
    response = client.get(
        "/v1/messages/sc:seed-3/resources/..%2F..%2Fetc%2Fpasswd", headers=auth
    )
    assert response.status_code in {400, 404}, response.text
    assert response.headers["content-type"].startswith("application/json")
    payload = response.json()
    assert "error" in payload
    assert b"root:" not in response.content


def test_msg_id_traversal_is_rejected(client, auth):
    response = client.get(
        "/v1/messages/..%5C..%5Csecret/resources/res-seed-3", headers=auth
    )
    assert response.status_code == 400
    assert_envelope(response.json(), code="bad_request", retryable=False)


def test_driver_filename_is_sanitized(client_factory, settings, auth):
    class TraversalFilenameDriver(MockDriver):
        async def list_messages(self, *, chat_id, since, limit, cursor):
            page = await super().list_messages(
                chat_id=chat_id, since=since, limit=limit, cursor=cursor
            )
            items = []
            for message in page.items:
                resources = tuple(
                    replace(resource, filename="../../etc/" + resource.filename)
                    for resource in message.resources
                )
                items.append(replace(message, resources=resources))
            return DriverMessagePage(items=items, next_cursor=page.next_cursor)

    driver = TraversalFilenameDriver(db_path=settings.db_path)
    with TestClient(
        create_app(settings, driver=driver), raise_server_exceptions=False
    ) as client:
        message = seed_image(client, auth)
        resource = message["resources"][0]
        assert resource["filename"] == "报表.png"
        response = client.get(
            f"/v1/messages/{message['msg_id']}/resources/{resource['resource_id']}",
            headers=auth,
        )
        assert response.status_code == 200
        disposition = response.headers["content-disposition"]
        assert "../../etc/" not in disposition
        assert "filename*=UTF-8''%E6%8A%A5%E8%A1%A8.png" in disposition


# --------------------------------------------------------------- unit helpers


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\windows\\win.ini", "win.ini"),
        ("C:\\temp\\a.txt", "a.txt"),
        ("/tmp/x.bin", "x.bin"),
        ('weird";name.txt', "weirdname.txt"),
        ("报表.png", "报表.png"),
        ("", "download.bin"),
        (None, "download.bin"),
    ],
)
def test_sanitize_filename(raw, expected):
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_strips_control_bytes():
    cleaned = sanitize_filename("a\r\nX-Injected: yes.txt")
    assert "\r" not in cleaned and "\n" not in cleaned
    assert "X-Injected" in cleaned


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("image/png; charset=binary", "image/png"),
        ("application/pdf", "application/pdf"),
        ("bad\r\nX: y", "application/octet-stream"),
        ("", "application/octet-stream"),
        (None, "application/octet-stream"),
    ],
)
def test_sanitize_mime(raw, expected):
    assert sanitize_mime(raw) == expected


def test_content_disposition_never_contains_raw_newlines_or_quotes():
    header = content_disposition('报"\r\n表.png')
    assert header.startswith("attachment;")
    assert "\r" not in header and "\n" not in header
    assert 'filename="' in header
    assert "filename*=UTF-8''" in header
    assert header.count('"') == 2


@pytest.mark.parametrize(
    "value", ["", "  x", "x  ", "../x", "a/b", "a\\b", "a\x00b", "a\nb", "x" * 181, "中文资源"]
)
def test_validate_path_component_rejects_traversal(value):
    with pytest.raises(BridgeError) as excinfo:
        validate_path_component(value, field_name="resource_id")
    assert excinfo.value.status_code == 400


@pytest.mark.parametrize(
    "value",
    [
        "sc:abc-123",
        "res_1",
        "12345678@chatroom",
        "abc@im.chatroom",
        "$group_1",
        "file@2024",
        "a.b.c",
        "sc:x:y",
    ],
)
def test_validate_path_component_accepts_opaque_keys(value):
    assert validate_path_component(value, field_name="resource_id") == value
