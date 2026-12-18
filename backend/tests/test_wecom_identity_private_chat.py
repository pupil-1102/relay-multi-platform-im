"""Private-chat identity over the official WeCom MCP 「消息」 capability.

Root cause fixed here (verified live 2026-12-18): a single chat's MCP
``chat_id`` is the member's **opaque MCP userid** (``woswjTestAA…``), not the
directory userid (``TestUserA`` / ``17605f…`` — those get 40073). And
``message_aibot_sessions_list`` only lists the bot's own recent conversations,
so a private chat between the operator and a colleague is NOT there. The old
code resolved handles by session-list display name only, failed for everyone
but 测试壬, and then silently fell back to the application identity
(``wecom_app``) — the recipient saw 「多IM集成」 instead of the operator, and
their reply was never polled.

These tests pin the three pieces of the fix:

  * member directory: display name <-> opaque userid (never plain userid ->
    opaque; for some members the two differ);
  * adapter: resolve via the directory (+ one throttled group discovery) and
    fail loudly instead of downgrading to the application identity;
  * mirror: poll groups + known members' single chats, not only the bot's
    session list, and key them by the peer's directory userid.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import Direction, Message, PlatformAccount, User
from backend.app.platform.base import AccountContext, PlatformError
from backend.app.platform.wecom import WeComAdapter
from backend.app.services import wecom_mcp
from backend.app.services.wecom_mcp_members import (
    McpMemberDirectory,
    discover_members,
    looks_like_mcp_chat_id,
    mcp_time,
    shared_directory,
)
from backend.app.services.wecom_mcp_mirror import WeComMcpMirror

SELF_OPAQUE = "woswjTestAAcL-7D4sGgPo_igiObks3Xg"  # 测试甲 (authorised member)
CC_OPAQUE = "woswjTestAAOWWf2QSX2wXGwb-UkyZO_w"  # 测试壬
SHARK_OPAQUE = "woswjTestAARcgzpcDUokdER-qXLrbH1A"  # 测试庚
SHARK_USERID = "9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d"  # 测试庚 directory userid
ZHIKU_OPAQUE = "woswjTestAAzP22oEd7-HLlXh5ptrQmVg"  # 测试丁
GROUP_ID = "wrswjTestAAqbZ_tFrsNi5RS8ORRgMsDA"


def _settings(**overrides) -> Settings:
    values = dict(
        _env_file=None,
        wecom_corp_id="wwcorp",
        wecom_secret="secret",
        wecom_agent_id="1000002",
        wecom_mcp_api_key="KEY",
    )
    values.update(overrides)
    return Settings(**values)


def _account() -> AccountContext:
    return AccountContext(platform="wecom", user_id="u1", platform_user_id="TestUserA")


@pytest.fixture(autouse=True)
def _clean_directory():
    """The member directory is process-wide; no test may leak pairs into another."""
    shared_directory().reset()
    yield
    shared_directory().reset()


# ---------------------------------------------------------------------------
# Opaque id shape vs directory userid
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value",
    [SELF_OPAQUE, CC_OPAQUE, SHARK_OPAQUE, GROUP_ID],
)
def test_opaque_ids_are_recognised(value):
    assert looks_like_mcp_chat_id(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "TestUserA",
        "TestUserB",
        "TestUserC",
        "testee",
        SHARK_USERID,  # 32 lowercase hex chars: a directory userid, NOT opaque
        "d41d8cd98f00b204e9800998ecf8427e",
        "",
    ],
)
def test_directory_userids_are_not_opaque_ids(value):
    """A directory userid must never be passed to MCP as a chat_id (40073)."""
    assert looks_like_mcp_chat_id(value) is False


def test_shark_directory_userid_differs_from_opaque_id():
    """The two id spaces are unrelated for 测试庚 — the mapping key is the name."""
    assert SHARK_USERID != SHARK_OPAQUE
    assert looks_like_mcp_chat_id(SHARK_USERID) is False
    assert looks_like_mcp_chat_id(SHARK_OPAQUE) is True


# ---------------------------------------------------------------------------
# Member directory
# ---------------------------------------------------------------------------
def test_directory_maps_name_to_opaque_and_never_userid():
    d = McpMemberDirectory()
    assert d.remember_member(SHARK_OPAQUE, "测试庚") is True
    assert d.opaque_for_name("测试庚") == SHARK_OPAQUE
    assert d.name_for(SHARK_OPAQUE) == "测试庚"
    # A directory userid is NOT a key in this index.
    assert d.opaque_for_name(SHARK_USERID) == ""
    assert d.name_for(SHARK_USERID) == ""


def test_directory_is_ambiguous_for_duplicate_display_names():
    d = McpMemberDirectory()
    d.remember_member("opaque-a", "同名")
    d.remember_member("opaque-b", "同名")
    assert d.opaque_for_name("同名") == ""
    assert d.is_ambiguous_name("同名") is True
    d.remember_member("opaque-a", "另一个名字")
    assert d.opaque_for_name("同名") == "opaque-b"
    assert d.is_ambiguous_name("同名") is False


def test_directory_keeps_groups_out_of_single_chat_targets():
    d = McpMemberDirectory()
    d.remember_chat(GROUP_ID, "群聊测试", "group")
    assert GROUP_ID in d.group_chat_ids
    assert GROUP_ID not in d.single_chat_ids
    assert d.name_for(GROUP_ID) == ""  # a group id is not a member identity


def test_directory_single_chat_id_is_a_member_pair():
    d = McpMemberDirectory()
    d.remember_chat(SHARK_OPAQUE, "测试庚", "single")
    assert d.single_chat_ids == {SHARK_OPAQUE}
    assert d.opaque_for_name("测试庚") == SHARK_OPAQUE


@pytest.mark.asyncio
async def test_discover_members_learns_pairs_from_group_messages(monkeypatch):
    """Group messages are the only source for members who never DM'd the bot."""
    settings = _settings()
    d = McpMemberDirectory()
    calls: list[tuple[str, dict]] = []

    async def fake_call_tool(_settings, name, arguments=None):  # noqa: ANN001
        calls.append((name, dict(arguments or {})))
        if name == "chat_groups_list":
            return {
                "chats": [{"chat_id": GROUP_ID, "chat_name": "群聊测试"}],
                "has_more": False,
            }
        raise AssertionError(f"unexpected tool {name}")

    async def fake_list_messages(_settings, *, chat_id, begin, end, cursor=None):  # noqa: ANN001
        calls.append(("chat_messages_list", {"chat_id": chat_id, "begin": begin, "end": end}))
        return {
            "messages": [
                {"userid": SELF_OPAQUE, "user_name": "测试甲", "text": {"content": "hi"}},
                {"userid": SHARK_OPAQUE, "user_name": "测试庚", "text": {"content": "1"}},
                {"userid": ZHIKU_OPAQUE, "user_name": "测试丁", "text": {"content": "1"}},
            ],
            "has_more": False,
        }

    monkeypatch.setattr(wecom_mcp, "call_tool", fake_call_tool)
    monkeypatch.setattr(wecom_mcp, "list_messages", fake_list_messages)

    now = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    learned = await discover_members(settings, d, now=now)
    assert learned == 3
    assert d.opaque_for_name("测试庚") == SHARK_OPAQUE
    assert d.opaque_for_name("测试丁") == ZHIKU_OPAQUE
    assert d.opaque_for_name("测试甲") == SELF_OPAQUE

    group_call = next(arg for name, arg in calls if name == "chat_groups_list")
    # The window must stay strictly inside MCP's 7-day limit (850016).
    begin = datetime.strptime(group_call["begin_time"], "%Y-%m-%d %H:%M:%S")
    end = datetime.strptime(group_call["end_time"], "%Y-%m-%d %H:%M:%S")
    assert end - begin <= timedelta(days=6)
    assert end - begin >= timedelta(days=5)
    assert group_call["end_time"] == mcp_time(now)


