"""WeCom media: MCP image/file ingestion + preview, and outbound image/file routing.

Root causes fixed here (verified against the live deployment 2026-12-18):

* Inbound: the MCP mirror only stored a placeholder text (``[图片]``). The
  ``chat_messages_list`` image message is
  ``{"msg_type": "image", "image": {"media_id": "..."}}`` and the bytes are
  only obtainable through the MCP tool ``message_files_get`` (inline base64 in
  ``media_item.file_path.content``). Nothing downloaded them, no FileRecord was
  created, so Relay could not preview the image. The dedupe id also hashed
  only (chat, sender, time, type, text) — two images in the same second
  collided and the second was dropped.
* Outbound: ``send_file`` used the intelligent robot only when
  ``WECOM_AIBOT_ONLY`` was on. On the live deployment it is off (and the
  personal bridge is off), so every WeCom image fell through to the
  application API with the group's opaque chat id in ``chatid`` — the app API
  only accepts app-created groups and answered ``82001 All touser & toparty &
  totag & ticket invalid``. Three outbound image rows failed that way. MCP
  ``message_send`` is text-only; images/files can only go as the robot (aibot
  WebSocket) or the application (app API, direct chats). The caption used to
  be sent BEFORE the file, so a failed file left an orphan caption.
"""
from __future__ import annotations

import asyncio
import base64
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
from backend.app.models import FileRecord, FileStatus, Message, PlatformAccount, User
from backend.app.platform.base import AccountContext, OutboundFile, PlatformError, SendResult
from backend.app.platform.registry import AdapterRegistry
from backend.app.platform.wecom import WeComAdapter
from backend.app.services import wecom_mcp
from backend.app.services.events import EventBus
from backend.app.services.files import ensure_ready
from backend.app.services.send import send_file
from backend.app.services.wecom_mcp_mirror import WeComMcpMirror
from backend.app.services.wecom_mcp_members import shared_directory

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"
# 1x1 PNG (decoded bytes start with the PNG magic so sniffing recognises it)
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_B64 = base64.b64encode(PNG_BYTES).decode()
GROUP_ID = "wrswjTestAAqbZ_tFrsNi5RS8ORRgMsDA"
SELF_OPAQUE = "woswjTestAAcL-7D4sGgPo_igiObks3Xg"
SHARK_OPAQUE = "woswjTestAARcgzpcDUokdER-qXLrbH1A"
MEDIA_ID = "S3Ew0nG_rO1Y5m4aSQByugBprml_S1vDtVynt6HCqcmL17rqfRPjiVgGViksnVaHNg8uH3b_Z3yd1BLYaY_i4w"


def _settings(root: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "database_url": f"sqlite+aiosqlite:///{(root / 'wecom-media.db').as_posix()}",
        "data_dir": root,
        "file_dir": root / "files",
        "frontend_dist": root / "dist",
        "demo_mode": False,
        "seed_demo": False,
        "enable_real_channels": False,
        "wecom_corp_id": "wwcorp",
        "wecom_secret": "secret",
        "wecom_agent_id": "1000002",
        "wecom_mcp_api_key": "KEY",
    }
    values.update(overrides)
    return Settings(**values)


@asynccontextmanager
async def env(**overrides: Any):
    root = SCRATCH / f"wecom-media-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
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
                    platform_user_id="TestUserA",
                    display_name="演示用户",
                )
            )
            await session.commit()
        yield settings, db, owner_id
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


def _media_payload(
    *,
    data: bytes = PNG_BYTES,
    media_id: str = MEDIA_ID,
    file_name: str = f"{MEDIA_ID}.jpeg",
    media_type: str = "image",
) -> dict[str, Any]:
    """The documented ``message_files_get`` inner result (live shape)."""
    return {
        "media_item": {
            "media_id": media_id,
            "file_name": file_name,
            "media_type": media_type,
            "file_path": {
                "content": base64.b64encode(data).decode(),
                "file_name": file_name,
            },
        },
        "errcode": 0,
        "errmsg": "ok",
    }


def _image_raw(*, send_time: str = "2026-12-18 16:33:21", media_id: str = MEDIA_ID) -> dict[str, Any]:
    return {
        "userid": SHARK_OPAQUE,
        "user_name": "测试庚",
        "send_time": send_time,
        "msg_type": "image",
        "image": {"media_id": media_id},
    }


