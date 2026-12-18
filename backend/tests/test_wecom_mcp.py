"""WeCom MCP 「消息」 integration: the only official user-identity send path.

Verified on the live deployment: ``message_send`` reads back under the operator's
own name (测试甲) rather than the bot's (relay平台), which makes it the preferred
send path. These tests pin the pieces Relay depends on:

  * the apikey never appears in an error message;
  * an MCP failure falls back to the aibot path instead of losing the message;
  * a member userid is not passed straight through as a chat_id (WeCom rejects
    it with 40073 — the adapter resolves it via the bot's session list).
"""
from __future__ import annotations

import json

import httpx
import pytest

from backend.app.config import Settings
from backend.app.platform.base import AccountContext, PlatformError
from backend.app.platform.wecom import WeComAdapter
from backend.app.services import wecom_mcp


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        wecom_corp_id="wwcorp",
        wecom_secret="secret",
        wecom_agent_id="1000002",
        **overrides,
    )


def _account() -> AccountContext:
    return AccountContext(platform="wecom", user_id="u1", platform_user_id="TestUserB")


def _mcp_response(tool_payload: dict) -> dict:
    """A JSON-RPC tools/call response whose text is the WeCom result object."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [{"type": "text", "text": json.dumps(tool_payload)}]
        },
    }


def test_api_key_is_not_leaked_in_the_endpoint_error(monkeypatch):
    """The apikey rides in the query string; an error must never echo the URL."""
    settings = _settings(wecom_mcp_api_key="SECRETKEY123")

    async def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    with pytest.raises(wecom_mcp.WeComMcpError) as exc:
        import asyncio

        asyncio.run(wecom_mcp.send_text(settings, chat_id="woswjTest", text="hi"))
    assert "SECRETKEY123" not in str(exc.value)
    assert "SECRETKEY123" not in (exc.value.message or "")


def test_errcode_850001_maps_to_an_actionable_message():
    payload = _mcp_response({"errcode": 850001, "errmsg": "invalid api key"})
    with pytest.raises(wecom_mcp.WeComMcpError) as exc:
        wecom_mcp._tool_result(payload)
    assert "850001" in str(exc.value)
    assert "7 天" in str(exc.value) or "重新复制" in str(exc.value)


def test_errcode_40073_explains_the_chat_id_mistake():
    payload = _mcp_response({"errcode": 40073, "errmsg": "非法的 'chat_id'"})
    with pytest.raises(wecom_mcp.WeComMcpError) as exc:
        wecom_mcp._tool_result(payload)
    assert "userid" in str(exc.value)


def test_unconfigured_key_is_reported_not_swallowed():
    settings = _settings(wecom_mcp_api_key="")
    import asyncio

    with pytest.raises(wecom_mcp.WeComMcpError) as exc:
        asyncio.run(wecom_mcp.send_text(settings, chat_id="x", text="hi"))
    assert exc.value.code == "wecom_mcp_unconfigured"


def test_a_successful_send_returns_the_inner_result():
    payload = _mcp_response({"errcode": 0, "errmsg": "ok"})
    assert wecom_mcp._tool_result(payload)["errcode"] == 0


@pytest.mark.asyncio
async def test_send_text_prefers_mcp_when_configured(monkeypatch):
    """With an apikey set, send_text goes through the MCP path."""
    settings = _settings(wecom_mcp_api_key="KEY", wecom_aibot_only=True)
    adapter = WeComAdapter(settings)
    called: list[str] = []

    async def fake_mcp(handle: str, text: str):
        called.append(handle)
        from backend.app.platform.base import SendResult

        return SendResult(platform_msg_id="", raw={"channel": "wecom_mcp"})

    monkeypatch.setattr(adapter, "_mcp_send", fake_mcp)
    result = await adapter.send_text(_account(), "TestUserB", "hi")
    assert called == ["TestUserB"]
    assert result.raw["channel"] == "wecom_mcp"


@pytest.mark.asyncio
async def test_mcp_failure_falls_back_to_aibot(monkeypatch):
    """A dead MCP authorisation must not lose the message while aibot works."""
    settings = _settings(wecom_mcp_api_key="KEY", wecom_aibot_only=True)
    adapter = WeComAdapter(settings)
    sent: list[str] = []

    class _Aibot:
        async def send_to_chat(self, chat_id: str, text: str) -> None:
            sent.append(chat_id)

    adapter.bind_aibot(_Aibot())

    async def failing_mcp(handle: str, text: str):
        raise PlatformError("mcp down", code="wecom_mcp_850001")

    monkeypatch.setattr(adapter, "_mcp_send", failing_mcp)
    result = await adapter.send_text(_account(), "TestUserB", "hi")
    assert sent == ["TestUserB"]
    assert result.raw["channel"] == "aibot"


@pytest.mark.asyncio
async def test_a_member_userid_is_not_sent_as_a_chat_id(monkeypatch):
    """A directory userid never becomes the MCP chat_id: the opaque id does."""
    settings = _settings(wecom_mcp_api_key="KEY")
    adapter = WeComAdapter(settings)
    sessions = [
        {"chat_id": "woswjTestOPAQUE", "chat_name": "测试壬", "chat_type": "single"},
    ]

    async def fake_list(_settings):  # noqa: ANN001
        return sessions

    async def fake_name(self, userid: str) -> str:  # noqa: ANN001
        return "测试壬"

    monkeypatch.setattr(wecom_mcp, "list_sessions", fake_list)
    monkeypatch.setattr(WeComAdapter, "_member_name", fake_name)

    resolved = await adapter._mcp_chat_id("TestUserB")
    assert resolved == "woswjTestOPAQUE"


@pytest.mark.asyncio
async def test_unknown_target_raises_a_clear_error(monkeypatch):
    settings = _settings(wecom_mcp_api_key="KEY")
    adapter = WeComAdapter(settings)

    async def fake_list(_settings):  # noqa: ANN001
        return [{"chat_id": "x", "chat_name": "someone-else"}]

    async def fake_name(self, userid: str) -> str:  # noqa: ANN001
        return "nobody"

    async def fake_discover(*args, **kwargs):  # noqa: ANN002, ANN003
        return 0

    monkeypatch.setattr(wecom_mcp, "list_sessions", fake_list)
    monkeypatch.setattr(WeComAdapter, "_member_name", fake_name)
    monkeypatch.setattr(
        "backend.app.services.wecom_mcp_members.discover_members", fake_discover
    )
    with pytest.raises(PlatformError) as exc:
        await adapter._mcp_chat_id("TestUserB")
    assert exc.value.code == "wecom_mcp_chat_not_found"
    # The error must tell the operator what to do, not just fail.
    assert "7 天" in exc.value.message or "群" in exc.value.message


@pytest.mark.asyncio
async def test_reply_to_an_mcp_message_goes_back_through_mcp_as_the_member(monkeypatch):
    """An MCP-sourced conversation must be answered as the member, not the app.

    The message row keeps the opaque session id in ``raw.mcp_chat_id``; replying
    through it avoids a directory round-trip and stays on the personal channel.
    """
    from backend.app.platform.base import MessageRef

    settings = _settings(wecom_mcp_api_key="KEY")
    adapter = WeComAdapter(settings)
    calls: list[tuple[str, str]] = []

    async def fake_mcp(handle: str, text: str):
        calls.append((handle, text))
        from backend.app.platform.base import SendResult

        return SendResult(platform_msg_id="", raw={"channel": "wecom_mcp"})

    monkeypatch.setattr(adapter, "_mcp_send", fake_mcp)
    ref = MessageRef(
        id="m1",
        platform="wecom",
        platform_msg_id="mcp-abc",
        chat_id="TestUserB",
        chat_type="direct",
        sender_platform_id="TestUserB",
        sender_name="测试壬",
        source_raw={"source": "wecom_mcp", "mcp_chat_id": "woswjTestAAOWW"},
    )
    result = await adapter.reply_text(_account(), ref, "回复内容")
    assert calls == [("woswjTestAAOWW", "回复内容")]
    assert result.raw["channel"] == "wecom_mcp"


@pytest.mark.asyncio
async def test_reply_falls_back_to_aibot_when_mcp_fails(monkeypatch):
    from backend.app.platform.base import MessageRef

    settings = _settings(wecom_mcp_api_key="KEY", wecom_aibot_only=True)
    adapter = WeComAdapter(settings)

    async def failing_mcp(handle: str, text: str):
        raise PlatformError("mcp down", code="wecom_mcp_850001")

    monkeypatch.setattr(adapter, "_mcp_send", failing_mcp)
    ref = MessageRef(
        id="m1",
        platform="wecom",
        platform_msg_id="mcp-abc",
        chat_id="TestUserB",
        chat_type="direct",
        sender_platform_id="TestUserB",
        sender_name="测试壬",
        source_raw={"source": "wecom_mcp", "mcp_chat_id": "woswjTestAAOWW"},
    )
    # No aibot channel bound: the aibot branch raises its own error, which is
    # the honest outcome (the message was not delivered).
    with pytest.raises(PlatformError):
        await adapter.reply_text(_account(), ref, "回复内容")