@pytest.mark.asyncio
async def test_discover_members_tolerates_one_unreadable_group(monkeypatch):
    settings = _settings()
    d = McpMemberDirectory()

    async def fake_call_tool(_settings, name, arguments=None):  # noqa: ANN001
        return {
            "chats": [
                {"chat_id": "g-bad", "chat_name": "坏群"},
                {"chat_id": "g-good", "chat_name": "好群"},
            ],
            "has_more": False,
        }

    async def fake_list_messages(_settings, *, chat_id, begin, end, cursor=None):  # noqa: ANN001
        if chat_id == "g-bad":
            raise PlatformError("no access", code="wecom_mcp_850002")
        return {
            "messages": [{"userid": SHARK_OPAQUE, "user_name": "测试庚"}],
            "has_more": False,
        }

    monkeypatch.setattr(wecom_mcp, "call_tool", fake_call_tool)
    monkeypatch.setattr(wecom_mcp, "list_messages", fake_list_messages)
    learned = await discover_members(settings, d)
    assert learned == 1
    assert d.opaque_for_name("测试庚") == SHARK_OPAQUE


# ---------------------------------------------------------------------------
# Adapter: resolution + no silent application-identity downgrade
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_adapter_resolves_group_discovered_member_without_session(monkeypatch):
    """测试庚-like member: not in the bot session list, found via group messages."""
    adapter = WeComAdapter(_settings())
    adapter._mcp_discovery_at = -1e9  # allow discovery immediately

    async def fake_list_sessions(_settings):  # noqa: ANN001
        return [
            {"chat_id": CC_OPAQUE, "chat_name": "测试壬", "chat_type": "single"},
            {"chat_id": SELF_OPAQUE, "chat_name": "测试甲", "chat_type": "single"},
        ]

    async def fake_member_name(self, userid: str) -> str:  # noqa: ANN001
        return {"9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d": "测试庚"}.get(userid, "")

    async def fake_discover(_settings, directory, **kwargs):  # noqa: ANN001
        directory.remember_member(SHARK_OPAQUE, "测试庚")
        directory.remember_chat(GROUP_ID, "群聊测试", "group")
        return 1

    monkeypatch.setattr(wecom_mcp, "list_sessions", fake_list_sessions)
    monkeypatch.setattr(WeComAdapter, "_member_name", fake_member_name)
    monkeypatch.setattr(
        "backend.app.services.wecom_mcp_members.discover_members", fake_discover
    )

    resolved = await adapter._mcp_chat_id(SHARK_USERID)
    assert resolved == SHARK_OPAQUE
    # Cached: a second send must not redo the round-trips.
    assert await adapter._mcp_chat_id(SHARK_USERID) == SHARK_OPAQUE


