"""P2-1: outbound bubbles must say whether they went out as the operator or a bot.

The same conversation can carry several identities (WeCom MCP member / aibot /
app / personal bridge; Feishu user token / tenant app; DingTalk dws user /
robot). ``send.py`` now persists a small whitelisted channel marker from the
adapter's ``SendResult.raw`` into ``messages.raw_json`` and
``message_payload`` exposes ``channel`` (machine key) + ``sender_identity``
(display label). Legacy rows degrade to ``None`` rather than claiming an
identity they cannot prove, and no token/secret may ever be persisted.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import Direction, Message, PlatformAccount, User
from backend.app.platform.base import AccountContext, SendResult
from backend.app.platform.dingtalk import DingTalkAdapter
from backend.app.platform.feishu import FeishuAdapter
from backend.app.platform.registry import AdapterRegistry
from backend.app.platform.wecom import WeComAdapter
from backend.app.security import encrypt_secret
from backend.app.services.events import EventBus
from backend.app.services.payloads import CHANNEL_LABELS, message_payload
from backend.app.services.send import send_text
from backend.tests.fakes.wecom_bridge import BRIDGE_BASE, FakeWeComBridge

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"
FEISHU_BASE = "https://open.feishu.cn/open-apis"


def _root() -> Path:
    path = SCRATCH / f"outbound-identity-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _settings(root: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "database_url": f"sqlite+aiosqlite:///{(root / 'outbound.db').as_posix()}",
        "data_dir": root,
        "file_dir": root / "files",
        "frontend_dist": root / "dist",
        "demo_mode": False,
        "seed_demo": False,
        "enable_real_channels": False,
        "feishu_app_id": "cli_test",
        "feishu_app_secret": "secret",
        "dingtalk_client_id": "ding_test",
        "dingtalk_client_secret": "secret",
        "dingtalk_robot_code": "robot_test",
        "dingtalk_dws_command": "dws-test",
        "wecom_corp_id": "wwcorp",
        "wecom_secret": "secret",
        "wecom_agent_id": "1000002",
        "group_send_as_user": True,
        "dingtalk_user_reply_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


@asynccontextmanager
async def env(**overrides: Any):
    root = _root()
    settings = _settings(root, **overrides)
    db = Database(settings)
    await db.init()
    try:
        async with db.session() as session:
            owner = User(display_name="演示用户")
            session.add(owner)
            await session.flush()
            owner_id = owner.id
            session.add(
                PlatformAccount(
                    user_id=owner_id,
                    platform="wecom",
                    platform_user_id="owner_wx",
                    display_name="演示用户",
                )
            )
            session.add(
                PlatformAccount(
                    user_id=owner_id,
                    platform="feishu",
                    platform_user_id="ou_owner",
                    display_name="演示用户",
                    access_token_enc=encrypt_secret("user-token", settings),
                )
            )
            session.add(
                PlatformAccount(
                    user_id=owner_id,
                    platform="dingtalk",
                    platform_user_id="staff_owner",
                    display_name="演示用户",
                )
            )
            await session.commit()
        yield settings, db, owner_id
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


async def _send(db: Database, owner_id: str, settings: Settings, adapter, **kwargs):
    async with db.session() as session:
        owner = await session.get(User, owner_id)
        payload = await send_text(
            session,
            settings=settings,
            adapters=AdapterRegistry({adapter.platform: adapter}, demo_mode=False),
            bus=EventBus(),
            owner=owner,
            **kwargs,
        )
    async with db.session() as session:
        row = await session.scalar(
            select(Message).where(Message.client_msg_id == kwargs["client_msg_id"])
        )
    return payload, row, json.loads(row.raw_json or "{}")


def _message_row(platform: str, raw_json: str | None, direction: Direction = Direction.OUTBOUND, **kw) -> Message:
    return Message(
        id=f"m-{uuid.uuid4().hex[:8]}",
        owner_id="owner",
        platform=platform,
        direction=direction,
        content_type="text",
        text="x",
        delivery_status="sent",
        raw_json=raw_json,
        created_at=None,
        **kw,
    )


# --------------------------------------------------------------------------
# Legacy rows, inbound rows, unknown channels -> safe degradation
# --------------------------------------------------------------------------
def test_legacy_feishu_mirror_row_degrades_to_unknown():
    """Old Feishu rows cannot prove user vs app token; label must be None."""
    raw = json.dumps(
        {
            "mirror": True,
            "message_id": "om_x",
            "sender": {"id": "ou_1", "sender_type": "user"},
            "chat_type": "p2p",
        }
    )
    payload = message_payload(_message_row("feishu", raw))
    assert payload["channel"] is None
    assert payload["sender_identity"] is None


def test_legacy_dingtalk_receipt_infers_user_and_bot():
    dws = _message_row(
        "dingtalk",
        json.dumps({"messageId": "msg1", "messageAiSendFlag": "DWS", "senderId": "s1"}),
    )
    assert message_payload(dws)["channel"] == "dingtalk_user"
    assert message_payload(dws)["sender_identity"] == "钉钉·本人身份"

    bot = _message_row("dingtalk", json.dumps({"processQueryKey": "pq1", "errcode": 0}))
    assert message_payload(bot)["channel"] == "dingtalk_bot"
    assert message_payload(bot)["sender_identity"] == "钉钉·机器人"

    # A mirror row without the DWS marker is not provably user identity.
    unknown = _message_row("dingtalk", json.dumps({"mirror": True, "senderId": "s1"}))
    assert message_payload(unknown)["sender_identity"] is None


def test_legacy_wecom_rows_infer_mcp_app_and_personal():
    mcp = _message_row("wecom", json.dumps({"channel": "wecom_mcp", "mcp_chat_id": "woswj"}))
    assert message_payload(mcp)["sender_identity"] == "企业微信·本人身份（MCP）"
    assert message_payload(mcp)["channel"] == "wecom_mcp"

    app = _message_row("wecom", json.dumps({"errcode": 0, "errmsg": "ok", "msgid": "m1"}))
    assert message_payload(app)["channel"] == "wecom_app"
    assert message_payload(app)["sender_identity"] == "企业微信·应用"

    bridge = _message_row("wecom", json.dumps({"msg_id": "sc:1", "sender_id": "owner"}))
    assert message_payload(bridge)["channel"] == "wecom_personal"
    assert message_payload(bridge)["sender_identity"] == "企业微信·本人身份"


def test_no_raw_json_unknown_channel_and_inbound_are_unknown():
    assert message_payload(_message_row("feishu", None))["sender_identity"] is None
    assert message_payload(_message_row("feishu", "not json"))["channel"] is None
    forged = _message_row("feishu", json.dumps({"channel": "made_up"}))
    assert message_payload(forged)["channel"] is None
    assert message_payload(forged)["sender_identity"] is None
    inbound = _message_row(
        "wecom", json.dumps({"channel": "wecom_mcp"}), direction=Direction.INBOUND
    )
    assert message_payload(inbound)["sender_identity"] is None
    assert message_payload(inbound)["channel"] is None


def test_label_table_covers_every_documented_channel():
    assert CHANNEL_LABELS["wecom_mcp"] == "企业微信·本人身份（MCP）"
    assert CHANNEL_LABELS["wecom_personal"] == "企业微信·本人身份"
    assert CHANNEL_LABELS["aibot"] == "企业微信·机器人"
    assert CHANNEL_LABELS["aibot_proactive"] == "企业微信·机器人"
    assert CHANNEL_LABELS["feishu_app"] == "飞书·机器人/应用"
    assert CHANNEL_LABELS["feishu_user"] == "飞书·本人身份"
    assert CHANNEL_LABELS["dingtalk_user"] == "钉钉·本人身份"
    assert CHANNEL_LABELS["dingtalk_bot"] == "钉钉·机器人"


# --------------------------------------------------------------------------
# send.py persistence, per channel
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wecom_mcp_send_persists_channel_and_keeps_chat_id(monkeypatch):
    """MCP session id must stay in raw_json, never overwrite platform_chat_id."""
    async with env(wecom_mcp_api_key="KEY") as (settings, db, owner_id):
        adapter = WeComAdapter(settings)

        async def fake_mcp(handle: str, text: str) -> SendResult:
            # The real adapter returns mcp_chat_id + an opaque result; include a
            # token-looking key that must NOT be persisted.
            return SendResult(
                platform_msg_id="",
                raw={
                    "channel": "wecom_mcp",
                    "mcp_chat_id": "woswjTestAAOPAQUE",
                    "result": {"errcode": 0},
                    "access_token": "SECRET-TOKEN-XYZ",
                },
            )

        monkeypatch.setattr(adapter, "_mcp_send", fake_mcp)
        payload, row, raw = await _send(
            db, owner_id, settings, adapter,
            platform="wecom", text="mcp 消息", to_handle="TestUserB",
            chat_type="direct", client_msg_id="p2-1-mcp",
        )
        assert row.delivery_status == "sent"
        assert raw["channel"] == "wecom_mcp"
        assert raw["mcp_chat_id"] == "woswjTestAAOPAQUE"
        assert payload["channel"] == "wecom_mcp"
        assert payload["sender_identity"] == "企业微信·本人身份（MCP）"
        # The conversation key is still the handle, not the MCP session id.
        assert row.platform_chat_id == "TestUserB"
        assert payload["platform_chat_id"] == "TestUserB"
        assert "SECRET-TOKEN-XYZ" not in (row.raw_json or "")
        assert "access_token" not in raw


@pytest.mark.asyncio
async def test_wecom_mcp_raw_json_keeps_any_existing_keys():
    """A pre-existing raw_json is merged, not replaced."""
    async with env(wecom_mcp_api_key="KEY") as (settings, db, owner_id):
        from backend.app.services.send import _record_send_raw

        row = Message(
            owner_id=owner_id,
            platform="wecom",
            direction=Direction.OUTBOUND,
            raw_json=json.dumps({"mirror": True, "conversation_title": "群"}),
        )
        _record_send_raw(row, {"channel": "aibot", "msgid": "m1"})
        merged = json.loads(row.raw_json)
        assert merged["mirror"] is True
        assert merged["conversation_title"] == "群"
        assert merged["channel"] == "aibot"
        assert merged["msgid"] == "m1"


@pytest.mark.asyncio
async def test_wecom_aibot_send_persists_robot_label():
    async with env(wecom_aibot_only=True) as (settings, db, owner_id):
        adapter = WeComAdapter(settings)
        sent: list[tuple[str, str]] = []

        class _Aibot:
            async def send_to_chat(self, chat_id: str, text: str) -> None:
                sent.append((chat_id, text))

        adapter.bind_aibot(_Aibot())
        payload, row, raw = await _send(
            db, owner_id, settings, adapter,
            platform="wecom", text="机器人消息", to_handle="zhangsan",
            chat_type="direct", client_msg_id="p2-1-aibot",
        )
        assert sent == [("zhangsan", "机器人消息")]
        assert raw["channel"] == "aibot"
        assert payload["channel"] == "aibot"
        assert payload["sender_identity"] == "企业微信·机器人"


@pytest.mark.asyncio
async def test_wecom_personal_bridge_send_is_user_identity():
    bridge = FakeWeComBridge(token="bridge-token")
    async with env(
        wecom_personal_enabled=True,
        wecom_personal_base_url=BRIDGE_BASE,
        wecom_personal_token="bridge-token",
    ) as (settings, db, owner_id):
        adapter = WeComAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            bridge.install(mock)
            payload, row, raw = await _send(
                db, owner_id, settings, adapter,
                platform="wecom", text="个人桥消息", to_handle="zhangsan",
                chat_type="direct", client_msg_id="p2-1-personal",
            )
        assert row.delivery_status == "sent"
        assert raw["channel"] == "wecom_personal"
        assert payload["channel"] == "wecom_personal"
        assert payload["sender_identity"] == "企业微信·本人身份"
        assert "bridge-token" not in (row.raw_json or "")


@pytest.mark.asyncio
async def test_wecom_app_send_persists_application_label():
    async with env() as (settings, db, owner_id):
        adapter = WeComAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
                return_value=httpx.Response(
                    200, json={"errcode": 0, "access_token": "wecom-tok", "expires_in": 7200}
                )
            )
            mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
                return_value=httpx.Response(
                    200, json={"errcode": 0, "errmsg": "ok", "msgid": "wx-1"}
                )
            )
            payload, row, raw = await _send(
                db, owner_id, settings, adapter,
                platform="wecom", text="应用消息", to_handle="zhangsan",
                chat_type="direct", client_msg_id="p2-1-wecom-app",
            )
        assert raw["channel"] == "wecom_app"
        assert payload["channel"] == "wecom_app"
        assert payload["sender_identity"] == "企业微信·应用"
        assert "wecom-tok" not in (row.raw_json or "")


@pytest.mark.asyncio
async def test_feishu_app_send_persists_application_label():
    async with env(group_send_as_user=False) as (settings, db, owner_id):
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal").mock(
                return_value=httpx.Response(
                    200, json={"code": 0, "tenant_access_token": "tenant-tok", "expire": 7200}
                )
            )
            mock.post(f"{FEISHU_BASE}/im/v1/messages").mock(
                return_value=httpx.Response(
                    200, json={"code": 0, "data": {"message_id": "om_app_1"}}
                )
            )
            payload, row, raw = await _send(
                db, owner_id, settings, adapter,
                platform="feishu", text="应用消息", to_handle="oc_group_1",
                chat_type="group", client_msg_id="p2-1-feishu-app",
            )
        assert raw["channel"] == "feishu_app"
        assert payload["channel"] == "feishu_app"
        assert payload["sender_identity"] == "飞书·机器人/应用"
        assert "tenant-tok" not in (row.raw_json or "")


@pytest.mark.asyncio
async def test_feishu_user_send_persists_user_label():
    async with env() as (settings, db, owner_id):
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{FEISHU_BASE}/im/v1/messages").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"message_id": "om_user_1", "chat_id": "oc_real_chat"},
                    },
                )
            )
            payload, row, raw = await _send(
                db, owner_id, settings, adapter,
                platform="feishu", text="本人消息", to_handle="ou_peer",
                chat_type="direct", client_msg_id="p2-1-feishu-user",
            )
        assert row.delivery_status == "sent"
        assert raw["channel"] == "feishu_user"
        assert payload["channel"] == "feishu_user"
        assert payload["sender_identity"] == "飞书·本人身份"
        # chat_id still lands in its dedicated column, not raw_json.
        assert row.platform_chat_id == "oc_real_chat"
        assert "chat_id" not in raw
        assert "user-token" not in (row.raw_json or "")


@pytest.mark.asyncio
async def test_dingtalk_user_send_persists_user_label(monkeypatch):
    async with env() as (settings, db, owner_id):
        adapter = DingTalkAdapter(settings)

        async def fake_resolve(settings_, user_id):  # noqa: ANN001
            return f"corp:{user_id}"

        async def fake_exec(*args, **kwargs):
            argv = list(args)
            if "profile" in argv and "list" in argv:
                payload = {"profiles": [{"profile": "corp:staff_owner", "corpId": "corp", "userId": "staff_owner"}]}
            elif "auth" in argv and "status" in argv:
                payload = {"success": True, "authenticated": True, "corp_id": "corp", "user_id": "staff_owner"}
            else:
                payload = {"messageId": "dt-user-1", "identity": "user", "ok": True}

            class _Proc:
                returncode = 0

                async def communicate(self):
                    return json.dumps(payload).encode(), b""

            return _Proc()

        monkeypatch.setattr("backend.app.platform.dingtalk.resolve_dws_profile", fake_resolve)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        payload, row, raw = await _send(
            db, owner_id, settings, adapter,
            platform="dingtalk", text="本人钉钉", to_handle="cid_direct_1",
            chat_type="direct", client_msg_id="p2-1-dingtalk-user",
        )
        assert row.delivery_status == "sent"
        assert raw["channel"] == "dingtalk_user"
        assert payload["channel"] == "dingtalk_user"
        assert payload["sender_identity"] == "钉钉·本人身份"


@pytest.mark.asyncio
async def test_dingtalk_bot_send_persists_robot_label():
    async with env(group_send_as_user=False) as (settings, db, owner_id):
        adapter = DingTalkAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            mock.post("https://api.dingtalk.com/v1.0/oauth2/accessToken").mock(
                return_value=httpx.Response(200, json={"accessToken": "dt-tok", "expireIn": 7200})
            )
            mock.post("https://api.dingtalk.com/v1.0/robot/groupMessages/send").mock(
                return_value=httpx.Response(200, json={"processQueryKey": "pq-1"})
            )
            payload, row, raw = await _send(
                db, owner_id, settings, adapter,
                platform="dingtalk", text="机器人钉钉", to_handle="cid_group_1",
                chat_type="group", client_msg_id="p2-1-dingtalk-bot",
            )
        assert raw["channel"] == "dingtalk_bot"
        assert payload["channel"] == "dingtalk_bot"
        assert payload["sender_identity"] == "钉钉·机器人"
        assert "dt-tok" not in (row.raw_json or "")


# --------------------------------------------------------------------------
# Secret filtering / safety at the persistence boundary
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_send_strips_secret_like_keys_from_persisted_raw(monkeypatch):
    """Even if an adapter returns tokens in raw, only whitelisted keys persist."""
    async with env(wecom_mcp_api_key="KEY") as (settings, db, owner_id):
        adapter = WeComAdapter(settings)

        async def fake_mcp(handle: str, text: str) -> SendResult:
            return SendResult(
                platform_msg_id="msg-x",
                raw={
                    "channel": "wecom_mcp",
                    "mcp_chat_id": "woswjTestAA",
                    "access_token": "TOPSECRET-1",
                    "refresh_token": "TOPSECRET-2",
                    "authorization": "Bearer TOPSECRET-3",
                    "secret": "TOPSECRET-4",
                    "api_key": "TOPSECRET-5",
                    "huge_blob": "x" * 5000,
                },
            )

        monkeypatch.setattr(adapter, "_mcp_send", fake_mcp)
        payload, row, raw = await _send(
            db, owner_id, settings, adapter,
            platform="wecom", text="泄漏检查", to_handle="TestUserB",
            chat_type="direct", client_msg_id="p2-1-secret",
        )
        serialized = row.raw_json or ""
        for secret in ("TOPSECRET-1", "TOPSECRET-2", "TOPSECRET-3", "TOPSECRET-4", "TOPSECRET-5"):
            assert secret not in serialized
        assert "huge_blob" not in serialized
        assert raw["channel"] == "wecom_mcp"
        assert payload["sender_identity"] == "企业微信·本人身份（MCP）"
        assert len(serialized) < 1000


@pytest.mark.asyncio
async def test_failed_send_does_not_get_a_channel_label(monkeypatch):
    """No delivered message -> no identity claim (absence of a send result)."""
    async with env() as (settings, db, owner_id):
        adapter = WeComAdapter(settings)

        async def boom(handle: str, text: str) -> SendResult:
            from backend.app.platform.base import PlatformError

            raise PlatformError("down", code="wecom_mcp_850001")

        monkeypatch.setattr(adapter, "_mcp_send", boom)
        payload, row, raw = await _send(
            db, owner_id, settings, adapter,
            platform="wecom", text="会失败", to_handle="TestUserB",
            chat_type="direct", client_msg_id="p2-1-failed",
        )
        assert row.delivery_status == "failed"
        assert payload["channel"] is None
        assert payload["sender_identity"] is None
        assert "channel" not in raw


@pytest.mark.asyncio
async def test_send_raw_merge_preserves_existing_channel(monkeypatch):
    """An existing channel is kept when a later result carries none."""
    async with env(wecom_mcp_api_key="KEY") as (settings, db, owner_id):
        from backend.app.services.send import _record_send_raw

        row = Message(
            owner_id=owner_id,
            platform="wecom",
            direction=Direction.OUTBOUND,
            raw_json=json.dumps({"channel": "aibot", "mirror": True}),
        )
        # A second merge without a channel must not erase the stored identity.
        _record_send_raw(row, {"msgid": "m-later", "errcode": 0})
        merged = json.loads(row.raw_json)
        assert merged["channel"] == "aibot"
        assert merged["mirror"] is True
        assert merged["msgid"] == "m-later"
        assert message_payload(row)["sender_identity"] == "企业微信·机器人"