def _mirror(settings: Settings, db: Database) -> WeComMcpMirror:
    return WeComMcpMirror(settings, db, AdapterRegistry({}, demo_mode=False), EventBus())


@pytest.fixture(autouse=True)
def _clean_directory():
    shared_directory().reset()
    yield
    shared_directory().reset()


# ---------------------------------------------------------------------------
# MCP media fetch helper
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_fetch_media_decodes_the_live_inner_shape(monkeypatch):
    settings = _settings(SCRATCH)
    seen: dict[str, Any] = {}

    async def fake_call(_settings, name, arguments=None):  # noqa: ANN001
        seen["name"] = name
        seen["arguments"] = arguments
        return _media_payload()

    monkeypatch.setattr(wecom_mcp, "call_tool", fake_call)
    media = await wecom_mcp.fetch_media(settings, MEDIA_ID)
    assert seen == {"name": "message_files_get", "arguments": {"media_id": MEDIA_ID}}
    assert media.data == PNG_BYTES
    assert media.filename == f"{MEDIA_ID}.jpeg"
    assert media.mime_type == "image/jpeg"
    assert media.media_type == "image"
    assert media.media_id == MEDIA_ID


@pytest.mark.asyncio
async def test_fetch_media_accepts_nested_type_key_and_data_url(monkeypatch):
    """Servers/fixtures may nest the payload under the media type; a data URL is fine."""
    settings = _settings(SCRATCH)

    async def fake_call(_settings, name, arguments=None):  # noqa: ANN001
        return {
            "image": {
                "file_name": "shot.png",
                "file_path": {"content": f"data:image/png;base64,{PNG_B64}"},
            }
        }

    monkeypatch.setattr(wecom_mcp, "call_tool", fake_call)
    media = await wecom_mcp.fetch_media(settings, MEDIA_ID)
    assert media.data == PNG_BYTES
    assert media.filename == "shot.png"
    assert media.mime_type == "image/png"


@pytest.mark.asyncio
async def test_fetch_media_reports_a_missing_body(monkeypatch):
    settings = _settings(SCRATCH)

    async def fake_call(_settings, name, arguments=None):  # noqa: ANN001
        return {"media_item": {"media_id": MEDIA_ID, "media_type": "image"}, "errcode": 0}

    monkeypatch.setattr(wecom_mcp, "call_tool", fake_call)
    with pytest.raises(PlatformError) as excinfo:
        await wecom_mcp.fetch_media(settings, MEDIA_ID)
    assert excinfo.value.code == "wecom_mcp_media_empty"


def test_media_file_key_roundtrip_and_foreign_keys():
    key = wecom_mcp.media_file_key(MEDIA_ID)
    assert key == f"wecom_mcp_media:{MEDIA_ID}"
    assert wecom_mcp.parse_media_file_key(key) == MEDIA_ID
    # Foreign keys (aibot URL, personal resource id, None) must not match.
    assert wecom_mcp.parse_media_file_key("https://example.invalid/f") == ""
    assert wecom_mcp.parse_media_file_key("res-1") == ""
    assert wecom_mcp.parse_media_file_key(None) == ""


def test_media_mime_hint_makes_an_image_previewable_before_bytes_exist():
    assert wecom_mcp.media_mime_hint("image", f"{MEDIA_ID}.jpeg") == "image/jpeg"
    assert wecom_mcp.media_mime_hint("image", "shot.png") == "image/png"
    assert wecom_mcp.media_mime_hint("image", "") == "image/jpeg"
    assert wecom_mcp.media_mime_hint("file", "report.pdf") == "application/pdf"
    assert wecom_mcp.media_mime_hint("file", "noext") == "application/octet-stream"