@pytest.mark.asyncio
async def test_adapter_accepts_an_opaque_id_directly(monkeypatch):
    adapter = WeComAdapter(_settings())

    async def fail_list_sessions(_settings):  # noqa: ANN001
        raise AssertionError("no MCP call needed for an opaque id")

    monkeypatch.setattr(wecom_mcp, "list_sessions", fail_list_sessions)
    assert await adapter._mcp_chat_id(SHARK_OPAQUE) == SHARK_OPAQUE


@pytest.mark.asyncio
async def test_mcp_failure_with_aibot_bound_does_not_downgrade_to_app_identity(monkeypatch):
    """The regression: MCP unresolved + aibot connected used to send as 应用.

    The recipient saw 「多IM集成」 instead of the operator. With the MCP
    configured (and not aibot-only) an unresolved member must fail loudly, and
    /message/send must never be called.
    """
    settings = _settings(wecom_aibot_only=False)
    adapter = WeComAdapter(settings)

    async def failing_mcp(handle: str, text: str):
        raise PlatformError("no chat id", code="wecom_mcp_chat_not_found")

    class _Aibot:
        async def send_to_chat(self, chat_id: str, text: str) -> None:
            raise AssertionError("aibot must not be used when MCP is the channel")

    async def no_token(self):  # noqa: ANN001
        raise AssertionError("application message/send must never be reached")

    monkeypatch.setattr(adapter, "_mcp_send", failing_mcp)
    monkeypatch.setattr(WeComAdapter, "_access_token", no_token)
    adapter.bind_aibot(_Aibot())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text(_account(), SHARK_USERID, "hi")
    assert exc.value.code == "wecom_mcp_chat_not_found"


@pytest.mark.asyncio
async def test_aibot_only_still_falls_back_to_the_robot(monkeypatch):
    """aibot-only deployments keep the old behaviour (robot identity is the channel)."""
    settings = _settings(wecom_aibot_only=True)
    adapter = WeComAdapter(settings)
    sent: list[str] = []

    class _Aibot:
        async def send_to_chat(self, chat_id: str, text: str) -> None:
            sent.append(chat_id)

    async def failing_mcp(handle: str, text: str):
        raise PlatformError("mcp down", code="wecom_mcp_850001")

    monkeypatch.setattr(adapter, "_mcp_send", failing_mcp)
    adapter.bind_aibot(_Aibot())
    result = await adapter.send_text(_account(), SHARK_USERID, "hi")
    assert sent == [SHARK_USERID]
    assert result.raw["channel"] == "aibot"


