"""Conversation titles (P2-2): WeCom group names and readable fallbacks.

Facts established from the read-only DB / MCP probe:

* WeCom MCP group sessions expose ``{chat_id, chat_name, chat_type}``; the
  mirrored message stores ``conversation_title`` from ``chat_name``.
* ``未命名企业`` is a real group name on the WeCom side (the walkthrough doc
  records it as "企微侧真实群名，不是 bug"), so it must NOT be discarded —
  but shown alone it is indistinguishable from a failed lookup. The title
  appends the conversation id tail so groups can be told apart.
* Older/aibot payloads carry no title at all; the group then falls back to an
  explicit readable label with the id tail, never to an opaque id or a
  placeholder-looking string.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import select

from backend.app.api.conversations import _chat_title, _raw_chat_title
from backend.app.models import Message, User
from backend.app.platform.base import AccountContext


class _Adapter:
    """WeCom-like adapter: no ``get_chat_name`` method at all."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_account(self, *_args, **_kwargs):  # pragma: no cover - must not run
        self.calls += 1
        raise AssertionError("WeCom title lookup must not hit the network")


class _Adapters:
    def __init__(self) -> None:
        self.adapters = {"wecom": _Adapter()}

    def get(self, platform: str):
        self.adapters[platform].calls += 1
        return self.adapters[platform]


class _Settings:
    pass


def test_raw_chat_title_accepts_mirror_fields():
    assert _raw_chat_title(json.dumps({"conversation_title": "项目群"})) == "项目群"
    assert _raw_chat_title(json.dumps({"chat_name": "未命名企业"})) == "未命名企业"
    assert _raw_chat_title(json.dumps({"conversationName": "客户群"})) == "客户群"
    # Nested or non-string values are not titles.
    assert _raw_chat_title(json.dumps({"sender": {"chat_name": "张三"}})) == ""
    assert _raw_chat_title(json.dumps({"conversation_title": 123})) == ""
    assert _raw_chat_title(None) == ""
    assert _raw_chat_title("not json") == ""
    assert _raw_chat_title("[]") == ""


async def test_real_group_name_kept_verbatim():
    latest = Message(
        owner_id="u1",
        platform="wecom",
        direction="inbound",
        platform_chat_id="woswjTestAAOWWf2QSX2wXGwb-UkyZO_w",
        chat_type="group",
        raw_json=json.dumps({"conversation_title": "项目群"}),
    )
    title = await _chat_title(
        None, _Settings(), _Adapters(), "u1", "wecom",
        "woswjTestAAOWWf2QSX2wXGwb-UkyZO_w", "group", latest, latest,
    )
    assert title == "项目群"


async def test_placeholder_group_name_gets_id_tail_but_keeps_real_name():
    chat_id = "wrswjTestAAqbZ_tFrsNi5RS8ORRgMsDA"
    latest = Message(
        owner_id="u1",
        platform="wecom",
        direction="inbound",
        platform_chat_id=chat_id,
        chat_type="group",
        raw_json=json.dumps({"conversation_title": "未命名企业"}),
    )
    title = await _chat_title(
        None, _Settings(), _Adapters(), "u1", "wecom", chat_id, "group", latest, latest
    )
    assert title == "未命名企业（尾号 RgMsDA）"
    assert title.startswith("未命名企业")


async def test_wecom_group_without_title_has_readable_fallback_and_no_network():
    chat_id = "wrswjTestAAqbZ_tFrsNi5RS8ORRgMsDA"
    adapters = _Adapters()
    latest = Message(
        owner_id="u1",
        platform="wecom",
        direction="inbound",
        platform_chat_id=chat_id,
        chat_type="group",
        raw_json=None,
    )
    title = await _chat_title(
        None, _Settings(), adapters, "u1", "wecom", chat_id, "group", latest, latest
    )
    assert title == "企业微信群（尾号 RgMsDA）"
    assert "未命名企业" not in title
    # No network / adapter call was needed for the fallback.
    assert adapters.adapters["wecom"].calls == 0


