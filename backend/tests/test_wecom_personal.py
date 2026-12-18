"""WeCom personal-identity channel (P0).

Everything here runs against an HTTP-level fake of the bridge, so the whole
poll / ingest / send pipeline is verified without a WeCom client, a Windows
host or any network access.
"""
from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import respx
from asgi_lifespan import LifespanManager
from sqlalchemy import func, select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.main import create_app
from backend.app.models import (
    Direction,
    FileRecord,
    FileStatus,
    Message,
    PlatformAccount,
    ProcessedEvent,
    User,
)
from backend.app.platform.base import SendResult
from backend.app.platform.registry import AdapterRegistry
from backend.app.platform.wecom import WeComAdapter
from backend.app.services import auto_reply as auto_reply_module
from backend.app.services.events import EventBus
from backend.app.services.files import ensure_ready
from backend.app.services.send import send_file, send_text
from backend.app.services.wecom_mirror import WeComPersonalMirror
from backend.tests.fakes.wecom_bridge import BRIDGE_BASE, FakeWeComBridge

# tmp_path is unusable under the DSH Windows sandbox (pytest's numbered temp
# dirs cannot be cleaned up), so these tests use a scratch dir in the repo --
# same workaround as test_feishu_inbound.py.
SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"
TOKEN = "bridge-token"


def _root() -> Path:
    path = SCRATCH / f"wecom-personal-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _settings(root: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "database_url": f"sqlite+aiosqlite:///{(root / 'wecom.db').as_posix()}",
        "data_dir": root,
        "file_dir": root / "files",
        "frontend_dist": root / "dist",
        "demo_mode": False,
        "seed_demo": False,
        "dev_login": True,
        "enable_real_channels": False,
        "wecom_personal_enabled": True,
        "wecom_personal_base_url": BRIDGE_BASE,
        "wecom_personal_token": TOKEN,
        "wecom_personal_interval": 5,
    }
    values.update(overrides)
    return Settings(**values)


@asynccontextmanager
async def mirror_env(
    bridge: FakeWeComBridge, **overrides: Any
) -> AsyncIterator[SimpleNamespace]:
    root = _root()
    settings = _settings(root, **overrides)
    db = Database(settings)
    await db.init()
    try:
        async with db.session() as session:
            owner = User(display_name="演示用户")
            session.add(owner)
            await session.flush()
            session.add(
                PlatformAccount(
                    user_id=owner.id,
                    platform="wecom",
                    platform_user_id="owner_wx",
                    display_name="演示用户",
                    status="connected",
                )
            )
            await session.commit()
            owner_id = owner.id
        adapter = WeComAdapter(settings)
        adapters = AdapterRegistry({"wecom": adapter}, demo_mode=False)
        bus = EventBus()
        mirror = WeComPersonalMirror(settings, db, adapters, bus)
        # start() is what normally binds the owner and arms the loop; the
        # polling tests drive _poll_once() directly so they do not have to wait
        # for the 3s warm-up or the timer.
        mirror._owner_id = owner_id
        mirror._running = True
        with respx.mock(assert_all_called=False) as mock:
            bridge.install(mock)
            yield SimpleNamespace(
                settings=settings,
                db=db,
                adapter=adapter,
                adapters=adapters,
                bus=bus,
                mirror=mirror,
                owner_id=owner_id,
            )
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


@asynccontextmanager
async def app_env(bridge: FakeWeComBridge, **overrides: Any) -> AsyncIterator[httpx.AsyncClient]:
    root = _root()
    settings = _settings(root, **overrides)
    application = create_app(settings)
    try:
        with respx.mock(assert_all_called=False) as mock:
            bridge.install(mock)
            async with LifespanManager(application):
                transport = httpx.ASGITransport(app=application)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://relay.test"
                ) as http:
                    response = await http.post("/api/auth/dev-login")
                    assert response.status_code == 200, response.text
                    yield http
    finally:
        shutil.rmtree(root, ignore_errors=True)


# --------------------------------------------------------------------- inbound