@pytest.mark.asyncio
async def test_unconfigured_mcp_keeps_the_old_application_path():
    """No WECOM_MCP_API_KEY → the application API is still the configured channel."""
    settings = _settings(wecom_mcp_api_key="")
    adapter = WeComAdapter(settings)
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
            return_value=httpx.Response(
                200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200}
            )
        )
        mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "msgid": "m1"})
        )
        result = await adapter.send_text(_account(), "someuser", "hi")
    assert result.raw["channel"] == "wecom_app"


@pytest.mark.asyncio
async def test_directory_name_lookup_uses_fetch_child():
    """testee lives in department 2; without fetch_child the name lookup misses."""
    adapter = WeComAdapter(_settings())
    requested: list[dict] = []

    async def fake_access_token(self):  # noqa: ANN001
        return "tok"

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    async def fake_get(self, url, params=None, **kwargs):  # noqa: ANN001
        requested.append(dict(params or {}))
        if url.endswith("/user/list"):
            return _Resp(
                {
                    "errcode": 0,
                    "userlist": [
                        {"userid": "TestUserC", "name": "测试丁"},
                        {"userid": "testee", "name": "testee"},
                    ],
                }
            )
        return _Resp({"errcode": 0, "name": ""})

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(WeComAdapter, "_access_token", fake_access_token)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    try:
        assert await adapter.member_userid_by_name("testee") == "testee"
        assert requested and requested[0].get("fetch_child") in (1, "1")
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# Mirror: poll groups + known members' single chats
# ---------------------------------------------------------------------------
def _mirror(tmp_path: Path, **overrides) -> WeComMcpMirror:
    settings = _settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'mirror.db').as_posix()}",
        data_dir=tmp_path,
        file_dir=tmp_path / "files",
        **overrides,
    )
    return WeComMcpMirror(settings, db=None, adapters=None, bus=None)  # type: ignore[arg-type]


class _FakeScalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeDB:
    """Just enough of Database for _load_known_members / _ingest_one."""

    def __init__(self, rows, sink: list | None = None):
        self._rows = rows
        self.sink = sink or []

    def session(self):
        outer = self

        class _Ctx:
            async def __aenter__(self):
                return _Session(outer)

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


class _Session:
    def __init__(self, outer: _FakeDB):
        self.outer = outer

    async def execute(self, _stmt):
        class _Result:
            def __init__(self, rows):
                self._rows = rows

            def all(self):
                return self._rows

        return _Result(self.outer._rows)

    def add(self, obj):
        self.outer.sink.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        pass

    async def scalar(self, _stmt):
        return None


@pytest.mark.asyncio
async def test_load_known_members_rebuilds_directory_from_rows(tmp_path):
    """A restart must not forget which opaque id belongs to which member."""
    mirror = _mirror(tmp_path)
    rows = [
        # single chat recorded under the member userid (测试庚), inbound group row
        (
            SHARK_USERID,
            "direct",
            json.dumps(
                {
                    "mcp_chat_id": SHARK_OPAQUE,
                    "source": "wecom_mcp",
                    "userid": SHARK_OPAQUE,
                    "user_name": "测试庚",
                    "conversation_title": "测试庚",
                }
            ),
        ),
        # group row keyed by the opaque group id
        (
            GROUP_ID,
            "group",
            json.dumps(
                {
                    "mcp_chat_id": GROUP_ID,
                    "source": "wecom_mcp",
                    "userid": SELF_OPAQUE,
                    "user_name": "测试甲",
                    "conversation_title": "群聊测试",
                }
            ),
        ),
    ]
    mirror.db = _FakeDB(rows)  # type: ignore[assignment]
    await mirror._load_known_members()

    d = shared_directory()
    assert d.opaque_for_name("测试庚") == SHARK_OPAQUE
    assert d.opaque_for_name("测试甲") == SELF_OPAQUE
    assert GROUP_ID in d.group_chat_ids
    assert GROUP_ID not in d.single_chat_ids
    assert SHARK_OPAQUE in d.single_chat_ids
    assert mirror._chat_types[GROUP_ID] == "group"
    assert mirror._chat_types[SHARK_OPAQUE] == "direct"
    assert mirror._chat_names[SHARK_OPAQUE] == "测试庚"


