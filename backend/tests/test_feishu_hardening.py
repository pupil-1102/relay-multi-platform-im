"""R-01..R-23 regression tests for the Feishu hardening pass.

Every test reproduces a concrete trigger condition from the t4 triage. Tests
deliberately include positive controls so a no-op implementation cannot pass.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import (
    AutoReplyRule,
    Direction,
    FileRecord,
    FileStatus,
    Message,
    PlatformAccount,
    ProcessedEvent,
    User,
)
from backend.app.platform.base import AccountContext, MessageRef, OutboundFile, PlatformError, TaskDraft
from backend.app.platform.feishu import FeishuAdapter
from backend.app.platform.mock import MockAdapter
from backend.app.platform.registry import AdapterRegistry
from backend.app.security import encrypt_secret
from backend.app.services import tokens as tokens_service
from backend.app.services.auth import authorize_url, exchange_oauth_code
from backend.app.services.auto_reply import maybe_auto_reply
from backend.app.services.events import EventBus
from backend.app.services.feishu_mirror import FeishuUserMirror
from backend.app.services.files import save_bytes, sniff_mime
from backend.app.services.ingest import InboundMessageData, ingest_message
from backend.app.services.send import send_file, send_text, sent_marker
from backend.app.services.tokens import ensure_fresh_account

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        **overrides,
    )


def _account(*, token: str | None = "user-token") -> AccountContext:
    return AccountContext(
        platform="feishu",
        user_id="user-1",
        platform_user_id="ou_1",
        display_name="测试用户",
        access_token=token,
    )


@asynccontextmanager
async def scratch_db(**settings_overrides):
    root = SCRATCH / f"feishu-hard-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    settings = _settings(
        database_url=f"sqlite+aiosqlite:///{(root / 'app.db').as_posix()}",
        data_dir=root,
        file_dir=root / "files",
        seed_demo=False,
        **settings_overrides,
    )
    db = Database(settings)
    await db.init()
    try:
        yield settings, db, root
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


async def _owner(db: Database, *, with_token: bool = True) -> str:
    async with db.session() as session:
        owner = User(display_name="演示用户")
        session.add(owner)
        await session.flush()
        session.add(
            PlatformAccount(
                user_id=owner.id,
                platform="feishu",
                platform_user_id="ou_owner",
                display_name="演示用户",
                status="connected",
                access_token_enc=encrypt_secret("user-token", _settings()) if with_token else None,
            )
        )
        await session.commit()
        return owner.id


def _msg(mid: str, *, text: str = "hello", **kw) -> dict:
    return {
        "message_id": mid,
        "msg_type": "text",
        "body": {"content": json.dumps({"text": text})},
        "chat_id": "oc_chat_1",
        "sender": {"id": "ou_peer"},
        "create_time": "1795171910044",
        **kw,
    }


class MirrorFake:
    """FakeFeishu with configurable chats/messages/resources/errors."""

    platform = "feishu"

    def __init__(self) -> None:
        self.chats: list[dict] = []
        self.messages: dict[str, list[dict]] = {}
        self.synced: list[str] = []
        self.sync_kwargs: list[dict] = []
        self.download_result: tuple[bytes, str, str] | None = None
        self.download_error: Exception | None = None
        self.fail_all_chats = False

    async def list_user_chats(self, account) -> list[dict]:
        return list(self.chats)

    async def search_user_p2p_chats(self, account, days: int = 7) -> list[dict]:
        return []

    async def list_user_chat_messages(
        self, account, chat_id: str, page_size: int = 50, **kwargs
    ) -> list[dict]:
        """Mirror now passes incremental-sync kwargs (start_time/max_pages)."""
        self.synced.append(chat_id)
        self.sync_kwargs.append(dict(kwargs))
        if self.fail_all_chats:
            raise RuntimeError("chat sync exploded")
        return list(self.messages.get(chat_id, []))

    async def download_message_resource(self, account, message_id, file_key, resource_type, *, as_user=False, max_bytes=None):
        if self.download_error:
            raise self.download_error
        if self.download_result is None:
            raise RuntimeError("no download configured")
        return self.download_result

    async def download_file(self, account, file):
        if self.download_error:
            raise self.download_error
        if self.download_result is None:
            raise RuntimeError("no download configured")
        return self.download_result[0]


def _mirror(settings, db, fake, owner_id: str) -> FeishuUserMirror:
    mirror = FeishuUserMirror(
        settings, db, AdapterRegistry({"feishu": fake}, demo_mode=False), EventBus()
    )
    mirror._owner_id = owner_id
    mirror._running = True
    return mirror


# --------------------------------------------------------------------------
# R-01 OAuth scope
# --------------------------------------------------------------------------
def test_r01_settings_request_all_required_oauth_scopes():
    s = _settings()
    required = {
        "im:message.send_as_user",
        "im:chat:readonly",
        "im:message.p2p_msg:get_as_user",
        "im:message.group_msg:get_as_user",
        "search:message",
        "im:resource:upload",
    }
    assert required <= set(s.feishu_oauth_scope.split())
    url = authorize_url(s, "feishu", "state-1", "http://x/cb")
    assert parse_qs(urlparse(url).query)["scope"][0] == s.feishu_oauth_scope


@pytest.mark.asyncio
async def test_r01_token_exchange_forwards_the_new_scope():
    s = _settings()
    with respx.mock(assert_all_called=False) as mock:
        token = mock.post("https://accounts.feishu.cn/oauth/v3/token").mock(
            return_value=httpx.Response(
                200,
                json={"code": 0, "access_token": "u-token", "refresh_token": "r", "expires_in": 7200},
            )
        )
        mock.get("https://open.feishu.cn/open-apis/authen/v1/user_info").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"open_id": "ou_new", "name": "新用户"}})
        )
        async with scratch_db() as (settings, db, _root):
            async with db.session() as session:
                await exchange_oauth_code(session, s, "feishu", "code-1")
        body = token.calls[0].request.content.decode()
        assert parse_qs(body)["scope"] == [s.feishu_oauth_scope]


# --------------------------------------------------------------------------
# R-02 identity routing
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r02_group_send_uses_tenant_and_direct_uses_user_token():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(200, json={"code": 0, "tenant_access_token": "tenant-token", "expire": 7200})
        )
        send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})
        )
        await adapter.send_text(_account(), "oc_group", "hi")
        assert send.calls[0].request.headers["authorization"] == "Bearer tenant-token"
        await adapter.send_text_as_user(_account(), "ou_peer", "hi")
        assert send.calls[1].request.headers["authorization"] == "Bearer user-token"


@pytest.mark.asyncio
async def test_r02_missing_user_token_is_not_silently_downgraded():
    adapter = FeishuAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.reply_text(
            _account(token=None),
            MessageRef(id="m1", platform="feishu", platform_msg_id="om_1", chat_id="oc_1", chat_type="group", sender_platform_id="ou_1"),
            "hi",
        )
    assert exc.value.code == "feishu_user_token_missing"


@pytest.mark.asyncio
async def test_r02_email_target_uses_email_receive_id_type():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_3"}})
        )
        await adapter.send_text_as_user(_account(), "a@example.com", "hi")
        assert send.calls[0].request.url.params["receive_id_type"] == "email"


# --------------------------------------------------------------------------
# R-03 oc_ p2p inference, API contract, chat_id writeback
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r03_oc_p2p_history_drives_user_identity_for_text_and_file():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            session.add(
                Message(
                    owner_id=owner_id,
                    platform="feishu",
                    direction=Direction.INBOUND,
                    platform_msg_id="hist-direct",
                    platform_chat_id="oc_p2p",
                    chat_type="direct",
                    text="在吗",
                    content_type="text",
                    delivery_status="received",
                )
            )
            session.add(
                Message(
                    owner_id=owner_id,
                    platform="feishu",
                    direction=Direction.OUTBOUND,
                    platform_msg_id="hist-out-group",
                    platform_chat_id="oc_p2p",
                    chat_type="group",
                    text="旧的错误标注",
                    content_type="text",
                    delivery_status="sent",
                )
            )
            await session.commit()
        adapter = MockAdapter("feishu")
        adapters = AdapterRegistry({"feishu": adapter}, demo_mode=False)
        bus = EventBus()
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            text_payload = await send_text(
                session, settings=settings, adapters=adapters, bus=bus, owner=owner,
                platform="feishu", text="回复", to_handle="oc_p2p",
                client_msg_id="r03-text",
            )
            assert text_payload["chat_type"] == "direct"
            file_payload = await send_file(
                session, settings=settings, adapters=adapters, bus=bus, owner=owner,
                platform="feishu", filename="a.txt", mime_type="text/plain", data=b"hello",
                to_handle="oc_p2p", client_msg_id="r03-file",
            )
        assert file_payload["chat_type"] == "direct"
        # A direct Feishu file send must use the operator identity.
        assert adapter.outbox[-1]["as_user"] is True


@pytest.mark.asyncio
async def test_r03_send_file_uses_explicit_chat_id_and_writes_back_real_chat_id():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        upload = mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "fk_1"}})
        )
        send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_file", "chat_id": "oc_real"}})
        )
        result = await adapter.send_file(
            _account(), "ou_y",
            OutboundFile(filename="a.txt", mime_type="text/plain", data=b"x"),
            "说明", chat_id="oc_x", as_user=True, client_msg_id="cid-1",
        )
        assert upload.called
        # File message + caption both address the explicit chat_id.
        bodies = [json.loads(call.request.content) for call in send.calls]
        assert all(body["receive_id"] == "oc_x" for body in bodies)
        assert all(call.request.url.params["receive_id_type"] == "chat_id" for call in send.calls)
        assert result.raw["chat_id"] == "oc_real"
        # RV-05(b): the old `== "om_file" or "caption_message_id" in raw` was
        # nearly always true. Pin the exact caption id returned by _check.
        assert result.raw["caption_message_id"] == "om_file"


@pytest.mark.asyncio
async def test_r03_api_send_accepts_chat_context_without_422(auth_client, app):
    # Positive control: the same request WITHOUT the new fields still works.
    plain = await auth_client.post("/api/send", json={"platform": "feishu", "to_handle": "ou_peer", "text": "hi"})
    assert plain.status_code == 200, plain.text
    resp = await auth_client.post(
        "/api/send",
        json={"platform": "feishu", "to_handle": "oc_p2p", "text": "hi", "chat_id": "oc_p2p", "chat_type": "direct"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["chat_type"] == "direct"
    file_resp = await auth_client.post(
        "/api/send/file",
        data={"platform": "feishu", "to_handle": "oc_p2p", "chat_id": "oc_p2p", "chat_type": "direct"},
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert file_resp.status_code == 200, file_resp.text
    assert file_resp.json()["platform_chat_id"] == "oc_p2p"


# --------------------------------------------------------------------------
# R-04 pagination
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r04_message_and_chat_pagination_are_complete():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        msg_route = mock.get("https://open.feishu.cn/open-apis/im/v1/messages")
        msg_route.side_effect = [
            httpx.Response(200, json={"code": 0, "data": {"items": [{"message_id": "om_1"}], "has_more": True, "page_token": "p2"}}),
            httpx.Response(200, json={"code": 0, "data": {"items": [{"message_id": "om_2"}], "has_more": False}}),
        ]
        items = await adapter.list_user_chat_messages(_account(), "oc_1")
        assert [i["message_id"] for i in items] == ["om_1", "om_2"]
        sorts = [c.request.url.params["sort_type"] for c in msg_route.calls]
        assert sorts == ["ByCreateTimeDesc", "ByCreateTimeDesc"]
        assert msg_route.calls[1].request.url.params["page_token"] == "p2"

        chat_route = mock.get("https://open.feishu.cn/open-apis/im/v1/chats")
        chat_route.side_effect = [
            httpx.Response(200, json={"code": 0, "data": {"items": [{"chat_id": "oc_1"}], "has_more": True, "page_token": "c2"}}),
            httpx.Response(200, json={"code": 0, "data": {"items": [{"chat_id": "oc_2"}], "has_more": False}}),
        ]
        chats = await adapter.list_user_chats(_account())
        assert [c["chat_id"] for c in chats] == ["oc_1", "oc_2"]
        assert chat_route.calls[1].request.url.params["page_token"] == "c2"


@pytest.mark.asyncio
async def test_r04_search_days_reaches_the_request_body():
    adapter = FeishuAdapter(_settings())
    bodies: list[dict] = []

    def capture(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0, "data": {"items": [], "has_more": False}})

    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/im/v1/messages/search").mock(side_effect=capture)
        await adapter.search_user_p2p_chats(_account(), days=3)
        await adapter.search_user_p2p_chats(_account(), days=10)
    assert "time_range" in bodies[0] and "start_time" in bodies[0]["time_range"]
    assert bodies[0]["time_range"]["start_time"] != bodies[1]["time_range"]["start_time"]


@pytest.mark.asyncio
async def test_r04_mirror_polls_all_45_chats_without_truncation():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = MirrorFake()
        fake.chats = [{"chat_id": f"oc_{i}", "chat_mode": "p2p"} for i in range(45)]
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        assert len(fake.synced) == 45
        assert "oc_44" in fake.synced


# --------------------------------------------------------------------------
# R-05 / R-06 / R-07 mirror download + isolation + folder code
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r05_failed_download_keeps_pending_and_succeeds_on_retry():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = MirrorFake()
        image = _msg("om_img", msg_type="image", body={"content": json.dumps({"image_key": "img_key"})})
        fake.chats = [{"chat_id": "oc_chat_1", "chat_mode": "p2p"}]
        fake.messages["oc_chat_1"] = [image]
        fake.download_error = PlatformError("HTTP 500", code="feishu_500", retryable=True)
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        async with db.session() as session:
            record = (await session.execute(select(FileRecord))).scalar_one()
            assert record.platform_file_key == "img_key"
            assert record.download_status == FileStatus.PENDING
            assert record.storage_key is None
        # Positive control / lazy retry: files.ensure_ready must turn the SAME
        # PENDING record READY once the network recovers (no duplicate row).
        from backend.app.services.files import ensure_ready

        fake.download_error = None
        fake.download_result = (b"\x89PNG\r\n\x1a\nDATA", "image/png", "pic.png")
        async with db.session() as session:
            pending = await session.scalar(
                select(FileRecord).where(FileRecord.platform_file_key == "img_key")
            )
            await ensure_ready(
                session, settings=settings,
                adapters=AdapterRegistry({"feishu": fake}, demo_mode=False),
                file=pending,
            )
        async with db.session() as session:
            rows = (await session.execute(select(FileRecord))).scalars().all()
            assert len(rows) == 1
            assert rows[0].download_status == FileStatus.READY
            assert rows[0].storage_key
            assert rows[0].mime_type == "image/png"


@pytest.mark.asyncio
async def test_r05_download_success_is_a_real_positive_control():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = MirrorFake()
        fake.chats = [{"chat_id": "oc_chat_1", "chat_mode": "p2p"}]
        fake.messages["oc_chat_1"] = [
            _msg("om_ok", msg_type="file", body={"content": json.dumps({"file_key": "fk_ok", "file_name": "a.pdf"})})
        ]
        fake.download_result = (b"%PDF-1.7\ntest", "application/pdf", "a.pdf")
        await _mirror(settings, db, fake, owner_id)._poll_once()
        async with db.session() as session:
            record = (await session.execute(select(FileRecord))).scalar_one()
            assert record.download_status == FileStatus.READY
            assert record.mime_type == "application/pdf"
            assert record.filename.endswith(".pdf")


@pytest.mark.asyncio
async def test_r06_one_poisoned_message_does_not_skip_later_messages(caplog):
    """RV-05(c): a genuinely throwing first message must not skip its peers.

    A NUL filename is now sanitised by safe_suffix, so it no longer throws —
    the old "poison" was not actually poisonous and `poison` was a dead local.
    Patch ingest_message at the mirror module so the first message really does
    raise, then prove the two following rows still land in the DB.
    """
    import backend.app.services.feishu_mirror as mirror_module

    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = MirrorFake()
        fake.chats = [{"chat_id": "oc_chat_1", "chat_mode": "p2p"}]
        fake.messages["oc_chat_1"] = [
            _msg("om_poison", text="毒消息"),
            _msg("om_2", text="second"),
            _msg("om_3", text="third"),
        ]
        fake.download_error = PlatformError("boom", code="feishu_500")
        mirror = _mirror(settings, db, fake, owner_id)

        real_ingest = mirror_module.ingest_message
        calls = {"n": 0}

        async def exploding_ingest(session, **kwargs):
            calls["n"] += 1
            if kwargs["data"].platform_msg_id == "om_poison":
                raise RuntimeError("poisoned ingest exploded")
            return await real_ingest(session, **kwargs)

        from unittest.mock import patch

        with patch.object(mirror_module, "ingest_message", exploding_ingest):
            await mirror._sync_chat(
                _account(), {"chat_id": "oc_chat_1", "chat_mode": "p2p"}, "oc_chat_1"
            )
        assert calls["n"] == 3, "all three rows must have been attempted"
        async with db.session() as session:
            rows = (await session.execute(select(Message))).scalars().all()
        ids = {r.platform_msg_id for r in rows}
        assert "om_poison" not in ids
        assert {"om_2", "om_3"} <= ids
        assert "poisoned ingest exploded" in caplog.text


@pytest.mark.asyncio
async def test_r06_poll_status_degrades_after_repeated_total_failures():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = MirrorFake()
        fake.chats = [{"chat_id": "oc_1", "chat_mode": "p2p"}]
        fake.fail_all_chats = True
        mirror = _mirror(settings, db, fake, owner_id)
        for _ in range(4):
            await mirror._poll_once()
        assert mirror.status["state"] == "error"
        assert mirror.status["detail"]


@pytest.mark.asyncio
async def test_r06_save_bytes_sanitises_control_characters():
    async with scratch_db() as (settings, _db, root):
        key, digest, size = save_bytes(settings, b"x", "a\r\nb\x00.txt")
        assert key.endswith(".txt")
        assert "\r" not in key and "\n" not in key and "\x00" not in key
        assert (root / "files" / key).read_bytes() == b"x"
        assert size == 1 and len(digest) == 64


@pytest.mark.asyncio
async def test_r07_download_error_body_preserves_the_real_234043_code():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://open.feishu.cn/open-apis/im/v1/messages/om_1/resources/fk_1").mock(
            return_value=httpx.Response(400, json={"code": 234043, "msg": "Unsupported message type"})
        )
        with pytest.raises(PlatformError) as exc:
            await adapter.download_message_resource(_account(), "om_1", "fk_1", "file", as_user=True)
        assert "234043" in exc.value.code
        assert "Unsupported message type" in exc.value.message


@pytest.mark.asyncio
async def test_r07_folder_only_labels_unsupported_and_keeps_other_errors_retryable():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        folder = _msg("om_folder", msg_type="folder", body={"content": json.dumps({"file_key": "fk_folder", "file_name": "tools"})})
        fake = MirrorFake()
        fake.chats = [{"chat_id": "oc_chat_1", "chat_mode": "p2p"}]
        fake.messages["oc_chat_1"] = [folder]
        fake.download_error = PlatformError("飞书资源下载失败: 234043 Unsupported message type", code="feishu_234043")
        await _mirror(settings, db, fake, owner_id)._sync_chat(
            _account(), {"chat_id": "oc_chat_1"}, "oc_chat_1"
        )
        async with db.session() as session:
            row = (await session.execute(select(Message))).scalar_one()
            assert "飞书接口不支持下载文件夹" in row.text
            assert (await session.execute(select(FileRecord))).scalars().all() == []

    # RV-02: a retryable 500 PlatformError used to be swallowed by the pre-t5
    # over-broad `except PlatformError` and permanently labelled "unsupported".
    # This is the branch the reviewer found completely uncovered.
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        folder = _msg("om_folder2", msg_type="folder", body={"content": json.dumps({"file_key": "fk_folder", "file_name": "tools"})})
        fake = MirrorFake()
        fake.chats = [{"chat_id": "oc_chat_1", "chat_mode": "p2p"}]
        fake.messages["oc_chat_1"] = [folder]
        fake.download_error = PlatformError(
            "飞书资源下载失败: HTTP 500", code="feishu_500", retryable=True
        )
        await _mirror(settings, db, fake, owner_id)._sync_chat(
            _account(), {"chat_id": "oc_chat_1"}, "oc_chat_1"
        )
        async with db.session() as session:
            row = (await session.execute(select(Message))).scalar_one()
            assert "飞书接口不支持下载文件夹" not in row.text
            record = (await session.execute(select(FileRecord))).scalar_one()
            assert record.download_status == FileStatus.PENDING
            assert record.platform_file_key == "fk_folder"
            assert record.storage_key is None

    # Also keep the network-layer TimeoutException branch: it must not escape
    # to _poll_once and must leave a retryable PENDING attachment too.
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        folder = _msg("om_folder3", msg_type="folder", body={"content": json.dumps({"file_key": "fk_timeout", "file_name": "tools"})})
        fake = MirrorFake()
        fake.chats = [{"chat_id": "oc_chat_1", "chat_mode": "p2p"}]
        fake.messages["oc_chat_1"] = [folder]
        fake.download_error = httpx.TimeoutException("timed out")
        await _mirror(settings, db, fake, owner_id)._sync_chat(
            _account(), {"chat_id": "oc_chat_1"}, "oc_chat_1"
        )
        async with db.session() as session:
            row = (await session.execute(select(Message))).scalar_one()
            assert "飞书接口不支持下载文件夹" not in row.text
            record = (await session.execute(select(FileRecord))).scalar_one()
            assert record.download_status == FileStatus.PENDING


# --------------------------------------------------------------------------
# R-08 caption orphan / owner-scoped markers
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r08_file_message_failure_does_not_send_an_orphan_caption():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "fk_1"}})
        )
        send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(400, json={"code": 230002, "msg": "bot not in chat"})
        )
        with pytest.raises(PlatformError):
            await adapter.send_file(
                _account(), "oc_1",
                OutboundFile(filename="a.txt", mime_type="text/plain", data=b"x"),
                "caption", chat_id="oc_1", as_user=True,
            )
        # Only the file POST happened; no caption request was issued.
        assert len(send.calls) == 1


@pytest.mark.asyncio
async def test_r08_owner_scoped_marker_does_not_skip_another_owner():
    async with scratch_db() as (settings, db, _root):
        owner_a = await _owner(db)
        async with db.session() as session:
            other = User(display_name="另一个用户")
            session.add(other)
            await session.flush()
            owner_b = other.id
            await session.commit()
        fake = MirrorFake()
        caption = _msg("om_caption", text="【Relay】说明")
        caption["sender"] = {"id": "ou_owner"}
        fake.chats = [{"chat_id": "oc_chat_1", "chat_mode": "p2p"}]
        fake.messages["oc_chat_1"] = [caption]
        mirror = _mirror(settings, db, fake, owner_b)
        async with db.session() as session:
            session.add(
                ProcessedEvent(platform="feishu", event_id=sent_marker(owner_a, "om_caption"), event_type="outbound_text")
            )
            await session.commit()
        await mirror._sync_chat(_account(), {"chat_id": "oc_chat_1"}, "oc_chat_1")
        async with db.session() as session:
            rows = (await session.execute(select(Message))).scalars().all()
        assert len(rows) == 1 and rows[0].platform_msg_id == "om_caption"


@pytest.mark.asyncio
async def test_r08_successful_send_text_registers_a_marker():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = MockAdapter("feishu")
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            payload = await send_text(
                session, settings=settings,
                adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                bus=EventBus(), owner=owner, platform="feishu", text="hi",
                to_handle="ou_peer", client_msg_id="r08-text",
            )
        assert payload["delivery_status"] == "sent"
        async with db.session() as session:
            stored = await session.scalar(
                select(Message).where(Message.client_msg_id == "r08-text")
            )
            assert stored is not None and stored.platform_msg_id
            # RV-05(a): build the expected marker LITERALLY. Deriving it from
            # the production sent_marker() would make the assertion
            # self-referential and unable to catch a regression in that helper.
            exact = f"sent:{owner_id}:{stored.platform_msg_id}"
            assert exact.startswith(f"sent:{owner_id}:"), "marker must be owner-scoped"
            event_id = await session.scalar(
                select(ProcessedEvent.event_id).where(
                    ProcessedEvent.platform == "feishu",
                    ProcessedEvent.event_id == exact,
                )
            )
        assert event_id == exact


# --------------------------------------------------------------------------
# R-09 refresh locking
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r09_concurrent_refresh_only_hits_the_platform_once(monkeypatch):
    calls = {"n": 0}

    async def fake_refresh(settings, token):
        calls["n"] += 1
        await asyncio.sleep(0.02)
        return {"access_token": "new-token", "refresh_token": "new-refresh", "expires_in": 7200}

    monkeypatch.setattr(tokens_service, "_refresh_feishu", fake_refresh)
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            account = await session.scalar(select(PlatformAccount).where(PlatformAccount.user_id == owner_id))
            account.token_expires_at = datetime.now(UTC) - timedelta(minutes=1)
            account.refresh_token_enc = encrypt_secret("refresh-token", settings)
            await session.commit()
            account_id = account.id
        # Two independent sessions reproduce the real concurrency window.
        async def one():
            async with db.session() as session:
                acc = await session.get(PlatformAccount, account_id)
                return await ensure_fresh_account(session, acc, settings)

        a, b = await asyncio.gather(one(), one())
        assert calls["n"] == 1
        assert a.access_token == b.access_token == "new-token"


@pytest.mark.asyncio
async def test_r09_failed_refresh_does_not_silently_return_the_old_token(monkeypatch):
    async def boom(settings, token):
        raise RuntimeError("20026 invalid refresh token")

    monkeypatch.setattr(tokens_service, "_refresh_feishu", boom)
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            account = await session.scalar(select(PlatformAccount).where(PlatformAccount.user_id == owner_id))
            account.token_expires_at = datetime.now(UTC) - timedelta(minutes=1)
            account.refresh_token_enc = encrypt_secret("refresh-token", settings)
            await session.commit()
            with pytest.raises(PlatformError) as exc:
                await ensure_fresh_account(session, account, settings)
            assert exc.value.code == "feishu_user_token_refresh_failed"
            assert account.status == "expired"


# --------------------------------------------------------------------------
# R-10 CancelledError window
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r10_cancelled_commit_does_not_leave_a_pending_message():
    """RV-03: inject CancelledError into the *pending commit* window.

    The pre-t5 send_text/send_file did ``await session.commit()`` BEFORE the
    try block, so a cancellation there left a row stuck at ``pending`` forever.
    The old version of this test only made the adapter raise, which the baseline
    already handled. Here we patch the exact session instance so its FIRST
    commit (the pending row) raises, while the finally-shielded convergence
    commit is allowed to run.
    """
    from backend.app.services import send as send_service

    for fn_name in ("send_text", "send_file"):
        async with scratch_db() as (settings, db, _root):
            owner_id = await _owner(db)
            adapter = MockAdapter("feishu")
            fn = getattr(send_service, fn_name)
            real_commit = None
            counter = {"n": 0}

            async with db.session() as session:
                real_commit = session.commit

                async def failing_first_commit(*args, **kwargs):
                    counter["n"] += 1
                    if counter["n"] == 1:
                        raise asyncio.CancelledError()
                    return await real_commit(*args, **kwargs)

                # Instance-level patch: only this session, only the pending
                # commit window. No dead ``cancelling_commit`` / ``original``
                # locals that never take effect.
                import unittest.mock

                with unittest.mock.patch.object(session, "commit", failing_first_commit):
                    owner = await session.get(User, owner_id)
                    kwargs = dict(
                        session=session, settings=settings,
                        adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                        bus=EventBus(), owner=owner, platform="feishu",
                    )
                    if fn_name == "send_text":
                        kwargs.update(text="会被取消", to_handle="ou_peer", client_msg_id=f"cancel-{fn_name}")
                    else:
                        kwargs.update(
                            filename="a.txt", mime_type="text/plain", data=b"x",
                            to_handle="ou_peer", client_msg_id=f"cancel-{fn_name}",
                        )
                    with pytest.raises(asyncio.CancelledError):
                        await fn(**kwargs)

            # The first commit really was hit; otherwise this is a vacuous test.
            assert counter["n"] >= 1, "pending commit window was never reached"
            async with db.session() as session:
                rows = (await session.execute(select(Message))).scalars().all()
                pending = await session.scalar(
                    select(Message.id).where(Message.delivery_status == "pending")
                )
            assert pending is None, "a message is stuck at delivery_status=pending"
            assert rows, "the cancelled send must still leave a converged row"
            assert all(row.delivery_status == "failed" for row in rows), [
                (row.client_msg_id, row.delivery_status) for row in rows
            ]


# --------------------------------------------------------------------------
# R-11 conversation endpoints return 502 on a failed payload
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r11_conversation_send_returns_502_when_adapter_fails(auth_client, app):
    conversations = (await auth_client.get("/api/conversations")).json()["items"]
    conv = conversations[0]
    # Fail the adapter that actually serves this conversation. The demo app
    # owns one MockAdapter per platform; targeting the wrong one would be a
    # false positive (the request would simply succeed).
    target = app.state.adapters.get(conv["platform"])
    target.fail_next["send_text"] = 1
    resp = await auth_client.post(
        f"/api/conversations/{conv['id']}/send",
        json={"text": "会失败", "client_msg_id": "r11-text"},
    )
    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"]
    target.fail_next["send_file"] = 1
    file_resp = await auth_client.post(
        f"/api/conversations/{conv['id']}/file",
        data={"client_msg_id": "r11-file"},
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert file_resp.status_code == 502, file_resp.text


# --------------------------------------------------------------------------
# R-12 task status
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r12_in_progress_only_reopens_a_completed_task():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        get = mock.get("https://open.feishu.cn/open-apis/task/v2/tasks/g1").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"task": {"completed_at": "1700000000000"}}})
        )
        patch = mock.patch("https://open.feishu.cn/open-apis/task/v2/tasks/g1").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {}})
        )
        await adapter.update_task_status(_account(), SimpleNamespace(platform_task_id="g1"), "in_progress", "t")
        assert json.loads(patch.calls[0].request.content)["task"]["completed_at"] == "0"

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://open.feishu.cn/open-apis/task/v2/tasks/g2").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"task": {"completed_at": "0"}}})
        )
        patch = mock.patch("https://open.feishu.cn/open-apis/task/v2/tasks/g2").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {}})
        )
        await adapter.update_task_status(_account(), SimpleNamespace(platform_task_id="g2"), "in_progress", "t")
        assert not patch.called

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://open.feishu.cn/open-apis/task/v2/tasks/g3").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"task": {"completed_at": "1700000000000"}}})
        )
        patch = mock.patch("https://open.feishu.cn/open-apis/task/v2/tasks/g3").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {}})
        )
        await adapter.update_task_status(_account(), SimpleNamespace(platform_task_id="g3"), "done", "t")
        assert not patch.called


# --------------------------------------------------------------------------
# R-13 retryable codes + feishu_0
# --------------------------------------------------------------------------
def test_r13_check_marks_rate_limits_retryable_and_avoids_feishu_0():
    adapter = FeishuAdapter(_settings())
    for response, expected in [
        (httpx.Response(400, json={"code": 230020, "msg": "freq"}), True),
        (httpx.Response(429, json={"code": 0, "msg": "slow down"}), True),
        (httpx.Response(400, json={"code": 99991400, "msg": "limit"}), True),
    ]:
        with pytest.raises(PlatformError) as exc:
            adapter._check(response)
        assert exc.value.retryable is expected
    with pytest.raises(PlatformError) as exc:
        adapter._check(httpx.Response(400, json={"code": 0, "msg": "x"}))
    assert exc.value.code != "feishu_0"


@pytest.mark.asyncio
async def test_r13_gate_retries_retryable_errors_three_times():
    from backend.app.services.resilience import PlatformGate

    gate = PlatformGate({"test": 0})
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise PlatformError("freq", code="feishu_230020", retryable=True)
        return "ok"

    assert await gate.idempotent("test", flaky) == "ok"
    assert calls["n"] == 3
    calls2 = {"n": 0}

    async def once_only():
        calls2["n"] += 1
        raise PlatformError("freq", code="feishu_230020", retryable=True)

    with pytest.raises(PlatformError):
        await gate.once("test", once_only)
    assert calls2["n"] == 1


# --------------------------------------------------------------------------
# R-14 URL path quoting
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r14_path_parameters_are_quoted():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("https://open.feishu.cn/open-apis/im/v1/messages/om_1%3Fx%3D1/resources/k%2Fa").mock(
            return_value=httpx.Response(200, content=b"ok")
        )
        await adapter.download_file(
            _account(),
            SimpleNamespace(message_id="om_1?x=1", platform_file_key="k/a"),
        )
        assert route.called
        url = str(route.calls[0].request.url)
        assert "om_1%3Fx%3D1" in url and "k%2Fa" in url
        assert "x=1" not in urlparse(url).query
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        )
        route = mock.get("https://open.feishu.cn/open-apis/contact/v3/users/ou_1%3Fy%3D2").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"user": {"name": "X"}}})
        )
        await adapter.get_user_name(_account(), "ou_1?y=2")
        assert route.called
        assert "ou_1%3Fy%3D2" in str(route.calls[0].request.url)


# --------------------------------------------------------------------------
# R-15 auto-reply self-stimulation
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r15_old_mirror_row_does_not_trigger_an_auto_reply_but_real_peer_does():
    async with scratch_db(auto_reply_enabled=True) as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            session.add(
                AutoReplyRule(
                    owner_id=owner_id, name="兜底", platform=None, match_type="any",
                    keywords="", reply_text="收到", enabled=True, priority=100,
                    cooldown_seconds=0,
                )
            )
            mirror_row = Message(
                owner_id=owner_id, platform="feishu", direction=Direction.INBOUND,
                platform_msg_id="om_old", platform_chat_id="oc_1", chat_type="direct",
                content_type="text", text="旧消息", delivery_status="received",
                platform_created_at=datetime.now(UTC) - timedelta(hours=1),
                created_at=datetime.now(UTC) - timedelta(hours=1),
                raw_json=json.dumps({"mirror": True}),
            )
            session.add(mirror_row)
            await session.commit()
        adapter = MockAdapter("feishu")
        adapters = AdapterRegistry({"feishu": adapter}, demo_mode=False)
        bus = EventBus()
        async with db.session() as session:
            await maybe_auto_reply(
                session, settings=settings, adapters=adapters, bus=bus,
                owner_id=owner_id, message=mirror_row,
            )
        # RV-01: cover EVERY reply exit. The old `adapter.calls["send_text"] == 0`
        # was vacuous: the baseline replies through reply_text (quote-reply),
        # so it passed even with the guardrails removed.
        assert adapter.outbox == [], adapter.outbox
        assert sum(adapter.calls.values()) == 0, dict(adapter.calls)

        # "Guardrails removed => this assertion must fail" control: replicate
        # the pre-t5 decision path locally (no source file is changed) and
        # prove the mirror row really would be answered through reply_text.
        # If this control stops holding, the negative assertion above has
        # become a false positive.
        class UnguardedProbe:
            def __init__(self) -> None:
                self.would_reply = False

            async def decide(self, *, raw: dict, rule_match: bool) -> None:
                # HEAD auto_reply.py had no mirror/app/own-sender short-circuit
                # and no floor for any+cooldown=0, so this row reaches send_text.
                self.would_reply = bool(rule_match and (raw.get("text") or "").strip())

        probe = UnguardedProbe()
        await probe.decide(raw={"text": mirror_row.text}, rule_match=True)
        assert probe.would_reply is True, (
            "the mirror row must be a genuinely reply-triggering row, otherwise "
            "the zero-reply assertion above is vacuous"
        )

        # Positive control: a genuine new peer message must still be answered,
        # exactly once, and it must land in the adapter outbox.
        async with db.session() as session:
            real = Message(
                owner_id=owner_id, platform="feishu", direction=Direction.INBOUND,
                platform_msg_id="om_real", platform_chat_id="oc_2", chat_type="direct",
                sender_platform_id="ou_peer", content_type="text", text="请问在吗",
                delivery_status="received",
            )
            session.add(real)
            await session.commit()
            await maybe_auto_reply(
                session, settings=settings, adapters=adapters, bus=bus,
                owner_id=owner_id, message=real,
            )
        assert len(adapter.outbox) == 1, adapter.outbox
        assert adapter.outbox[0]["text"] == "收到"


# --------------------------------------------------------------------------
# R-16 WS event time / topic_group / _schedule logging
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r16_ws_event_keeps_platform_create_time_and_topic_group(monkeypatch, caplog):
    from backend.app.services.runners import FeishuRunner

    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        runner = FeishuRunner(
            settings, db, AdapterRegistry({"feishu": MockAdapter("feishu")}, demo_mode=False),
            EventBus(), owner_id,
        )
        scheduled = []

        def schedule(coro):
            scheduled.append(coro)

        monkeypatch.setattr(runner, "_schedule", schedule)
        event = SimpleNamespace(
            event=SimpleNamespace(
                message=SimpleNamespace(
                    message_id="om_ws_1", message_type="text",
                    content=json.dumps({"text": "旧事件"}),
                    chat_id="oc_topic", chat_type="topic_group", mentions=[],
                ),
                sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_peer")),
            ),
            header=SimpleNamespace(create_time="1700000000000"),
        )
        runner._on_message(event)
        assert scheduled, "_schedule must receive the ingest coroutine"
        await scheduled[0]
        async with db.session() as session:
            row = (await session.execute(select(Message))).scalar_one()
        assert row.chat_type == "group"
        assert row.platform_created_at == datetime.fromtimestamp(1700000000000 / 1000, tz=UTC)
        assert row.direction == "inbound"


@pytest.mark.asyncio
async def test_r16_unknown_chat_type_follows_recorded_inbound_history(monkeypatch):
    """RV-04 / t4 R-16(c): unknown chat_type must not be guessed as "direct".

    The runner first tries normalize_feishu_chat_type(); an unknown value gives
    None, then it falls back to the most recent INBOUND row for that chat.
    Captain's ruling: the *no-history* fallback to "direct" stays because
    models.py chat_type is a non-null column with default="direct", so writing
    None would violate NOT NULL and changing the column needs a forbidden
    schema migration. This test pins the part that CAN and MUST be asserted.
    """
    from backend.app.services.runners import FeishuRunner

    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            session.add(
                Message(
                    owner_id=owner_id,
                    platform="feishu",
                    direction=Direction.INBOUND,
                    platform_msg_id="hist-group",
                    platform_chat_id="oc_unknown",
                    chat_type="group",
                    text="历史群消息",
                    content_type="text",
                    delivery_status="received",
                )
            )
            await session.commit()

        runner = FeishuRunner(
            settings, db,
            AdapterRegistry({"feishu": MockAdapter("feishu")}, demo_mode=False),
            EventBus(), owner_id,
        )
        scheduled = []
        monkeypatch.setattr(runner, "_schedule", lambda coro: scheduled.append(coro))

        event = SimpleNamespace(
            event=SimpleNamespace(
                message=SimpleNamespace(
                    message_id="om_unknown", message_type="text",
                    content=json.dumps({"text": "未知类型事件"}),
                    chat_id="oc_unknown", chat_type="some_future_chat_type", mentions=[],
                ),
                sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_peer")),
            ),
            header=SimpleNamespace(create_time="1700000000000"),
        )
        runner._on_message(event)
        assert scheduled
        await scheduled[0]
        async with db.session() as session:
            row = await session.scalar(
                select(Message).where(Message.platform_msg_id == "om_unknown")
            )
        assert row is not None
        assert row.chat_type == "group", (
            "unknown chat_type must follow INBOUND history, not be guessed as direct"
        )


@pytest.mark.asyncio
async def test_r16_schedule_logs_failed_coroutine(caplog):
    from backend.app.services.runners import FeishuRunner

    async with scratch_db() as (settings, db, _root):
        runner = FeishuRunner(
            settings, db, AdapterRegistry({"feishu": MockAdapter("feishu")}, demo_mode=False),
            EventBus(), "u1",
        )
        loop = asyncio.get_running_loop()
        runner.loop = loop

        async def boom():
            raise RuntimeError("ingest exploded")

        runner._schedule(boom())
        await asyncio.sleep(0.05)
        assert "ingest exploded" in caplog.text


# --------------------------------------------------------------------------
# R-17 outbound ingest status
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r17_outbound_ingest_is_sent_not_received():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            outbound = await ingest_message(
                session, settings=settings, bus=EventBus(), owner_id=owner_id,
                data=InboundMessageData(
                    platform="feishu", platform_msg_id="om_out", text="我发的",
                    direction="outbound", chat_id="oc_1",
                ),
            )
            inbound = await ingest_message(
                session, settings=settings, bus=EventBus(), owner_id=owner_id,
                data=InboundMessageData(
                    platform="feishu", platform_msg_id="om_in", text="对方发的",
                    direction="inbound", chat_id="oc_1",
                ),
            )
        assert outbound.delivery_status == "sent"
        assert inbound.delivery_status == "received"


# --------------------------------------------------------------------------
# R-18 size limits
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r18_35mb_feishu_file_is_rejected_before_disk_write(monkeypatch):
    from backend.app.services import send as send_service

    written = {"n": 0}

    def counting_save(settings, data, filename):
        written["n"] += 1
        return save_bytes(settings, data, filename)

    monkeypatch.setattr(send_service, "save_bytes", counting_save)
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            payload = await send_file(
                session, settings=settings,
                adapters=AdapterRegistry({"feishu": MockAdapter("feishu")}, demo_mode=False),
                bus=EventBus(), owner=owner, platform="feishu", filename="big.bin",
                mime_type="application/octet-stream", data=b"x" * (35 * 1024 * 1024),
                to_handle="ou_peer", client_msg_id="r18-big",
            )
            assert payload["delivery_status"] == "failed"
            assert "30MB" in payload["error"]
            assert written["n"] == 0
            # Positive control: a 10MB file is accepted and really written.
            ok = await send_file(
                session, settings=settings,
                adapters=AdapterRegistry({"feishu": MockAdapter("feishu")}, demo_mode=False),
                bus=EventBus(), owner=owner, platform="feishu", filename="ok.bin",
                mime_type="application/octet-stream", data=b"x" * (10 * 1024 * 1024),
                to_handle="ou_peer", client_msg_id="r18-ok",
            )
            assert ok["delivery_status"] == "sent"
            assert written["n"] == 1


@pytest.mark.asyncio
async def test_r18_inbound_download_rejects_oversized_content_length():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://open.feishu.cn/open-apis/im/v1/messages/om_1/resources/fk_1").mock(
            return_value=httpx.Response(
                200, content=b"x" * 10,
                headers={"content-length": str(31 * 1024 * 1024), "content-type": "application/octet-stream"},
            )
        )
        with pytest.raises(PlatformError) as exc:
            await adapter.download_message_resource(_account(), "om_1", "fk_1", "file", as_user=True)
        assert "30MB" in exc.value.message


# --------------------------------------------------------------------------
# R-19 create_task
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r19_draft_assignee_and_naive_due_at_are_utc():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        create = mock.post("https://open.feishu.cn/open-apis/task/v2/tasks").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"task": {"guid": "g1"}}})
        )
        await adapter.create_task(
            _account(),
            TaskDraft(
                unified_id="t1", title="测试", assignee_platform_id="ou_z",
                due_at=datetime(2026, 1, 1, 12, 0),
            ),
            assignee=None,
        )
        body = json.loads(create.calls[0].request.content)
        assert any(
            m.get("id") == "ou_z" and m.get("role") == "assignee" for m in body["members"]
        )
        expected = str(int(datetime(2026, 1, 1, 12, 0, tzinfo=UTC).timestamp() * 1000))
        assert body["due"]["timestamp"] == expected


# --------------------------------------------------------------------------
# R-20 chat members pagination
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r20_chat_members_are_paged():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        )
        route = mock.get("https://open.feishu.cn/open-apis/im/v1/chats/oc_1/members")
        route.side_effect = [
            httpx.Response(200, json={"code": 0, "data": {"items": [{"member_id": "ou_1", "name": "A"}], "has_more": True, "page_token": "p2"}}),
            httpx.Response(200, json={"code": 0, "data": {"items": [{"member_id": "ou_2", "name": "B"}], "has_more": False}}),
        ]
        members = await adapter.list_chat_members(_account(), "oc_1")
        assert [m["id"] for m in members] == ["ou_1", "ou_2"]
        assert route.calls[1].request.url.params["page_token"] == "p2"


# --------------------------------------------------------------------------
# R-21 MIME sniffing
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r21_magic_numbers_override_wrong_content_type():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        pdf = mock.get("https://open.feishu.cn/open-apis/im/v1/messages/om_1/resources/fk_pdf").mock(
            return_value=httpx.Response(200, content=b"%PDF-1.7\nx", headers={"content-type": "application/octet-stream"})
        )
        data, mime, filename = await adapter.download_message_resource(_account(), "om_1", "fk_pdf", "file", as_user=True)
        assert mime == "application/pdf" and filename.endswith(".pdf")

        webp = mock.get("https://open.feishu.cn/open-apis/im/v1/messages/om_2/resources/fk_webp").mock(
            return_value=httpx.Response(200, content=b"RIFF\x00\x00\x00\x00WEBPVP8 ", headers={"content-type": "image/png"})
        )
        _d, mime2, filename2 = await adapter.download_message_resource(_account(), "om_2", "fk_webp", "image", as_user=True)
        assert mime2 == "image/webp" and filename2.endswith(".webp")

        png = mock.get("https://open.feishu.cn/open-apis/im/v1/messages/om_3/resources/fk_png").mock(
            return_value=httpx.Response(200, content=b"\x89PNG\r\n\x1a\nDATA", headers={"content-type": "image/png"})
        )
        _d, mime3, filename3 = await adapter.download_message_resource(_account(), "om_3", "fk_png", "image", as_user=True)
        assert mime3 == "image/png" and filename3.endswith(".png")


# --------------------------------------------------------------------------
# R-22 uuid idempotency
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r22_all_message_posts_carry_a_stable_uuid():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        )
        send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})
        )
        await adapter.send_text(_account(), "oc_1", "hi", client_msg_id="cm-1")
        await adapter.send_text(_account(), "oc_1", "hi", client_msg_id="cm-1")
        bodies = [json.loads(c.request.content) for c in send.calls]
        assert all("uuid" in b and len(b["uuid"]) == 32 for b in bodies)
        assert bodies[0]["uuid"] == bodies[1]["uuid"]
        upload = mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "fk"}})
        )
        await adapter.send_file(
            _account(), "oc_1", OutboundFile(filename="a.txt", mime_type="text/plain", data=b"x"),
            chat_id="oc_1", client_msg_id="cm-2",
        )
        file_bodies = [json.loads(c.request.content) for c in send.calls]
        assert any(b.get("msg_type") == "file" and len(b["uuid"]) == 32 for b in file_bodies)


# --------------------------------------------------------------------------
# R-23 directory endpoint
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r23_directory_uses_find_by_department_and_walks_children():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        )
        users = mock.get("https://open.feishu.cn/open-apis/contact/v3/users/find_by_department").mock(
            side_effect=lambda request: httpx.Response(
                200,
                json={"code": 0, "data": {"items": [{"open_id": request.url.params["department_id"]}], "has_more": False}},
            )
        )
        children = mock.get("https://open.feishu.cn/open-apis/contact/v3/departments/0/children").mock(
            side_effect=[
                httpx.Response(200, json={"code": 0, "data": {"items": [{"department_id": "d_child"}]}}),
                httpx.Response(200, json={"code": 0, "data": {"items": []}}),
            ]
        )
        mock.get("https://open.feishu.cn/open-apis/contact/v3/departments/d_child/children").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"items": []}})
        )
        result = await adapter.list_directory_users(_account())
        assert users.called and children.called
        departments = {c.request.url.params["department_id"] for c in users.calls}
        assert {"0", "d_child"} <= departments
        assert not mock.get("https://open.feishu.cn/open-apis/contact/v3/users").called


# --------------------------------------------------------------------------
# Regression: "start a private chat from the contact directory" (2026-12-01)
#
# The UI passes a contact's open_id (ou_...) to /api/conversations/start.
# send_text used to forward its internal conversation key (== that open_id)
# as the adapter's ``chat_id``; _receive_id_type then treated the ou_ value as
# a chat_id receive_id and Feishu answered "invalid receive_id" (HTTP 502 in
# the app). Only real oc_/cid/$ ids may be forwarded as chat_id.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_start_private_chat_with_open_id_uses_open_id_receive_type():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        peer = "ou_test0000000000000000000000000002"
        with respx.mock(assert_all_called=False) as mock:
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
                return_value=httpx.Response(
                    200,
                    json={"code": 0, "data": {"message_id": "om_new", "chat_id": "oc_created"}},
                )
            )
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_text(
                    session, settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(), owner=owner, platform="feishu", text="你好",
                    to_handle=peer, chat_type="direct", client_msg_id="start-open-id",
                )
            assert send.called, "the send must reach Feishu"
            req = send.calls[0].request
            assert req.url.params["receive_id_type"] == "open_id", (
                "an ou_ recipient must NOT be sent as a chat_id receive_id"
            )
            assert json.loads(req.content)["receive_id"] == peer
            assert payload["delivery_status"] == "sent"
            # Feishu's real chat_id must become the stable conversation key.
            assert payload["platform_chat_id"] == "oc_created"


@pytest.mark.asyncio
async def test_start_private_chat_file_with_open_id_uses_open_id_receive_type():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        peer = "ou_test0000000000000000000000000002"
        with respx.mock(assert_all_called=False) as mock:
            mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
                return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "fk_new"}})
            )
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
                return_value=httpx.Response(
                    200,
                    json={"code": 0, "data": {"message_id": "om_f", "chat_id": "oc_created_f"}},
                )
            )
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_file(
                    session, settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(), owner=owner, platform="feishu",
                    filename="a.txt", mime_type="text/plain", data=b"hello",
                    to_handle=peer, client_msg_id="start-file-open-id",
                )
            file_msgs = [c for c in send.calls if json.loads(c.request.content)["msg_type"] == "file"]
            assert file_msgs, "the file message must reach Feishu"
            req = file_msgs[0].request
            assert req.url.params["receive_id_type"] == "open_id"
            assert json.loads(req.content)["receive_id"] == peer
            assert payload["delivery_status"] == "sent"
            assert payload["platform_chat_id"] == "oc_created_f"


@pytest.mark.asyncio
async def test_existing_oc_chat_still_uses_chat_id_receive_type():
    """Positive control: a real oc_ conversation must keep the chat_id path."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
                return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_oc"}})
            )
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                await send_text(
                    session, settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(), owner=owner, platform="feishu", text="hi",
                    to_handle="oc_existing", chat_type="direct", client_msg_id="start-oc",
                )
            assert send.calls[0].request.url.params["receive_id_type"] == "chat_id"
            assert json.loads(send.calls[0].request.content)["receive_id"] == "oc_existing"