# ---------------------------------------------------------------------------
# Inbound: mirror stores the image as a FileRecord and keeps the media block
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_mirror_image_ingest_downloads_bytes_and_makes_previewable(monkeypatch):
    async with env() as (settings, db, owner_id):
        mirror = _mirror(settings, db)
        mirror._owner_id = owner_id
        mirror._self_id = SELF_OPAQUE
        mirror._chat_types[GROUP_ID] = "group"
        mirror._chat_names[GROUP_ID] = "群聊测试"

        fetched: list[str] = []

        async def fake_fetch(_settings, media_id):  # noqa: ANN001
            fetched.append(media_id)
            return wecom_mcp.McpMedia(
                media_id=media_id,
                filename=f"{media_id}.jpeg",
                mime_type="image/jpeg",
                media_type="image",
                data=PNG_BYTES,
            )

        monkeypatch.setattr(wecom_mcp, "fetch_media", fake_fetch)
        await mirror._ingest_one(GROUP_ID, _image_raw())

        assert fetched == [MEDIA_ID]
        async with db.session() as session:
            message = (await session.scalars(select(Message))).one()
            assert message.content_type == "image"
            assert message.text == "[图片]"
            assert message.direction == "inbound"
            raw = json.loads(message.raw_json)
            assert raw["image"] == {"media_id": MEDIA_ID}
            record = (await session.scalars(select(FileRecord))).one()
            assert record.message_id == message.id
            assert record.platform == "wecom"
            assert record.download_status == FileStatus.READY
            assert record.storage_key
            # Ingest stores the declared mime (from the media filename); the
            # lazy-retry path sniffs the bytes. Either way it is image/*.
            assert record.mime_type == "image/jpeg"
            assert record.size_bytes == len(PNG_BYTES)
            assert record.platform_file_key == f"wecom_mcp_media:{MEDIA_ID}"
            # The bytes are on disk under file_dir — /api/files/{id}/content
            # serves the storage_key, so a preview can actually load.
            stored = settings.file_dir / record.storage_key
            assert stored.exists()
            assert stored.read_bytes() == PNG_BYTES
            # File payload marks it previewable (image/* mime).
            assert record.mime_type.startswith("image/")


@pytest.mark.asyncio
async def test_mirror_image_download_failure_keeps_retryable_pending(monkeypatch):
    async with env() as (settings, db, owner_id):
        mirror = _mirror(settings, db)
        mirror._owner_id = owner_id
        mirror._self_id = SELF_OPAQUE
        mirror._chat_types[GROUP_ID] = "group"

        async def failing_fetch(_settings, media_id):  # noqa: ANN001
            raise PlatformError("media gone", code="wecom_mcp_media_empty")

        monkeypatch.setattr(wecom_mcp, "fetch_media", failing_fetch)
        await mirror._ingest_one(GROUP_ID, _image_raw())
        async with db.session() as session:
            record = (await session.scalars(select(FileRecord))).one()
            assert record.download_status == FileStatus.PENDING
            assert record.storage_key is None
            # Still image/* so MessageItem renders the preview slot / retry.
            assert record.mime_type == "image/jpeg"
            assert record.platform_file_key == f"wecom_mcp_media:{MEDIA_ID}"


@pytest.mark.asyncio
async def test_mirror_two_images_in_same_second_both_survive(monkeypatch):
    """Two images at the same send_time must not collide on the dedupe id."""
    async with env() as (settings, db, owner_id):
        mirror = _mirror(settings, db)
        mirror._owner_id = owner_id
        mirror._self_id = SELF_OPAQUE
        mirror._chat_types[GROUP_ID] = "group"

        async def fake_fetch(_settings, media_id):  # noqa: ANN001
            return wecom_mcp.McpMedia(
                media_id=media_id,
                filename=f"{media_id}.jpeg",
                mime_type="image/jpeg",
                media_type="image",
                data=PNG_BYTES,
            )

        monkeypatch.setattr(wecom_mcp, "fetch_media", fake_fetch)
        await mirror._ingest_one(GROUP_ID, _image_raw(media_id="media-A"))
        await mirror._ingest_one(GROUP_ID, _image_raw(media_id="media-B"))
        async with db.session() as session:
            messages = (await session.scalars(select(Message))).all()
            assert len(messages) == 2, "second image in the same second was dropped"
            ids = {m.platform_msg_id for m in messages}
            assert len(ids) == 2
            records = (await session.scalars(select(FileRecord))).all()
            assert len(records) == 2