async def test_group_title_found_on_earlier_row_when_latest_is_outbound():
    chat_id = "wrswjTestAAqbZ_tFrsNi5RS8ORRgMsDA"
    inbound = Message(
        owner_id="u1",
        platform="wecom",
        direction="inbound",
        platform_chat_id=chat_id,
        chat_type="group",
        raw_json=json.dumps({"conversation_title": "项目群"}),
        created_at=datetime.now(UTC),
    )
    outbound = Message(
        owner_id="u1",
        platform="wecom",
        direction="outbound",
        platform_chat_id=chat_id,
        chat_type="group",
        raw_json='{"channel": "wecom_mcp"}',
        created_at=datetime.now(UTC),
    )
    title = await _chat_title(
        None, _Settings(), _Adapters(), "u1", "wecom", chat_id, "group",
        outbound, inbound, rows=[outbound, inbound],
    )
    assert title == "项目群"


async def test_dingtalk_group_with_placeholder_name_gets_tail():
    chat_id = "cidnIdbr4AUxA63Zwl5GVtefw=="
    latest = Message(
        owner_id="u1",
        platform="dingtalk",
        direction="inbound",
        platform_chat_id=chat_id,
        chat_type="group",
        raw_json=json.dumps({"conversation_title": "未命名企业"}),
    )
    title = await _chat_title(
        None, _Settings(), _Adapters(), "u1", "dingtalk", chat_id, "group", latest, latest
    )
    assert title == "未命名企业（尾号 tefw==）"


async def test_direct_title_behaviour_unchanged():
    sender = Message(
        owner_id="u1",
        platform="wecom",
        direction="inbound",
        platform_chat_id="gu.nan",
        chat_type="direct",
        sender_name="顾南",
        raw_json=None,
    )
    title = await _chat_title(
        None, _Settings(), _Adapters(), "u1", "wecom", "gu.nan", "direct", sender, sender
    )
    assert title == "顾南"


# --- API level: title changes only, platform_chat_id / grouping intact -----


async def test_conversations_api_titles_and_grouping_keys_unchanged(
    auth_client, app
):
    async with app.state.db.session() as session:
        owner = await session.scalar(
            select(User).where(User.email == "demo@relay.local")
        )
        assert owner is not None
        now = datetime.now(UTC)
        group_id = "wrswjTestAAqbZ_tFrsNi5RS8ORRgMsDA"
        session.add_all(
            [
                Message(
                    owner_id=owner.id,
                    platform="wecom",
                    direction="inbound",
                    platform_msg_id="title-grp-1",
                    platform_chat_id=group_id,
                    chat_type="group",
                    sender_platform_id="TestUserB",
                    sender_name="测试壬",
                    text="收到",
                    raw_json=json.dumps(
                        {"conversation_title": "未命名企业", "source": "wecom_mcp"}
                    ),
                    created_at=now,
                ),
                Message(
                    owner_id=owner.id,
                    platform="wecom",
                    direction="inbound",
                    platform_msg_id="title-grp-2",
                    platform_chat_id="wr_other_group",
                    chat_type="group",
                    sender_platform_id="TestUserB",
                    sender_name="测试壬",
                    text="hi",
                    raw_json=None,
                    created_at=now,
                ),
            ]
        )
        await session.commit()

    response = await auth_client.get("/api/conversations")
    assert response.status_code == 200
    items = response.json()["items"]
    by_chat = {item["platform_chat_id"]: item for item in items}
    assert group_id in by_chat
    assert "wr_other_group" in by_chat

    named = by_chat[group_id]
    assert named["title"] == "未命名企业（尾号 RgMsDA）"
    assert named["platform"] == "wecom"
    assert named["chat_type"] == "group"
    # Grouping key semantics untouched: id is still the base64url of
    # "wecom:<chat_id>" and platform_chat_id is the original chat id.
    import base64

    expected_id = (
        base64.urlsafe_b64encode(f"wecom:{group_id}".encode()).decode().rstrip("=")
    )
    assert named["id"] == expected_id
    # Hidden flag / grouping fields still present as before.
    assert named["hidden"] is False

    fallback = by_chat["wr_other_group"]
    assert fallback["title"] == "企业微信群（尾号 _group）"
    assert "未命名企业" not in fallback["title"]