@pytest.mark.asyncio
async def test_chat_key_for_a_group_discovered_single_chat_uses_directory_userid(tmp_path, monkeypatch):
    mirror = _mirror(tmp_path)
    mirror._self_id = SELF_OPAQUE
    shared_directory().remember_member(SHARK_OPAQUE, "测试庚")

    async def fake_userid(name: str) -> str:
        return { "测试庚": SHARK_USERID }.get(name, "")

    monkeypatch.setattr(mirror, "_userid_for_name", fake_userid)
    # Messages send into SHARK_USERID; inbound must land in the same conversation.
    assert await mirror._chat_key(SHARK_OPAQUE) == SHARK_USERID


@pytest.mark.asyncio
async def test_poll_once_polls_known_member_single_chat_not_in_sessions(tmp_path, monkeypatch):
    """The receive half of the bug: 测试庚's reply was never polled."""
    mirror = _mirror(tmp_path)
    mirror._owner_id = "owner-1"
    mirror._self_id = SELF_OPAQUE
    mirror._running = True
    shared_directory().remember_member(SELF_OPAQUE, "测试甲")
    shared_directory().remember_member(CC_OPAQUE, "测试壬")
    shared_directory().remember_member(SHARK_OPAQUE, "测试庚")

    polled: list[str] = []

    async def fake_list_sessions(_settings):  # noqa: ANN001
        return [
            {"chat_id": CC_OPAQUE, "chat_name": "测试壬", "chat_type": "single"},
            {"chat_id": SELF_OPAQUE, "chat_name": "测试甲", "chat_type": "single"},
        ]

    async def fake_groups(_settings, name, arguments=None):  # noqa: ANN001
        if name == "chat_groups_list":
            return {"chats": [{"chat_id": GROUP_ID, "chat_name": "群聊测试"}], "has_more": False}
        raise AssertionError(f"unexpected tool {name}")

    async def fake_list_messages(_settings, *, chat_id, begin, end, cursor=None):  # noqa: ANN001
        polled.append(chat_id)
        if chat_id == SHARK_OPAQUE:
            return {
                "messages": [
                    {
                        "userid": SHARK_OPAQUE,
                        "user_name": "测试庚",
                        "send_time": "2026-12-18 17:54:15",
                        "msg_type": "text",
                        "text": {"content": "这是啥意思"},
                    }
                ],
                "has_more": False,
            }
        return {"messages": [], "has_more": False}

    monkeypatch.setattr(wecom_mcp, "list_sessions", fake_list_sessions)
    monkeypatch.setattr(wecom_mcp, "call_tool", fake_groups)
    monkeypatch.setattr(wecom_mcp, "list_messages", fake_list_messages)

    ingested: list[dict] = []

    async def fake_ingest(_session_id, raw):  # noqa: ANN001
        ingested.append(raw)

    monkeypatch.setattr(mirror, "_ingest_one", fake_ingest)

    await mirror._poll_once()

    assert SHARK_OPAQUE in polled, "known member single chat must be polled"
    assert GROUP_ID in polled, "groups must be polled to discover members"
    assert CC_OPAQUE in polled, "bot sessions must still be polled"
    assert any(m.get("userid") == SHARK_OPAQUE for m in ingested)


@pytest.mark.asyncio
async def test_second_poll_uses_incremental_window_and_cadence(tmp_path, monkeypatch):
    """A single chat is not re-polled on every 10s tick, and after the first
    read it only asks for the overlap window (not another 6-day backfill)."""
    mirror = _mirror(tmp_path)
    mirror._owner_id = "owner-1"
    mirror._self_id = SELF_OPAQUE
    mirror._running = True
    shared_directory().remember_member(SHARK_OPAQUE, "测试庚")

    windows: list[tuple[str, str]] = []

    async def fake_list_sessions(_settings):  # noqa: ANN001
        return []

    async def fake_call_tool(_settings, name, arguments=None):  # noqa: ANN001
        return {"chats": [], "has_more": False}

    async def fake_list_messages(_settings, *, chat_id, begin, end, cursor=None):  # noqa: ANN001
        windows.append((begin, end))
        return {"messages": [], "has_more": False}

    async def fake_ingest(_session_id, _raw):  # noqa: ANN001
        return None

    monkeypatch.setattr(wecom_mcp, "list_sessions", fake_list_sessions)
    monkeypatch.setattr(wecom_mcp, "call_tool", fake_call_tool)
    monkeypatch.setattr(wecom_mcp, "list_messages", fake_list_messages)
    monkeypatch.setattr(mirror, "_ingest_one", fake_ingest)

    await mirror._poll_once()
    assert len(windows) == 1
    first_begin = datetime.strptime(windows[0][0], "%Y-%m-%d %H:%M:%S")
    first_end = datetime.strptime(windows[0][1], "%Y-%m-%d %H:%M:%S")
    assert first_end - first_begin >= timedelta(days=5, hours=23)

    # Immediate second tick: within SINGLE_CHAT_POLL_SECONDS, not polled again.
    await mirror._poll_once()
    assert len(windows) == 1

    # After the cadence window: only the overlap tail is re-read.
    mirror._chat_last_sync[SHARK_OPAQUE] = datetime.now(UTC) - timedelta(seconds=60)
    await mirror._poll_once()
    assert len(windows) == 2
    second_begin = datetime.strptime(windows[1][0], "%Y-%m-%d %H:%M:%S")
    second_end = datetime.strptime(windows[1][1], "%Y-%m-%d %H:%M:%S")
    assert second_end - second_begin <= timedelta(minutes=5)