async def test_personal_direct_inbound() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        bridge.add_conversation("zhangsan", title="张三")
        bridge.add_message(
            "zhangsan", text="在吗", sender_id="zhangsan", sender_name="张三"
        )
        await env.mirror._ensure_self()
        await env.mirror._poll_once()

        async with env.db.session() as session:
            row = (await session.scalars(select(Message))).one()
        assert row.platform == "wecom"
        assert row.platform_chat_id == "zhangsan"
        assert row.chat_type == "direct"
        assert row.direction == Direction.INBOUND
        assert (row.platform_msg_id or "").startswith("sc:")
        assert row.delivery_status == "received"


async def test_personal_self_message_is_outbound(monkeypatch: Any) -> None:
    replies: list[str] = []

    async def recorder(*args: Any, **kwargs: Any) -> None:
        replies.append("hit")

    monkeypatch.setattr(auto_reply_module, "maybe_auto_reply", recorder)

    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        bridge.add_conversation("zhangsan", title="张三")
        bridge.add_message("zhangsan", text="我发出的", is_self=True)
        await env.mirror._ensure_self()
        await env.mirror._poll_once()

        async with env.db.session() as session:
            row = (await session.scalars(select(Message))).one()
        assert row.direction == Direction.OUTBOUND
        # Auto-reply must never fire for the operator's own message: that is
        # how a reply loop starts.
        assert replies == []


async def test_personal_poll_is_idempotent() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        bridge.add_conversation("zhangsan")
        bridge.add_message("zhangsan", text="重复", sender_id="zhangsan")
        await env.mirror._ensure_self()
        await env.mirror._poll_once()
        await env.mirror._poll_once()

        async with env.db.session() as session:
            total = await session.scalar(select(func.count()).select_from(Message))
        assert total == 1


async def test_personal_group_title_from_raw() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        bridge.add_conversation("group-1", chat_type="group", title="项目群")
        bridge.add_message(
            "group-1",
            chat_type="group",
            text="大家好",
            sender_id="lisi",
            sender_name="李四",
        )
        await env.mirror._ensure_self()
        await env.mirror._poll_once()

        async with env.db.session() as session:
            row = (await session.scalars(select(Message))).one()
        assert row.chat_type == "group"
        # conversations.py labels a chat from raw["conversation_title"] first.
        assert "项目群" in (row.raw_json or "")


async def test_personal_file_is_lazy_then_downloaded() -> None:
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        bridge.add_conversation("zhangsan")
        message = bridge.add_message(
            "zhangsan",
            text="",
            sender_id="zhangsan",
            type="image",
            resources=[
                {
                    "resource_id": "res-1",
                    "kind": "image",
                    "filename": "shot.jpg",
                    "size": len(png),
                    "mime": "image/jpeg",
                }
            ],
        )
        bridge.add_resource(message["msg_id"], "res-1", png)
        await env.mirror._ensure_self()
        await env.mirror._poll_once()

        async with env.db.session() as session:
            record = (await session.scalars(select(FileRecord))).one()
            assert record.download_status == FileStatus.PENDING
            assert record.storage_key is None
            assert record.message_id is not None

            path = await ensure_ready(
                session, settings=env.settings, adapters=env.adapters, file=record
            )
            assert record.download_status == FileStatus.READY
            # The bridge reports octet-stream on purpose; the lazy path sniffs.
            assert record.mime_type == "image/png"
            assert path.exists()


# ------------------------------------------------------------------- failures


async def test_personal_login_required_is_sticky() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    bridge.logged_in = False
    async with mirror_env(bridge) as env:
        await env.mirror.start(env.owner_id)  # must not raise

        assert env.mirror.status["state"] == "login_required"
        assert env.mirror._task is None
        assert env.mirror.task_done
        # The supervisor only restarts a "stopped" mirror, so this state sticks
        # until a human scans the QR code again.
        assert env.mirror.status["state"] != "stopped"


async def test_personal_missing_self_identity_refuses_to_start() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    bridge.self_payload["userid"] = ""
    async with mirror_env(bridge) as env:
        await env.mirror.start(env.owner_id)  # must not raise

        assert env.mirror.status["state"] == "error"
        assert env.mirror._task is None
        # Direction can never be decided without a self identity, so starting
        # anyway would silently misclassify every message.
        assert env.mirror._self_id == ""


# --------------------------------------------------------------------- outbound