def test_stable_id_includes_media_id_but_text_ids_stay_unchanged():
    mirror = _mirror(_settings(SCRATCH), db=None)  # type: ignore[arg-type]
    raw = {"userid": "u", "send_time": "2026-12-18 16:33:21", "msg_type": "image"}
    with_media = dict(raw, image={"media_id": "media-A"})
    same_text_a = mirror._stable_id("chat", with_media, "[图片]")
    same_text_b = mirror._stable_id("chat", dict(raw, image={"media_id": "media-B"}), "[图片]")
    assert same_text_a != same_text_b
    # Reproduces the pre-media formula exactly: legacy rows are recognised.
    text_raw = {"userid": "u", "send_time": "2026-12-18 16:33:21", "msg_type": "text"}
    assert mirror._stable_id("chat", text_raw, "你好") == mirror._stable_id_legacy(
        "chat", text_raw, "你好"
    )


@pytest.mark.asyncio
async def test_mirror_upgrades_a_legacy_image_row_instead_of_duplicating(monkeypatch):
    """A row mirrored before media ids were kept gets the media + FileRecord."""
    async with env() as (settings, db, owner_id):
        mirror = _mirror(settings, db)
        mirror._owner_id = owner_id
        mirror._self_id = SELF_OPAQUE
        mirror._chat_types[GROUP_ID] = "group"
        raw = _image_raw()
        legacy_id = mirror._stable_id_legacy(GROUP_ID, raw, "[图片]")
        # Existing legacy row: no media block, no attachment.
        async with db.session() as session:
            session.add(
                Message(
                    owner_id=owner_id,
                    platform="wecom",
                    direction="inbound",
                    platform_msg_id=legacy_id,
                    platform_chat_id=GROUP_ID,
                    chat_type="group",
                    content_type="image",
                    text="[图片]",
                    raw_json=json.dumps(
                        {
                            "mcp_chat_id": GROUP_ID,
                            "mirror": True,
                            "source": "wecom_mcp",
                            "userid": SHARK_OPAQUE,
                            "user_name": "测试庚",
                            "send_time": raw["send_time"],
                            "msg_type": "image",
                        }
                    ),
                )
            )
            await session.commit()

        async def fake_fetch(_settings, media_id):  # noqa: ANN001
            return wecom_mcp.McpMedia(
                media_id=media_id,
                filename=f"{media_id}.jpeg",
                mime_type="image/jpeg",
                media_type="image",
                data=PNG_BYTES,
            )

        monkeypatch.setattr(wecom_mcp, "fetch_media", fake_fetch)
        await mirror._ingest_one(GROUP_ID, raw)

        async with db.session() as session:
            messages = (await session.scalars(select(Message))).all()
            assert len(messages) == 1, "legacy row must be upgraded, not duplicated"
            upgraded = messages[0]
            assert upgraded.platform_msg_id == mirror._stable_id(GROUP_ID, raw, "[图片]")
            assert json.loads(upgraded.raw_json)["image"] == {"media_id": MEDIA_ID}
            record = (await session.scalars(select(FileRecord))).one()
            assert record.download_status == FileStatus.READY
            assert record.message_id == upgraded.id

        # A second poll of the same message is now a plain duplicate.
        await mirror._ingest_one(GROUP_ID, raw)
        async with db.session() as session:
            assert len((await session.scalars(select(Message))).all()) == 1
            assert len((await session.scalars(select(FileRecord))).all()) == 1


# ---------------------------------------------------------------------------
# Lazy retry: files.ensure_ready / adapter.download_file for MCP media
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_ensure_ready_retries_wecom_mcp_media(monkeypatch):
    async with env() as (settings, db, owner_id):
        async with db.session() as session:
            message = Message(
                owner_id=owner_id,
                platform="wecom",
                direction="inbound",
                platform_msg_id="mcp-img-1",
                platform_chat_id=GROUP_ID,
                chat_type="group",
                content_type="image",
                text="[图片]",
            )
            session.add(message)
            await session.flush()
            record = FileRecord(
                owner_id=owner_id,
                message_id=message.id,
                platform="wecom",
                platform_file_key=f"wecom_mcp_media:{MEDIA_ID}",
                filename=f"wecom-image-{MEDIA_ID[:12]}",
                mime_type="image/jpeg",
                download_status=FileStatus.PENDING,
            )
            session.add(record)
            await session.commit()
            record_id = record.id

        async def fake_fetch(_settings, media_id):  # noqa: ANN001
            return wecom_mcp.McpMedia(
                media_id=media_id,
                filename=f"{media_id}.jpeg",
                mime_type="image/jpeg",
                media_type="image",
                data=PNG_BYTES,
            )

        monkeypatch.setattr(wecom_mcp, "fetch_media", fake_fetch)
        async with db.session() as session:
            record = await session.get(FileRecord, record_id)
            path = await ensure_ready(
                session,
                settings=settings,
                adapters=AdapterRegistry({}, demo_mode=False),
                file=record,
            )
            assert record.download_status == FileStatus.READY
            assert record.storage_key
            assert record.mime_type == "image/png"  # sniffed
            assert path.exists() and path.read_bytes() == PNG_BYTES


