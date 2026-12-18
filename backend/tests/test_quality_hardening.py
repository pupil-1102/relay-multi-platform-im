"""Regression tests for the 2026-12-01 quality-hardening pass.

These pin down the failure modes found by the two code audits: mislabelled
WeCom group sends, file sends losing their conversation key, group replies
falling back to a member's private chat, half-configured personal bridges,
and cancelled sends leaving a message stuck in ``pending``.
"""
from __future__ import annotations

import asyncio
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import Direction, Message, PlatformAccount, User
from backend.app.platform.base import MessageRef, PlatformError, SendResult
from backend.app.platform.registry import AdapterRegistry
from backend.app.platform.wecom import WeComAdapter
from backend.app.services.events import EventBus
from backend.app.services.send import send_file, send_text, wecom_personal_ready

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"


def _root() -> Path:
    path = SCRATCH / f"quality-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


@asynccontextmanager
async def env(**overrides: Any):
    root = _root()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(root / 'app.db').as_posix()}",
        data_dir=root,
        file_dir=root / "files",
        demo_mode=False,
        seed_demo=False,
        **overrides,
    )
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
                )
            )
            await session.commit()
            owner_id = owner.id
        yield settings, db, owner_id
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


class RecordingAdapter:
    """Minimal adapter that records how send_text / send_file were called."""

    platform = "wecom"

    def __init__(self) -> None:
        self.text_calls: list[dict[str, Any]] = []
        self.file_calls: list[dict[str, Any]] = []

    async def send_text(
        self, account, to_platform_id: str, text: str, mentions=None
    ) -> SendResult:
        self.text_calls.append(
            {"to": to_platform_id, "text": text, "mentions": mentions}
        )
        return SendResult(platform_msg_id="msg-1", raw={})

    async def send_file(self, account, to_platform_id: str, file, text=None, **kw) -> SendResult:
        self.file_calls.append(
            {
                "to": to_platform_id,
                "filename": file.filename,
                "text": text,
                "chat_id": kw.get("chat_id"),
                "as_user": kw.get("as_user"),
            }
        )
        return SendResult(platform_msg_id="file-1", raw={})


async def _seed_group_history(db: Database, owner_id: str, chat_id: str) -> None:
    async with db.session() as session:
        session.add(
            Message(
                owner_id=owner_id,
                platform="wecom",
                direction=Direction.INBOUND,
                platform_msg_id=f"hist-{chat_id}",
                platform_chat_id=chat_id,
                chat_type="group",
                sender_platform_id="someone",
                sender_name="群成员",
                content_type="text",
                text="历史消息",
                delivery_status="received",
            )
        )
        await session.commit()


async def test_wecom_group_send_uses_history_chat_type_and_key():
    """A WeCom group handle must not be guessed as a direct chat."""
    async with env() as (settings, db, owner_id):
        group = "group-abc"
        await _seed_group_history(db, owner_id, group)
        adapter = RecordingAdapter()
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            payload = await send_text(
                session,
                settings=settings,
                adapters=AdapterRegistry({"wecom": adapter}, demo_mode=False),
                bus=EventBus(),
                owner=owner,
                platform="wecom",
                text="群消息",
                to_handle=group,
            )
        assert payload["chat_type"] == "group"
        assert payload["platform_chat_id"] == group


async def test_send_file_keeps_conversation_key_and_passes_chat_id():
    """A direct file send must land in the inbox and tell the adapter its chat."""
    async with env() as (settings, db, owner_id):
        adapter = RecordingAdapter()
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            payload = await send_file(
                session,
                settings=settings,
                adapters=AdapterRegistry({"wecom": adapter}, demo_mode=False),
                bus=EventBus(),
                owner=owner,
                platform="wecom",
                filename="a.txt",
                mime_type="text/plain",
                data=b"hello",
                to_handle="zhangsan",
                chat_type="direct",
            )
        assert payload["platform_chat_id"] == "zhangsan"
        assert adapter.file_calls[0]["chat_id"] == "zhangsan"


