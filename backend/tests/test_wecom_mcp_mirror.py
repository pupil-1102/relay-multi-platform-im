"""WeCom MCP receive mirror (``chat_messages_list``) — the inbound half.

The property that makes this safe to run: the MCP list has no msgid, so an
identical message is re-read on every poll. Dedupe therefore depends on a
deterministic id, on not merging the personal chat with the aibot chat, and on
not re-ingesting a message Relay itself just sent.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from backend.app.config import Settings
from backend.app.services import wecom_mcp
from backend.app.services.wecom_mcp_mirror import WeComMcpMirror, _mcp_time


def _mirror() -> WeComMcpMirror:
    settings = Settings(_env_file=None, wecom_mcp_api_key="KEY")
    return WeComMcpMirror(settings, db=None, adapters=None, bus=None)  # type: ignore[arg-type]


def test_mcp_time_renders_beijing_not_utc():
    """A UTC instant must be shown as Beijing wall-clock time to MCP."""
    instant = datetime(2026, 12, 15, 13, 30, 0, tzinfo=UTC)
    assert _mcp_time(instant) == "2026-12-15 21:30:00"


def test_mcp_time_handles_the_day_boundary():
    instant = datetime(2026, 12, 15, 18, 0, 0, tzinfo=UTC)
    assert _mcp_time(instant) == "2026-12-16 02:00:00"


def test_parse_time_converts_beijing_to_utc():
    parsed = WeComMcpMirror._parse_time("2026-12-15 21:26:27")
    assert parsed == datetime(2026, 12, 15, 13, 26, 27, tzinfo=UTC)


def test_parse_time_accepts_empty_and_garbage():
    assert WeComMcpMirror._parse_time("") is None
    assert WeComMcpMirror._parse_time("not a time") is None


def test_stable_id_is_deterministic():
    m = _mirror()
    raw = {"userid": "woswjTest", "send_time": "2026-12-15 21:26:27",
           "msg_type": "text"}
    first = m._stable_id("woswjTestAAOWW", raw, "你好")
    second = m._stable_id("woswjTestAAOWW", raw, "你好")
    assert first == second
    assert first.startswith("mcp-")


def test_stable_id_differs_across_conversations():
    """The same text in two chats must not collapse into one row."""
    m = _mirror()
    raw = {"userid": "u", "send_time": "2026-12-15 21:26:27", "msg_type": "text"}
    a = m._stable_id("chat-a", raw, "你好")
    b = m._stable_id("chat-b", raw, "你好")
    assert a != b


def test_stable_id_differs_across_content():
    m = _mirror()
    raw = {"userid": "u", "send_time": "2026-12-15 21:26:27", "msg_type": "text"}
    a = m._stable_id("chat", raw, "你好")
    b = m._stable_id("chat", raw, "再见")
    assert a != b


@pytest.mark.asyncio
async def test_chat_key_for_single_is_the_member_userid(monkeypatch):
    """A 1:1 must land in the SAME conversation Relay sends into.

    Relay records sends under the member userid (``TestUserB``); if the mirror used
    the opaque MCP id, one chat would appear twice and the echo of Relay's own
    send would never dedupe.
    """
    m = _mirror()
    m._remember_sessions(
        [{"chat_id": "woswjTestAAOWW", "chat_name": "测试壬", "chat_type": "single"}]
    )

    async def fake_userid(name: str) -> str:
        return "TestUserB" if name == "测试壬" else ""

    monkeypatch.setattr(m, "_userid_for_name", fake_userid)
    assert await m._chat_key("woswjTestAAOWW") == "TestUserB"


@pytest.mark.asyncio
async def test_chat_key_for_group_stays_the_opaque_id():
    m = _mirror()
    m._remember_sessions(
        [{"chat_id": "wrswjTestAAqbZ", "chat_name": "项目群", "chat_type": "group"}]
    )
    assert await m._chat_key("wrswjTestAAqbZ") == "wrswjTestAAqbZ"


def test_remember_sessions_records_type_and_title():
    m = _mirror()
    m._remember_sessions(
        [
            {"chat_id": "g1", "chat_name": "项目群", "chat_type": "group"},
            {"chat_id": "s1", "chat_name": "测试壬", "chat_type": "single"},
        ]
    )
    assert m._chat_types == {"g1": "group", "s1": "direct"}
    assert m._chat_names == {"g1": "项目群", "s1": "测试壬"}


def test_identity_parsing_reads_the_authorised_member():
    notice = (
        "机器人身份：\n名字：relay平台\nID：aib1TestBotId-xxx\n"
        "授权真人用户身份：\n名字：测试甲  \nID：woswjTestAAcL-7D4sGgPo_igiObks3Xg\n"
        "CLI 调用一定由你的机器人身份代用户执行。"
    )
    userid, name = wecom_mcp._identity_from_notice(notice)
    assert userid == "woswjTestAAcL-7D4sGgPo_igiObks3Xg"
    assert name == "测试甲"


def test_identity_parsing_handles_absent_block():
    assert wecom_mcp._identity_from_notice("") == ("", "")
    assert wecom_mcp._identity_from_notice("no identity here") == ("", "")


@pytest.mark.asyncio
async def test_relay_echo_is_not_ingested_twice():
    """message_send returns no msgid, so Relay's own message looks new on poll."""
    from backend.app.models import Message

    m = _mirror()
    m._owner_id = "owner-1"

    class _FakeSession:
        def __init__(self, rows):
            self._rows = rows

        async def scalars(self, _query):
            class _Result:
                def __init__(self, rows):
                    self._rows = rows

                def all(self):
                    return self._rows

            return _Result(self._rows)

    now = datetime(2026, 12, 15, 13, 26, 27, tzinfo=UTC)
    sent = Message(
        owner_id="owner-1",
        platform="wecom",
        direction="outbound",
        text="你好",
        raw_json='{"channel": "wecom_mcp"}',
        created_at=now,
    )
    fake = _FakeSession([sent])
    dup = await m._relay_duplicate(fake, "woswjTestAAOWW", "你好", now)
    assert dup is True
    # A different text is not a duplicate.
    assert await m._relay_duplicate(fake, "woswjTestAAOWW", "再见", now) is False
    # A mirror row does not count as the send path's own row.
    sent.raw_json = '{"mirror": true}'
    assert await m._relay_duplicate(fake, "woswjTestAAOWW", "你好", now) is False
    # Outside the 5-minute window is not a duplicate.
    sent.raw_json = '{"channel": "wecom_mcp"}'
    later = now + timedelta(minutes=10)
    assert await m._relay_duplicate(fake, "woswjTestAAOWW", "你好", later) is False