@pytest.mark.asyncio
async def test_adapter_download_file_handles_the_mcp_media_key(monkeypatch):
    settings = _settings(SCRATCH)
    adapter = WeComAdapter(settings)
    calls: list[str] = []

    async def fake_fetch(_settings, media_id):  # noqa: ANN001
        calls.append(media_id)
        return wecom_mcp.McpMedia(
            media_id=media_id,
            filename="x.jpeg",
            mime_type="image/jpeg",
            media_type="image",
            data=PNG_BYTES,
        )

    monkeypatch.setattr(wecom_mcp, "fetch_media", fake_fetch)
    file = FileRecord(
        owner_id="u1",
        platform="wecom",
        platform_file_key=f"wecom_mcp_media:{MEDIA_ID}",
        filename="x.jpeg",
        mime_type="image/jpeg",
    )
    data = await adapter.download_file(
        AccountContext(platform="wecom", user_id="u1", platform_user_id="TestUserA"), file
    )
    assert calls == [MEDIA_ID]
    assert data == PNG_BYTES


# ---------------------------------------------------------------------------
# Outbound: routing
# ---------------------------------------------------------------------------
class _Aibot:
    """Records every send_media call; mirrors WeComRunner.send_media's signature."""

    def __init__(self, fail: PlatformError | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    async def send_media(
        self, chat_id: str, data: bytes, mime: str, filename: str, *, chat_type: str | None = None
    ) -> None:
        if self.fail is not None:
            raise self.fail
        self.calls.append(
            {"chat_id": chat_id, "mime": mime, "filename": filename, "chat_type": chat_type}
        )

    async def send_to_chat(self, chat_id: str, text: str) -> None:
        self.calls.append({"chat_id": chat_id, "text": text})


def _account() -> AccountContext:
    return AccountContext(platform="wecom", user_id="u1", platform_user_id="TestUserA")


def _outbound_image() -> OutboundFile:
    return OutboundFile(filename="shot.png", mime_type="image/png", data=PNG_BYTES)


@pytest.mark.asyncio
async def test_group_image_uses_the_aibot_not_the_app_api():
    """The 82001 regression: a group opaque id must never go to /message/send."""
    adapter = WeComAdapter(_settings(SCRATCH))
    aibot = _Aibot()
    adapter.bind_aibot(aibot)

    async def must_not_call_token(self):  # noqa: ANN001
        raise AssertionError("the app API cannot post to a normal group")

    adapter._access_token = must_not_call_token  # type: ignore[method-assign]
    result = await adapter.send_file(
        _account(),
        GROUP_ID,
        _outbound_image(),
        chat_id=GROUP_ID,
        chat_type="group",
    )
    assert result.raw["channel"] == "aibot"
    assert aibot.calls == [
        {
            "chat_id": GROUP_ID,
            "mime": "image/png",
            "filename": "shot.png",
            "chat_type": "group",
        }
    ]


@pytest.mark.asyncio
async def test_group_image_without_aibot_explains_why():
    adapter = WeComAdapter(_settings(SCRATCH))
    with pytest.raises(PlatformError) as excinfo:
        await adapter.send_file(
            _account(), GROUP_ID, _outbound_image(), chat_id=GROUP_ID, chat_type="group"
        )
    assert "机器人" in excinfo.value.message
    assert excinfo.value.code == "capability_error" or isinstance(excinfo.value, PlatformError)


@pytest.mark.asyncio
async def test_direct_image_uses_the_application_api_as_touser():
    adapter = WeComAdapter(_settings(SCRATCH))
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
            return_value=httpx.Response(
                200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200}
            )
        )
        upload = mock.post("https://qyapi.weixin.qq.com/cgi-bin/media/upload").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "media_id": "media-img"})
        )
        send = mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "msgid": "wx-img-1"})
        )
        result = await adapter.send_file(_account(), "TestUserA", _outbound_image())
    assert result.platform_msg_id == "wx-img-1"
    assert result.raw["channel"] == "wecom_app"
    assert upload.calls[0].request.url.params["type"] == "image"
    body = json.loads(send.calls[0].request.content)
    assert body["msgtype"] == "image"
    assert body["image"]["media_id"] == "media-img"
    assert body["touser"] == "TestUserA"
    assert "chatid" not in body