async def test_wecom_group_reply_without_chat_id_is_rejected():
    """Group replies must not silently degrade into a member's private chat."""
    settings = Settings(
        _env_file=None,
        wecom_personal_enabled=True,
        wecom_personal_base_url="http://bridge.test",
        wecom_personal_token="token",
    )
    adapter = WeComAdapter(settings)
    ref = MessageRef(
        id="m1",
        platform="wecom",
        platform_msg_id="sc:1",
        chat_id=None,
        chat_type="group",
        sender_platform_id="lisi",
        source_raw={},
    )
    try:
        await adapter.reply_text(None, ref, "收到")
        assert False, "expected PlatformError"
    except PlatformError as exc:
        assert exc.code == "wecom_reply_chat_missing"


def test_wecom_personal_ready_requires_full_configuration():
    """The flag alone must not route sends into an unusable bridge."""
    base = Settings(
        _env_file=None,
        wecom_personal_enabled=True,
        wecom_personal_base_url="",
        wecom_personal_token="",
    )
    assert wecom_personal_ready(base) is False
    full = Settings(
        _env_file=None,
        wecom_personal_enabled=True,
        wecom_personal_base_url="http://bridge.test",
        wecom_personal_token="token",
    )
    assert wecom_personal_ready(full) is True


async def test_cancelled_send_does_not_leave_pending_message():
    """CancelledError is a BaseException; the pending row must be closed."""

    class CancellingAdapter(RecordingAdapter):
        async def send_text(self, account, to_platform_id, text, mentions=None):
            raise asyncio.CancelledError()

    async with env() as (settings, db, owner_id):
        adapter = CancellingAdapter()
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            try:
                await send_text(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"wecom": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="wecom",
                    text="会被取消",
                    to_handle="zhangsan",
                    chat_type="direct",
                    client_msg_id="cancelled-1",
                )
                assert False, "expected CancelledError"
            except asyncio.CancelledError:
                pass
        async with db.session() as session:
            row = await session.scalar(
                select(Message).where(Message.client_msg_id == "cancelled-1")
            )
        assert row is not None
        assert row.delivery_status == "failed"
        assert "取消" in (row.error or "")


# --------------------------------------------------------------------------
# P1-4: PlatformError.code reached neither the payload nor the caller.
#
# The code is carried as a "[code]" prefix on Message.error (no migration) and
# parsed back into a structured ``error_code``. The API keeps a STRING detail:
# frontend/src/api.ts:52-53 only parses a string or an array of {msg}.
# --------------------------------------------------------------------------
class _FailingAdapter(RecordingAdapter):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    async def send_text(self, account, to_platform_id, text, mentions=None):
        raise self._error

    async def send_file(self, account, to_platform_id, file, text=None, **kw):
        raise self._error


async def _send_and_capture(adapter: RecordingAdapter, *, text: str = "hello"):
    async with env() as (settings, db, owner_id):
        async with db.session() as session:
            owner = await session.get(User, owner_id)
            return await send_text(
                session,
                settings=settings,
                adapters=AdapterRegistry({"wecom": adapter}, demo_mode=False),
                bus=EventBus(),
                owner=owner,
                platform="wecom",
                text=text,
                to_handle="zhangsan",
                chat_type="direct",
            )


async def test_failed_send_exposes_the_error_code():
    """P1-4 ①: the code is both prefixed on error and extracted as error_code."""
    payload = await _send_and_capture(
        _FailingAdapter(PlatformError("钉钉 401", code="dingtalk_401"))
    )
    assert payload["delivery_status"] == "failed"
    assert payload["error"].startswith("[dingtalk_401]")
    assert payload["error_code"] == "dingtalk_401"


# --------------------------------------------------------------------------
# P1-5 (send layer): a failure must never render as an empty error.
# --------------------------------------------------------------------------
async def test_empty_exception_text_still_produces_an_error():
    """P1-5 ③: ``str(RuntimeError())`` is "" — the class name must be used."""
    payload = await _send_and_capture(_FailingAdapter(RuntimeError()))
    assert payload["delivery_status"] == "failed"
    assert payload["error"] == "RuntimeError"


