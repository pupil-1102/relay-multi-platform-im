from __future__ import annotations

import httpx
import pytest

from backend.app.platform.base import PlatformError
from backend.app.services import contacts as contacts_service


async def _contact(client: httpx.AsyncClient, platform: str, name: str | None = None) -> dict:
    items = (await client.get("/api/contacts")).json()["items"]
    for item in items:
        handles = [entry for entry in item["platforms"] if entry["platform"] == platform]
        if not handles:
            continue
        if name is None or item["display_name"] == name:
            return item
    raise AssertionError(f"no contact bound to {platform} (name={name})")


def _handle(contact: dict, platform: str) -> str:
    return next(entry["handle"] for entry in contact["platforms"] if entry["platform"] == platform)


def _stub_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject the module-level dws profile resolver (contract I-2)."""

    async def _fake_resolve(settings, user_id):  # noqa: ANN001
        return f"dingTestCorp0000000000000000000000:{user_id}"

    monkeypatch.setattr(
        "backend.app.platform.dingtalk.resolve_dws_profile", _fake_resolve
    )


@pytest.mark.asyncio
async def test_wecom_start_creates_visible_conversation(auth_client: httpx.AsyncClient, app):
    """WeCom only returns a msgid; the peer userid must become the chat key."""
    contact = await _contact(auth_client, "wecom")
    handle = _handle(contact, "wecom")

    response = await auth_client.post(
        "/api/conversations/start",
        json={
            "platform": "wecom",
            "contact_id": contact["id"],
            "text": "你好，发起企业微信私聊",
            "client_msg_id": "start-wecom-1",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["message"]["delivery_status"] == "sent"
    assert body["message"]["platform_chat_id"] == handle

    conversations = (await auth_client.get("/api/conversations")).json()["items"]
    assert body["conversation_id"] in {item["id"] for item in conversations}

    wecom = app.state.adapters.get("wecom")
    assert wecom.outbox[-1]["kind"] == "send"
    assert wecom.outbox[-1]["to"] == handle


@pytest.mark.asyncio
async def test_feishu_start_with_external_open_id(auth_client: httpx.AsyncClient):
    response = await auth_client.post(
        "/api/conversations/start",
        json={
            "platform": "feishu",
            "handle": "ou_external_person_0001",
            "display_name": "外部联系人",
            "text": "你好，这是外部联系人私聊",
            "client_msg_id": "start-feishu-1",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["message"]["platform_chat_id"] == "ou_external_person_0001"

    conversations = (await auth_client.get("/api/conversations")).json()["items"]
    started = next(item for item in conversations if item["id"] == body["conversation_id"])
    assert started["platform"] == "feishu"
    assert started["title"] == "外部联系人"

    # The external contact is persisted only after a successful delivery.
    contacts = (await auth_client.get("/api/contacts")).json()["items"]
    assert any(item["display_name"] == "外部联系人" for item in contacts)


@pytest.mark.asyncio
async def test_dingtalk_start_without_cid_fails_before_sending(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def no_chat(settings, name, *, profile):  # noqa: ANN001
        return ""

    monkeypatch.setattr(contacts_service, "resolve_dingtalk_conversation", no_chat)
    _stub_profile(monkeypatch)
    contact = await _contact(auth_client, "dingtalk", "周予安")
    before = len((await auth_client.get("/api/messages")).json()["items"])

    response = await auth_client.post(
        "/api/conversations/start",
        json={
            "platform": "dingtalk",
            "contact_id": contact["id"],
            "text": "钉钉发起会话",
            "client_msg_id": "start-dingtalk-nocid",
        },
    )
    assert response.status_code == 502, response.text
    assert "cid" in response.json()["detail"]

    after = (await auth_client.get("/api/messages")).json()["items"]
    assert len(after) == before, "a failed start must not leave a delivered orphan message"


@pytest.mark.asyncio
async def test_dingtalk_start_surfaces_dws_errors(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def boom(settings, name, *, profile):  # noqa: ANN001
        raise PlatformError("DWS 通讯录查询失败: dws 未登录", code="dingtalk_dws_contacts")

    monkeypatch.setattr(contacts_service, "resolve_dingtalk_conversation", boom)
    _stub_profile(monkeypatch)
    contact = await _contact(auth_client, "dingtalk", "周予安")

    response = await auth_client.post(
        "/api/conversations/start",
        json={
            "platform": "dingtalk",
            "contact_id": contact["id"],
            "text": "钉钉发起会话",
            "client_msg_id": "start-dingtalk-dwserror",
        },
    )
    assert response.status_code == 502, response.text
    assert "dws" in response.json()["detail"]


@pytest.mark.asyncio
async def test_dingtalk_start_with_resolved_cid(
    auth_client: httpx.AsyncClient, app, monkeypatch: pytest.MonkeyPatch
):
    seen: dict[str, str] = {}

    async def cid(settings, name, *, profile):  # noqa: ANN001
        assert name == "周予安"
        seen["profile"] = profile
        return "cid_test_conversation_001"

    monkeypatch.setattr(contacts_service, "resolve_dingtalk_conversation", cid)
    _stub_profile(monkeypatch)
    contact = await _contact(auth_client, "dingtalk", "周予安")

    response = await auth_client.post(
        "/api/conversations/start",
        json={
            "platform": "dingtalk",
            "contact_id": contact["id"],
            "text": "钉钉发起会话",
            "client_msg_id": "start-dingtalk-cid",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["message"]["platform_chat_id"] == "cid_test_conversation_001"
    # The conversation list is read under the CALLER's own profile.
    assert ":" in seen.get("profile", ""), "resolution must be profile-scoped"

    dingtalk = app.state.adapters.get("dingtalk")
    assert dingtalk.outbox[-1]["to"] == "cid_test_conversation_001"