async def test_personal_send_then_echo_is_not_duplicated() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    bridge.echo_on_send = True
    async with mirror_env(bridge) as env:
        bridge.add_conversation("zhangsan", title="张三")
        async with env.db.session() as session:
            owner = await session.get(User, env.owner_id)
            payload = await send_text(
                session,
                settings=env.settings,
                adapters=env.adapters,
                bus=env.bus,
                owner=owner,
                platform="wecom",
                text="下午开会",
                to_handle="zhangsan",
                chat_type="direct",
            )
        assert payload["delivery_status"] == "sent"
        assert payload["platform_chat_id"] == "zhangsan"

        await env.mirror._ensure_self()
        await env.mirror._poll_once()

        async with env.db.session() as session:
            rows = (
                await session.scalars(
                    select(Message).where(Message.text == "下午开会")
                )
            ).all()
        assert len(rows) == 1


async def test_personal_send_file_uses_user_identity() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        bridge.add_conversation("zhangsan")
        async with env.db.session() as session:
            owner = await session.get(User, env.owner_id)
            payload = await send_file(
                session,
                settings=env.settings,
                adapters=env.adapters,
                bus=env.bus,
                owner=owner,
                platform="wecom",
                filename="周报.pdf",
                mime_type="application/pdf",
                data=b"%PDF-1.4 relay test",
                to_handle="zhangsan",
                chat_type="direct",
            )
        assert payload["delivery_status"] == "sent"
        assert len(bridge.sent_files) == 1
        assert bridge.sent_files[0]["filename"] == "周报.pdf"
        assert bridge.sent_files[0]["chat_id"] == "zhangsan"


# --------------------------------------------------- P1-6 sent-marker dedupe


async def test_sent_marker_written_by_send_is_found_by_the_mirror() -> None:
    """P1-6 ①: the mirror must read the owner-scoped marker Relay writes.

    ``services/send.sent_marker`` writes ``sent:{owner}:{msg}``; the mirror used
    to look only for the legacy ``sent:{msg}``, so an echo of Relay's own
    message looked brand new and produced a duplicate inbound row.
    """
    from backend.app.services.send import sent_marker

    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        async with env.db.session() as session:
            session.add(
                ProcessedEvent(
                    platform="wecom",
                    event_id=sent_marker(env.owner_id, "sc:own-1"),
                    event_type="outbound_text",
                    outcome="sent",
                )
            )
            await session.commit()
            assert await env.mirror._sent_marker_exists(session, "sc:own-1") is True


async def test_legacy_sent_marker_still_dedupes() -> None:
    """P1-6 ②: pre-R-08 rows (``sent:{msg}``) must keep working."""
    from backend.app.services.send import legacy_sent_marker

    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        async with env.db.session() as session:
            session.add(
                ProcessedEvent(
                    platform="wecom",
                    event_id=legacy_sent_marker("sc:legacy-1"),
                    event_type="outbound_text",
                    outcome="sent",
                )
            )
            await session.commit()
            assert await env.mirror._sent_marker_exists(session, "sc:legacy-1") is True


async def test_unknown_message_has_no_sent_marker() -> None:
    """P1-6: a genuinely new message must not be treated as Relay's own."""
    bridge = FakeWeComBridge(token=TOKEN)
    async with mirror_env(bridge) as env:
        async with env.db.session() as session:
            assert await env.mirror._sent_marker_exists(session, "sc:new-1") is False


async def test_caption_message_id_is_registered_as_sent() -> None:
    """P1-7: the caption's own id reach ``sent:`` markers so it is not echoed."""
    from backend.app.services.send import sent_marker

    bridge = FakeWeComBridge(token=TOKEN)
    bridge.echo_on_send = True
    async with mirror_env(bridge) as env:
        bridge.add_conversation("zhangsan")
        async with env.db.session() as session:
            owner = await session.get(User, env.owner_id)
            payload = await send_file(
                session,
                settings=env.settings,
                adapters=env.adapters,
                bus=env.bus,
                owner=owner,
                platform="wecom",
                filename="周报.pdf",
                mime_type="application/pdf",
                data=b"%PDF-1.4 relay test",
                to_handle="zhangsan",
                chat_type="direct",
                text="请查收周报",
            )
        assert payload["delivery_status"] == "sent"
        caption_id = bridge.sent_files[0].get("caption_msg_id")
        assert caption_id, "the fake bridge must report a caption id"
        async with env.db.session() as session:
            found = await session.scalar(
                select(ProcessedEvent.id).where(
                    ProcessedEvent.platform == "wecom",
                    ProcessedEvent.event_id == sent_marker(env.owner_id, caption_id),
                )
            )
        assert found is not None, (
            "the caption id must be registered so the mirror does not re-ingest it"
        )