@pytest.mark.asyncio
async def test_direct_file_uses_type_file():
    adapter = WeComAdapter(_settings(SCRATCH))
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
            return_value=httpx.Response(
                200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200}
            )
        )
        upload = mock.post("https://qyapi.weixin.qq.com/cgi-bin/media/upload").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "media_id": "media-file"})
        )
        send = mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "msgid": "wx-f-1"})
        )
        result = await adapter.send_file(
            _account(),
            "TestUserA",
            OutboundFile(filename="report.pdf", mime_type="application/pdf", data=b"%PDF-1.4"),
        )
    assert result.platform_msg_id == "wx-f-1"
    assert upload.calls[0].request.url.params["type"] == "file"
    body = json.loads(send.calls[0].request.content)
    assert body["msgtype"] == "file"
    assert body["file"]["media_id"] == "media-file"


@pytest.mark.asyncio
async def test_direct_image_falls_back_to_aibot_when_app_api_fails():
    adapter = WeComAdapter(_settings(SCRATCH))
    aibot = _Aibot()
    adapter.bind_aibot(aibot)
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
            return_value=httpx.Response(
                200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200}
            )
        )
        mock.post("https://qyapi.weixin.qq.com/cgi-bin/media/upload").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "media_id": "m1"})
        )
        mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
            return_value=httpx.Response(
                200, json={"errcode": 60020, "errmsg": "not allow to access from your ip"}
            )
        )
        result = await adapter.send_file(_account(), "TestUserA", _outbound_image())
    assert result.raw["channel"] == "aibot"
    assert aibot.calls and aibot.calls[0]["chat_id"] == "TestUserA"
    assert aibot.calls[0]["chat_type"] == "direct"


@pytest.mark.asyncio
async def test_aibot_only_uses_the_aibot_for_direct_and_group():
    adapter = WeComAdapter(_settings(SCRATCH, wecom_aibot_only=True))
    aibot = _Aibot()
    adapter.bind_aibot(aibot)
    await adapter.send_file(_account(), "TestUserA", _outbound_image())
    await adapter.send_file(
        _account(), GROUP_ID, _outbound_image(), chat_id=GROUP_ID, chat_type="group"
    )
    assert [c["chat_type"] for c in aibot.calls] == ["direct", "group"]


@pytest.mark.asyncio
async def test_caption_is_sent_after_the_file_and_a_caption_failure_does_not_fail_the_file():
    adapter = WeComAdapter(_settings(SCRATCH))
    aibot = _Aibot()
    adapter.bind_aibot(aibot)
    order: list[str] = []

    async def fake_send_text(account, to_platform_id, text, mentions=None):  # noqa: ANN001
        order.append(f"caption:{to_platform_id}:{text}")
        raise PlatformError("caption rejected", code="wecom_mcp_500")

    async def fake_send_media(chat_id, data, mime, filename, *, chat_type=None):  # noqa: ANN001
        order.append(f"file:{chat_id}:{chat_type}")

    aibot.send_media = fake_send_media  # type: ignore[method-assign]
    adapter.send_text = fake_send_text  # type: ignore[method-assign]
    result = await adapter.send_file(
        _account(),
        GROUP_ID,
        _outbound_image(),
        text="看图",
        chat_id=GROUP_ID,
        chat_type="group",
    )
    assert order == [f"file:{GROUP_ID}:group", f"caption:{GROUP_ID}:看图"]
    assert result.raw["channel"] == "aibot"
    assert "caption_error" in result.raw
    assert "caption_message_id" not in result.raw