async def test_empty_platform_error_message_still_produces_an_error():
    """A PlatformError("") must not yield "[code] " with nothing after it."""
    payload = await _send_and_capture(_FailingAdapter(PlatformError("", code="wecom_x")))
    assert payload["delivery_status"] == "failed"
    assert payload["error"].startswith("[wecom_x] ")
    assert payload["error"].strip() != "[wecom_x]"
    assert payload["error_code"] == "wecom_x"


async def test_legacy_error_without_a_prefix_has_no_error_code():
    """P1-4 ②: pre-existing rows (no prefix) report ``error_code: None``."""
    from backend.app.services.payloads import message_payload

    row = Message(
        id="m-legacy",
        owner_id="owner",
        platform="wecom",
        direction=Direction.OUTBOUND,
        content_type="text",
        text="x",
        delivery_status="failed",
        error="旧的错误文案，没有前缀",
        created_at=None,
    )
    payload = message_payload(row)
    assert payload["error_code"] is None
    assert payload["error"] == "旧的错误文案，没有前缀"


async def test_not_logged_in_code_survives_the_prefix():
    """P1-4 ④: a namespaced code with underscores round-trips unchanged."""
    payload = await _send_and_capture(
        _FailingAdapter(
            PlatformError("dws 未登录", code="dingtalk_dws_not_logged_in")
        )
    )
    assert payload["error_code"] == "dingtalk_dws_not_logged_in"


async def test_send_api_returns_a_string_detail_with_the_code(
    auth_client,
):
    """P1-4 ③: 502 detail stays a STRING (frontend compatibility) with the code."""
    from backend.app.platform.base import PlatformError as PE
    import backend.app.api.send as send_api

    async def boom(*args, **kwargs):
        raise PE("钉钉接口失败 HTTP 401", code="dingtalk_401")

    original = send_api.send_text
    send_api.send_text = boom
    try:
        response = await auth_client.post(
            "/api/send",
            json={
                "platform": "wecom",
                "text": "hi",
                "to_handle": "zhangsan",
                "chat_type": "direct",
            },
        )
    finally:
        send_api.send_text = original
    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str), "the frontend only parses string detail"
    assert detail.startswith("[dingtalk_401]")


# --------------------------------------------------------------------------
# P1-8(a): PlatformAccount.status="expired" was invisible to every endpoint.
# --------------------------------------------------------------------------
async def test_platforms_status_exposes_account_expiry(auth_client, app):
    """P1-8(a) ①: an expired account is flagged ``needs_reauth``."""
    from backend.app.models import PlatformAccount as PA

    async with app.state.db.session() as session:
        owner = await session.scalar(select(User))
        account = await session.scalar(
            select(PA).where(PA.user_id == owner.id, PA.platform == "wecom")
        )
        account.status = "expired"
        await session.commit()

    response = await auth_client.get("/api/platforms/status")
    assert response.status_code == 200, response.text
    body = response.json()
    row = next(item for item in body["accounts"] if item["platform"] == "wecom")
    assert row["status"] == "expired"
    assert row["needs_reauth"] is True


async def test_platforms_status_marks_a_healthy_account_as_fine(auth_client, app):
    """P1-8(a) ②: connected + future expiry → needs_reauth is False."""
    from datetime import UTC, datetime, timedelta

    from backend.app.models import PlatformAccount as PA

    async with app.state.db.session() as session:
        owner = await session.scalar(select(User))
        account = await session.scalar(
            select(PA).where(PA.user_id == owner.id, PA.platform == "wecom")
        )
        account.status = "connected"
        account.token_expires_at = datetime.now(UTC) + timedelta(hours=2)
        await session.commit()

    response = await auth_client.get("/api/platforms/status")
    row = next(
        item for item in response.json()["accounts"] if item["platform"] == "wecom"
    )
    assert row["needs_reauth"] is False
    assert row["expires_at"]


async def test_platforms_status_never_leaks_tokens(auth_client):
    """P1-8(a) ③: the new block must not expose token material."""
    response = await auth_client.get("/api/platforms/status")
    body = response.json()
    assert "accounts" in body
    allowed = {"platform", "status", "expires_at", "needs_reauth"}
    for row in body["accounts"]:
        assert set(row) == allowed, f"unexpected account keys: {set(row) - allowed}"
    serialized = response.text
    assert "access_token" not in serialized
    assert "refresh_token" not in serialized