# ---------------------------------------------------------------------------
# Application callback ingest (fallback for application-identity replies)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_callback_ingest_creates_inbound_row_for_application_chat(tmp_path):
    """A reply to an application-identity message used to be acked and lost."""
    from backend.app.api.wecom import ingest_callback_message
    from backend.app.services.events import EventBus

    settings = _settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'cb.db').as_posix()}",
        data_dir=tmp_path,
        file_dir=tmp_path / "files",
    )
    db = Database(settings)
    await db.init()
    try:
        async with db.session() as session:
            owner = User(display_name="管理员")
            session.add(owner)
            await session.commit()
            owner_id = owner.id

        inner = {
            "ToUserName": "wwcorp",
            "FromUserName": "TestUserC",
            "CreateTime": "1797580000",
            "MsgType": "text",
            "Content": "收到",
            "MsgId": "1234567890123456",
            "AgentID": "1000002",
        }
        async with db.session() as session:
            row = await ingest_callback_message(
                session,
                settings=settings,
                adapters=None,
                bus=EventBus(),
                owner_id=owner_id,
                inner=inner,
            )
        assert row is not None
        assert row.direction == "inbound"
        assert row.platform == "wecom"
        assert row.platform_chat_id == "TestUserC"  # direct chat keyed by the sender
        assert row.sender_platform_id == "TestUserC"
        assert row.text == "收到"
        assert row.platform_msg_id == "wecom_app_1234567890123456"

        # A repeat push is idempotent (same deterministic id).
        async with db.session() as session:
            again = await ingest_callback_message(
                session,
                settings=settings,
                adapters=None,
                bus=EventBus(),
                owner_id=owner_id,
                inner=inner,
            )
            assert again is not None
            rows = (
                await session.scalars(
                    select(Message).where(Message.platform_msg_id == "wecom_app_1234567890123456")
                )
            ).all()
            assert len(rows) == 1

        # Events (menu clicks, subscribe) are not messages.
        async with db.session() as session:
            event_row = await ingest_callback_message(
                session,
                settings=settings,
                adapters=None,
                bus=EventBus(),
                owner_id=owner_id,
                inner={"MsgType": "event", "Event": "click", "FromUserName": "TestUserC"},
            )
            assert event_row is None
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_callback_ingest_group_push_uses_chat_id(tmp_path):
    from backend.app.api.wecom import ingest_callback_message
    from backend.app.services.events import EventBus

    settings = _settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'cb2.db').as_posix()}",
        data_dir=tmp_path,
        file_dir=tmp_path / "files",
    )
    db = Database(settings)
    await db.init()
    try:
        async with db.session() as session:
            owner = User(display_name="管理员")
            session.add(owner)
            await session.commit()
            owner_id = owner.id
        inner = {
            "FromUserName": "woswjTestAARcgzpcDUokdER-qXLrbH1A",
            "CreateTime": "1797580001",
            "MsgType": "text",
            "Content": "群里回复",
            "MsgId": "grp-1",
            "ChatId": GROUP_ID,
        }
        async with db.session() as session:
            row = await ingest_callback_message(
                session,
                settings=settings,
                adapters=None,
                bus=EventBus(),
                owner_id=owner_id,
                inner=inner,
            )
        assert row is not None
        assert row.chat_type == "group"
        assert row.platform_chat_id == GROUP_ID
        assert row.sender_name == "woswjTestAARcgzpcDUokdER-qXLrbH1A"  # falls back to sender id
    finally:
        await db.dispose()