@pytest.mark.asyncio
async def test_caption_after_file_records_the_caption_id():
    adapter = WeComAdapter(_settings(SCRATCH))
    aibot = _Aibot()
    adapter.bind_aibot(aibot)

    async def fake_send_text(account, to_platform_id, text, mentions=None):  # noqa: ANN001
        return SendResult(platform_msg_id="mcp-cap-1", raw={"channel": "wecom_mcp"})

    adapter.send_text = fake_send_text  # type: ignore[method-assign]
    result = await adapter.send_file(
        _account(),
        GROUP_ID,
        _outbound_image(),
        text="看图",
        chat_id=GROUP_ID,
        chat_type="group",
    )
    assert result.raw["caption_message_id"] == "mcp-cap-1"
    assert result.raw["caption_channel"] == "wecom_mcp"


@pytest.mark.asyncio
async def test_send_service_passes_chat_type_to_the_wecom_adapter():
    """send.py must tell the adapter whether the target is a group."""
    async with env(wecom_aibot_only=False) as (settings, db, owner_id):
        seen: dict[str, Any] = {}

        class _Adapter(WeComAdapter):
            async def send_file(self, account, to_platform_id, file, text=None, **kwargs):  # noqa: ANN001
                seen.update(kwargs)
                seen["to_platform_id"] = to_platform_id
                return SendResult(platform_msg_id="m1", raw={"channel": "aibot"})

        adapter = _Adapter(settings)
        adapter.bind_aibot(_Aibot())
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            payload = await send_file(
                session,
                settings=settings,
                adapters=AdapterRegistry({"wecom": adapter}, demo_mode=False),
                bus=EventBus(),
                owner=owner,
                platform="wecom",
                filename="shot.png",
                mime_type="image/png",
                data=PNG_BYTES,
                chat_id=GROUP_ID,
                to_handle=GROUP_ID,
                chat_type="group",
                client_msg_id="wecom-media-chat-type",
            )
        assert payload["delivery_status"] == "sent"
        assert seen.get("chat_type") == "group"
        assert seen.get("chat_id") == GROUP_ID


# ---------------------------------------------------------------------------
# Runner: aibot send_media carries the chat_type hint and wraps SDK errors
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_runner_send_media_sends_chat_type_hint():
    from backend.app.services.runners import WeComRunner

    runner = WeComRunner(_settings(SCRATCH), db=None, adapters=None, bus=None, owner_id="o1")  # type: ignore[arg-type]
    sent: list[dict[str, Any]] = []

    class _Client:
        async def upload_media(self, data, *, type, filename):  # noqa: A002, ANN001
            return {"media_id": "m-1", "type": type}

        async def send_message(self, chatid, body):  # noqa: ANN001
            sent.append({"chatid": chatid, "body": body})

    runner.client = _Client()
    await runner.send_media(GROUP_ID, PNG_BYTES, "image/png", "shot.png", chat_type="group")
    assert sent == [
        {"chatid": GROUP_ID, "body": {"msgtype": "image", "image": {"media_id": "m-1"}, "chat_type": 2}}
    ]
    await runner.send_media("TestUserA", b"hello", "text/plain", "a.txt", chat_type="direct")
    assert sent[-1]["body"]["msgtype"] == "file"
    assert sent[-1]["body"]["chat_type"] == 1


@pytest.mark.asyncio
async def test_runner_send_media_wraps_sdk_errors_as_platform_error():
    from backend.app.services.runners import WeComRunner

    runner = WeComRunner(_settings(SCRATCH), db=None, adapters=None, bus=None, owner_id="o1")  # type: ignore[arg-type]

    class _Client:
        async def upload_media(self, data, *, type, filename):  # noqa: A002, ANN001
            raise RuntimeError("Reply ack error: errcode=40008, errmsg=invalid message type")

    runner.client = _Client()
    with pytest.raises(PlatformError) as excinfo:
        await runner.send_media(GROUP_ID, PNG_BYTES, "image/png", "shot.png", chat_type="group")
    assert excinfo.value.code == "wecom_aibot_media_send_failed"


@pytest.mark.asyncio
async def test_runner_send_media_offline_without_client():
    from backend.app.services.runners import WeComRunner

    runner = WeComRunner(_settings(SCRATCH), db=None, adapters=None, bus=None, owner_id="o1")  # type: ignore[arg-type]
    with pytest.raises(PlatformError) as excinfo:
        await runner.send_media(GROUP_ID, PNG_BYTES, "image/png", "shot.png", chat_type="group")
    assert excinfo.value.code == "wecom_aibot_offline"