async def test_personal_capability_unsupported_blocks_start() -> None:
    bridge = FakeWeComBridge(token=TOKEN)
    bridge.capabilities["stable_ids"] = False
    async with app_env(bridge) as client:
        response = await client.post(
            "/api/conversations/start",
            json={
                "platform": "wecom",
                "handle": "zhangsan",
                "text": "你好",
                "client_msg_id": "cap-1",
            },
        )
    assert response.status_code == 400, response.text
    assert "稳定标识" in response.json()["detail"]


async def test_personal_config_saves_without_corp_credentials() -> None:
    """A bridge-only tenant must be configurable without corp id or secret.

    This is the whole point of the channel: an unverified tenant has neither,
    so requiring them would make the personal path unreachable from the UI.
    """
    bridge = FakeWeComBridge(token=TOKEN)
    async with app_env(
        bridge,
        wecom_personal_enabled=False,
        wecom_personal_base_url="",
        wecom_personal_token="",
    ) as client:
        items = (await client.get("/api/platforms/config")).json()["items"]
        wecom = next(item for item in items if item["platform"] == "wecom")
        keys = {field["key"] for field in wecom["fields"]}
        assert {
            "wecom_personal_enabled",
            "wecom_personal_base_url",
            "wecom_personal_token",
        } <= keys

        # Enabling with an empty address must be rejected with a useful message.
        missing = await client.put(
            "/api/platforms/wecom/config",
            json={"enabled": True, "values": {"wecom_personal_enabled": True}},
        )
        assert missing.status_code == 400, missing.text
        assert "通道桥地址" in missing.json()["detail"]

        saved = await client.put(
            "/api/platforms/wecom/config",
            json={
                "enabled": True,
                "values": {
                    "wecom_personal_enabled": True,
                    "wecom_personal_base_url": BRIDGE_BASE,
                    "wecom_personal_token": TOKEN,
                },
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["saved"]["enabled"] is True

        status = (await client.get("/api/platforms/status")).json()
        assert "wecom_personal" in status["realtime"]
        assert status["settings"]["wecom_personal_enabled"] is True


# ---------------------------------------------------------------- regression


class _DualIdentityAdapter:
    """Adapter that offers both identities, so the switch alone is under test."""

    platform = "wecom"

    def __init__(self) -> None:
        self.text_calls = 0
        self.user_calls = 0

    async def send_text(
        self,
        account: Any,
        to_platform_id: str,
        text: str,
        mentions: list[dict[str, str]] | None = None,
    ) -> SendResult:
        self.text_calls += 1
        return SendResult(platform_msg_id="bot-1", raw={})

    async def send_text_as_user(
        self, account: Any, to_platform_id: str, text: str
    ) -> SendResult:
        self.user_calls += 1
        return SendResult(platform_msg_id="user-1", raw={})


async def test_personal_disabled_is_noop() -> None:
    """With the channel off, the operator path must stay untouched.

    WeComAdapter always defines send_text_as_user, so a naive `hasattr` probe
    would route aibot direct chats into a method that raises CapabilityError.
    """
    root = _root()
    settings = _settings(
        root,
        wecom_personal_enabled=False,
        wecom_personal_base_url="",
        wecom_personal_token="",
    )
    db = Database(settings)
    await db.init()
    adapter = _DualIdentityAdapter()
    try:
        async with db.session() as session:
            owner = User(display_name="演示用户")
            session.add(owner)
            await session.flush()
            session.add(
                PlatformAccount(
                    user_id=owner.id,
                    platform="wecom",
                    platform_user_id="owner_wx",
                    display_name="演示用户",
                )
            )
            await session.commit()
            payload = await send_text(
                session,
                settings=settings,
                adapters=AdapterRegistry({"wecom": adapter}, demo_mode=False),
                bus=EventBus(),
                owner=owner,
                platform="wecom",
                text="你好",
                to_handle="zhangsan",
                chat_type="direct",
            )
        assert payload["delivery_status"] == "sent"
        assert adapter.user_calls == 0
        assert adapter.text_calls == 1
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)
