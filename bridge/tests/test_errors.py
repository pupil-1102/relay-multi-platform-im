"""Error mapping: every driver failure leaves through the contract envelope.

No traceback, no driver exception class name, no naked ``500 Internal Server
Error`` text, no HTML. The specific codes in taskboard section 1.3 are also
checked (``client_not_running``, ``capability_unsupported``, ``rate_limited``).
"""
from __future__ import annotations

import pytest

from support import assert_envelope, no_traceback

from bridge.app.drivers.mock import MockDriver
from bridge.app.errors import BridgeError


class RuntimeErrorDriver(MockDriver):
    async def list_messages(self, **kwargs):  # noqa: ANN003
        raise RuntimeError("kaboom-secret-detail")


class ConnectionErrorDriver(MockDriver):
    async def list_conversations(self, **kwargs):  # noqa: ANN003
        raise ConnectionError("wecom client pipe closed")


class NotImplementedDriver(MockDriver):
    async def self_info(self):
        raise NotImplementedError("uia driver 未实现 self")


class RateLimitedDriver(MockDriver):
    async def send_text(self, **kwargs):  # noqa: ANN003
        raise BridgeError.rate_limited(retry_after=7)


def _client_with(client_factory, settings, driver_cls):
    return client_factory(
        settings=settings, driver=driver_cls(db_path=settings.db_path)
    )


def test_unexpected_driver_exception_becomes_envelope(client_factory, settings, auth):
    client = _client_with(client_factory, settings, RuntimeErrorDriver)
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    assert response.status_code == 500, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert_envelope(response.json(), code="internal_error", retryable=True)
    body = response.text
    no_traceback(body)
    assert "kaboom-secret-detail" not in body, "不得把 driver 异常文本泄漏给 Relay"
    assert "RuntimeError" not in body


def test_driver_connection_error_maps_to_client_not_running(
    client_factory, settings, auth
):
    client = _client_with(client_factory, settings, ConnectionErrorDriver)
    response = client.get("/v1/conversations", headers=auth)
    assert response.status_code == 503
    assert_envelope(response.json(), code="client_not_running", retryable=True)


def test_driver_not_implemented_maps_to_capability_unsupported(
    client_factory, settings, auth
):
    client = _client_with(client_factory, settings, NotImplementedDriver)
    response = client.get("/v1/self", headers=auth)
    assert response.status_code == 400
    assert_envelope(response.json(), code="capability_unsupported", retryable=False)


def test_driver_rate_limit_passthrough_and_retry_after(
    client_factory, settings, auth
):
    client = _client_with(client_factory, settings, RateLimitedDriver)
    response = client.post(
        "/v1/send",
        headers=auth,
        json={"chat_id": "zhangsan", "chat_type": "direct", "text": "限速"},
    )
    assert response.status_code == 429
    assert_envelope(response.json(), code="rate_limited", retryable=True)
    assert response.headers.get("Retry-After") == "7"


def test_unknown_route_returns_envelope(client, auth):
    response = client.get("/v1/does-not-exist", headers=auth)
    assert response.status_code == 404
    assert_envelope(response.json(), code="not_found", retryable=False)


def test_validation_error_returns_envelope(client, auth):
    response = client.post("/v1/send", json={}, headers=auth)
    assert response.status_code == 400
    assert_envelope(response.json(), code="bad_request", retryable=False)
    assert "chat_id" in response.text


@pytest.mark.parametrize(
    "params,cursor",
    [
        ({"chat_id": "zhangsan", "limit": 0}, None),
        ({"chat_id": "zhangsan", "since": "not-a-time"}, None),
        ({"chat_id": "zhangsan"}, "not-a-number"),
    ],
)
def test_bad_query_parameters_return_bad_request(client, auth, params, cursor):
    if cursor is not None:
        params = {**params, "cursor": cursor}
    response = client.get("/v1/messages", headers=auth, params=params)
    assert response.status_code == 400, response.text
    assert_envelope(response.json(), code="bad_request", retryable=False)


def test_since_without_timezone_is_rejected(client, auth):
    response = client.get(
        "/v1/conversations", headers=auth, params={"since": "2026-11-30T13:00:00"}
    )
    assert response.status_code == 400
    assert_envelope(response.json(), code="bad_request", retryable=False)


def test_oversized_upload_is_rejected_without_writing(client_factory, auth):
    client = client_factory(max_file_bytes=8)
    response = client.post(
        "/v1/send-file",
        headers=auth,
        data={"chat_id": "zhangsan"},
        files={"file": ("big.bin", b"0123456789", "application/octet-stream")},
    )
    assert response.status_code == 413
    assert_envelope(response.json(), code="file_too_large", retryable=False)


def test_error_envelope_has_no_extra_keys(client, auth):
    for response in (
        client.get("/v1/nope", headers=auth),
        client.get("/v1/health", headers={}),
        client.post("/v1/send", json={}, headers=auth),
    ):
        payload = response.json()
        assert set(payload) == {"error"}
        assert set(payload["error"]) == {"code", "message", "retryable"}
