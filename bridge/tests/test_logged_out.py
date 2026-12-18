"""Logged-out behaviour (taskboard section 1.3, design section 6.4).

The mirror must be able to tell "needs a human to scan a QR code" apart from
"client is restarting": ``401 logged_out`` is final, ``/v1/health`` stays
answerable and reports ``ok=false`` so Relay can render the right banner.
"""
from __future__ import annotations

import pytest

from support import assert_envelope

READ_ENDPOINTS = [
    ("self", "GET", "/v1/self", None),
    ("conversations", "GET", "/v1/conversations", {"limit": 5}),
    ("messages", "GET", "/v1/messages", {"chat_id": "zhangsan"}),
    ("contacts", "GET", "/v1/contacts", {"limit": 5}),
    ("members", "GET", "/v1/conversations/zhangsan/members", None),
    ("resource", "GET", "/v1/messages/sc:seed-3/resources/res-seed-3", None),
]


@pytest.fixture
def logged_out_client(client_factory):
    return client_factory(mock_logged_in=False)


def test_health_reports_logged_out(logged_out_client, auth):
    response = logged_out_client.get("/v1/health", headers=auth)
    assert response.status_code == 200, "health 必须始终可用，否则 Relay 无法判断状态"
    payload = response.json()
    assert payload["ok"] is False
    assert payload["logged_in"] is False
    assert payload["state"] == "login_required"


@pytest.mark.parametrize(
    "name,method,path,params", READ_ENDPOINTS, ids=[item[0] for item in READ_ENDPOINTS]
)
def test_logged_out_reads_return_logged_out(
    logged_out_client, auth, name, method, path, params
):
    response = logged_out_client.request(
        method, path, headers=auth, params=params or {}
    )
    assert response.status_code == 401, (name, response.status_code, response.text)
    assert_envelope(response.json(), code="logged_out", retryable=False)


def test_logged_out_send_returns_logged_out(logged_out_client, auth):
    response = logged_out_client.post(
        "/v1/send",
        headers=auth,
        json={"chat_id": "zhangsan", "chat_type": "direct", "text": "未登录发送"},
    )
    assert response.status_code == 401
    assert_envelope(response.json(), code="logged_out", retryable=False)


def test_logged_out_send_file_returns_logged_out(logged_out_client, auth):
    response = logged_out_client.post(
        "/v1/send-file",
        headers=auth,
        data={"chat_id": "zhangsan"},
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert response.status_code == 401
    assert_envelope(response.json(), code="logged_out", retryable=False)


def test_capabilities_still_answer_when_logged_out(logged_out_client, auth):
    """Capabilities describe the driver profile, not the live login."""
    response = logged_out_client.get("/v1/capabilities", headers=auth)
    assert response.status_code == 200
    assert response.json()["profile"] == "bridge"


def test_logged_out_requires_valid_token_too(logged_out_client, auth):
    """Auth is checked before login state: no token means unauthorized."""
    response = logged_out_client.get("/v1/self", headers={})
    assert response.status_code == 401
    assert_envelope(response.json(), code="unauthorized", retryable=False)
