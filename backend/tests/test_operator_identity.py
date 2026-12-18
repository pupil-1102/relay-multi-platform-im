"""Regression tests: every send speaks as the operator, not the bot.

Product requirement (2026-12-03): private chats AND group chats must both go
out under the signed-in operator's identity, on Feishu and DingTalk alike.

Feishu uses the user_access_token; DingTalk uses the ``dws`` CLI user session.
These tests assert the identity actually chosen on each path, and include a
mutation-friendly positive control (bot fallback must still be reachable when
``GROUP_SEND_AS_USER=false``).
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

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import PlatformAccount, User
from backend.app.platform.base import AccountContext, MessageRef, OutboundFile, PlatformError, SendResult
from backend.app.platform.dingtalk import DingTalkAdapter
from backend.app.platform.feishu import FeishuAdapter
from backend.app.platform.registry import AdapterRegistry
from backend.app.security import encrypt_secret
from backend.app.services.events import EventBus
from backend.app.services.send import send_file, send_text

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        dingtalk_client_id="ding_test",
        dingtalk_client_secret="secret",
        dingtalk_robot_code="robot_test",
        dingtalk_dws_command="dws-test",
        **overrides,
    )


def _feishu_account(token: str | None = "user-token") -> AccountContext:
    return AccountContext(
        platform="feishu",
        user_id="user-1",
        platform_user_id="ou_1",
        display_name="测试用户",
        access_token=token,
    )


def _dingtalk_account() -> AccountContext:
    return AccountContext(
        platform="dingtalk",
        user_id="user-1",
        platform_user_id="staff_1",
        union_id="union_1",
        display_name="测试用户",
    )


@asynccontextmanager
async def scratch_db(**settings_overrides):
    root = SCRATCH / f"group-identity-{uuid.uuid4().hex[:8]}"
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


async def _owner(db: Database, *, platform: str = "feishu", with_token: bool = True) -> str:
    async with db.session() as session:
        owner = User(display_name="演示用户")
        session.add(owner)
        await session.flush()
        session.add(
            PlatformAccount(
                user_id=owner.id,
                platform=platform,
                platform_user_id="ou_owner" if platform == "feishu" else "staff_owner",
                display_name="演示用户",
                status="connected",
                access_token_enc=(
                    encrypt_secret("user-token", _settings())
                    if platform == "feishu" and with_token
                    else None
                ),
            )
        )
        await session.commit()
        return owner.id


# --------------------------------------------------------------------------
# Feishu: group chats must use the operator token
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_feishu_group_send_uses_user_identity():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
                return_value=httpx.Response(
                    200, json={"code": 0, "data": {"message_id": "om_g", "chat_id": "oc_g"}}
                )
            )
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_text(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="feishu",
                    text="群消息",
                    to_handle="oc_group_1",
                    chat_type="group",
                    client_msg_id="g-feishu-1",
                )
            assert send.called, "the group send must reach Feishu"
            auth = send.calls[0].request.headers["authorization"]
            assert auth == "Bearer user-token", "group sends must use the operator token"
            assert payload["delivery_status"] == "sent"
            assert payload["platform_chat_id"] == "oc_g"


@pytest.mark.asyncio
async def test_feishu_group_send_falls_back_to_bot_when_disabled():
    """Positive control: the bot path stays reachable via GROUP_SEND_AS_USER=false."""
    async with scratch_db(group_send_as_user=False) as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(
                "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
            ).mock(
                return_value=httpx.Response(
                    200, json={"code": 0, "tenant_access_token": "tenant-tok", "expire": 7200}
                )
            )
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
                return_value=httpx.Response(
                    200, json={"code": 0, "data": {"message_id": "om_b", "chat_id": "oc_b"}}
                )
            )
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                await send_text(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="feishu",
                    text="群消息",
                    to_handle="oc_group_1",
                    chat_type="group",
                    client_msg_id="g-feishu-bot",
                )
            assert send.called
            auth = send.calls[0].request.headers["authorization"]
            assert auth == "Bearer tenant-tok", "bot fallback must use the tenant token"


@pytest.mark.asyncio
async def test_feishu_group_file_send_uses_user_identity():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
                return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "fk_g"}})
            )
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
                return_value=httpx.Response(
                    200, json={"code": 0, "data": {"message_id": "om_gf", "chat_id": "oc_gf"}}
                )
            )
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                await send_file(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="feishu",
                    filename="缇ゆ枃浠?txt",
                    mime_type="text/plain",
                    data=b"hello group",
                    to_handle="oc_group_1",
                    chat_type="group",
                    client_msg_id="gf-1",
                )
            assert send.called
            assert send.calls[0].request.headers["authorization"] == "Bearer user-token"


# --------------------------------------------------------------------------
# DingTalk: dws user identity for group / direct / file
# --------------------------------------------------------------------------
class _FakeProc:
    def __init__(self, payload: dict[str, Any], returncode: int = 0, stderr: bytes = b"") -> None:
        self._payload = payload
        self.returncode = returncode
        self._stdout = json.dumps(payload, ensure_ascii=False).encode()
        self._stderr = stderr
        self._communicated = False

    async def communicate(self):
        self._communicated = True
        return self._stdout, self._stderr


# The full profile every DingTalk path in this module resolves to. Tests that
# care about profile resolution itself live in test_dingtalk_profile.py; here
# the resolver is injected so the existing argv assertions keep their meaning
# without stubbing ``create_subprocess_exec`` to answer both ``profile list``
# and ``auth status``.
TEST_PROFILE = "dingTestCorp0000000000000000000000:staff_1"


@pytest.fixture(autouse=True)
def _stub_profile_resolution(monkeypatch):
    """Inject the module-level profile resolver (contract I-2).

    Tests that exercise the pre-check itself install their own
    ``create_subprocess_exec`` stub and branch on ``auth status``; they keep
    full control over what that probe answers.
    """

    async def _fake_resolve(settings, user_id):  # noqa: ANN001
        if not str(user_id or "").strip():
            raise PlatformError(
                "缺少当前用户的钉钉 userIduserId", code="dingtalk_dws_profile_missing_user"
            )
        return f"dingTestCorp0000000000000000000000:{user_id}"

    monkeypatch.setattr(
        "backend.app.platform.dingtalk.resolve_dws_profile", _fake_resolve
    )
    yield


def _auth_ok_payload(user_id: str = "staff_1") -> dict[str, Any]:
    """A healthy ``auth status`` body for the second gate.

    It deliberately carries NO ``token_valid`` field: the real response only has
    ``refresh_token_valid``, and requiring ``token_valid`` would misjudge every
    healthy session as failed.
    """
    return {
        "success": True,
        "authenticated": True,
        "refresh_token_valid": True,
        "corp_id": "dingTestCorp0000000000000000000000",
        "user_id": user_id,
        "user_name": "测试用户",
    }


def _install_dws(
    monkeypatch,
    payload: dict[str, Any],
    calls: list[list[str]],
    *,
    auth_calls: list[list[str]] | None = None,
    auth_payload: dict[str, Any] | None = None,
    auth_exc: BaseException | None = None,
    search_payload: dict[str, Any] | None = None,
):
    """Fake the dws CLI.

    ``send`` argv are appended to ``calls``; the login pre-check
    (``dws auth status --format json``) is answered separately and recorded in
    ``auth_calls`` so existing "argv[0] is the send" assertions keep their
    meaning while the pre-check stays observable. ``search_payload`` answers
    ``contact user search`` (the openDingTalkId resolution query).
    """
    captured: list[dict[str, Any]] = []
    auth_sent: list[list[str]] = [] if auth_calls is None else auth_calls
    auth_reply = auth_payload
    search_reply = search_payload if search_payload is not None else {"result": []}

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            auth_sent.append(argv)
            if auth_exc is not None:
                raise auth_exc
            if auth_reply is not None:
                return _FakeProc(auth_reply)
            # A healthy probe must name the identity the profile belongs to, or
            # the second gate rejects it. The profile carries the userId.
            user = "staff_1"
            if "--profile" in argv:
                user = argv[argv.index("--profile") + 1].split(":", 1)[-1]
            return _FakeProc(_auth_ok_payload(user))
        if "search" in argv:
            calls.append(argv)
            return _FakeProc(search_reply)
        calls.append(argv)
        captured.append(kwargs)
        return _FakeProc(payload)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return captured


def _sent_payload() -> dict[str, Any]:
    return {"messageId": "dt-msg-1", "ok": True}


def _with_auth_probe(stub):
    """Wrap a bespoke stub so the ``auth status`` probe gets a healthy answer.

    The adapter runs the probe (and the second gate) before any send, so a
    stub that answers every call with one fixed payload would be rejected for
    naming no identity. Probes are answered here; everything else is delegated
    untouched, so each test keeps asserting on its own payload.
    """

    async def wrapped(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            user = "staff_1"
            if "--profile" in argv:
                user = argv[argv.index("--profile") + 1].split(":", 1)[-1]
            return _FakeProc(_auth_ok_payload(user))
        return await stub(*args, **kwargs)

    return wrapped


@pytest.mark.asyncio
async def test_dingtalk_group_text_uses_dws_user_identity(monkeypatch):
    calls: list[list[str]] = []
    _install_dws(monkeypatch, _sent_payload(), calls)
    adapter = DingTalkAdapter(_settings())
    result = await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "群消息")
    assert calls, "dws must be invoked"
    argv = calls[0]
    assert "chat" in argv and "+messages-send" in argv
    assert "--identity" in argv and argv[argv.index("--identity") + 1] == "user"
    assert "--group" in argv and argv[argv.index("--group") + 1] == "cid_group_1"
    assert "--text" in argv and argv[argv.index("--text") + 1] == "群消息"
    assert result.platform_msg_id == "dt-msg-1"


@pytest.mark.asyncio
async def test_dingtalk_direct_text_targets_open_dingtalk_id(monkeypatch):
    """A bot-stream userId target is resolved to an openDingTalkId first."""
    calls: list[list[str]] = []
    _install_dws(
        monkeypatch,
        _sent_payload(),
        calls,
        search_payload={
            "result": [
                {
                    "userId": "staff_peer_1",
                    "openDingTalkId": "open_peer_1",
                    "name": "对端",
                },
                # A second row sharing the keyword must never be picked.
                {"userId": "staff_other", "openDingTalkId": "open_other", "name": "对端"},
            ]
        },
    )
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(
        _dingtalk_account(),
        "staff_peer_1",
        "私聊消息",
        source_raw={"message_id": "m1", "message_type": "text"},
        keyword="对端",
    )
    send = next(argv for argv in calls if "+messages-send" in argv)
    assert "--open-dingtalk-id" in send
    assert send[send.index("--open-dingtalk-id") + 1] == "open_peer_1"
    assert "--group" not in send
    assert send[send.index("--identity") + 1] == "user"
    # The search must use --query (the only flag in the machine contract) and
    # be scoped to the sender's own profile.
    search = next(argv for argv in calls if "search" in argv)
    assert search[search.index("--query") + 1] == "对端"
    assert search[search.index("--profile") + 1] == TEST_PROFILE


@pytest.mark.asyncio
async def test_dingtalk_file_uses_dws_user_identity(monkeypatch):
    calls: list[list[str]] = []
    captured = _install_dws(monkeypatch, _sent_payload(), calls)
    adapter = DingTalkAdapter(_settings())
    await adapter.send_file(
        _dingtalk_account(),
        "cid_group_1",
        OutboundFile(filename="报告.pdf", mime_type="application/pdf", data=b"%PDF-1.4"),
        as_user=True,
    )
    argv = calls[0]
    assert argv[argv.index("--identity") + 1] == "user"
    assert argv[argv.index("--msg-type") + 1] == "file"
    assert "--file" in argv
    # dws only accepts a workspace-relative path, so a throwaway cwd is passed.
    assert captured[0].get("cwd"), "file sends must run inside a staged workdir"


@pytest.mark.asyncio
async def test_dingtalk_not_logged_in_error_is_actionable(monkeypatch):
    calls: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        calls.append(list(args))
        return _FakeProc({}, returncode=5, stderr="未登录，请先登录".encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(Exception) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert getattr(exc.value, "code", "") == "dingtalk_dws_not_logged_in"
    assert "dws auth login" in str(exc.value)


@pytest.mark.asyncio
async def test_dingtalk_group_send_via_service_uses_user_identity(monkeypatch):
    """End to end through the service layer: no bot HTTP call must happen."""
    calls: list[list[str]] = []
    _install_dws(monkeypatch, _sent_payload(), calls)
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db, platform="dingtalk")
        adapter = DingTalkAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            bot = mock.post(
                "https://api.dingtalk.com/v1.0/robot/groupMessages/send"
            ).mock(return_value=httpx.Response(200, json={"processQueryKey": "pq_bot"}))
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_text(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"dingtalk": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="dingtalk",
                    text="群消息",
                    to_handle="cid_group_1",
                    chat_type="group",
                    client_msg_id="dt-g-1",
                )
            assert calls, "the dws user path must be used for group text"
            assert not bot.called, "the bot API must not be called for group text"
            assert payload["delivery_status"] == "sent"


@pytest.mark.asyncio
async def test_dingtalk_pretty_printed_receipt_yields_task_id(monkeypatch):
    """dws prints multi-line JSON; the openTaskId must still be captured.

    Regression: parsing only the last line produced '}' and stored no id.
    """
    receipt = {
        "identity": "user",
        "ok": True,
        "result": {
            "arguments": [],
            "result": {"openTaskId": "task-abc=", "success": True},
            "success": True,
        },
        "sendReceipt": {"openTaskId": "task-abc=", "contractVersion": "v1"},
        "tool": "send_personal_message",
    }

    class MultiLineProc:
        def __init__(self) -> None:
            self.returncode = 0
            # Pretty-printed on purpose: exactly what dws emits.
            self._stdout = json.dumps(receipt, ensure_ascii=False, indent=2).encode()
            self._stderr = b""

        async def communicate(self):
            return self._stdout, self._stderr

    async def fake_exec(*args, **kwargs):
        return MultiLineProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _with_auth_probe(fake_exec))
    adapter = DingTalkAdapter(_settings())
    result = await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert result.platform_msg_id == "task-abc=", "the openTaskId must be parsed"
    assert result.raw.get("ok") is True


# --------------------------------------------------------------------------
# P0-1: a group file must NEVER be re-sent as the bot.
#
# The bot fallback exists only so a *direct* chat gets a complete error message
# (the bot is not even in a 1:1 chat: Feishu answers 230002). In a group the
# fallback would post the file as the bot, which is the exact product taboo the
# text path already refuses. Mutation target: send.py's
# ``(chat_type or "direct") != "direct"`` guard 鈥?deleting it makes the group
# cases below green-to-red.
# --------------------------------------------------------------------------
def _feishu_upload_scope_denied() -> httpx.Response:
    """What Feishu returns when the user token lacks im:resource:upload."""
    return httpx.Response(
        400, json={"code": 99991679, "msg": "Unauthorized. You do not have permission."}
    )


def _install_feishu_tenant_token(mock) -> None:
    mock.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    ).mock(
        return_value=httpx.Response(
            200, json={"code": 0, "tenant_access_token": "tenant-tok", "expire": 7200}
        )
    )


@pytest.mark.asyncio
async def test_group_file_send_never_falls_back_to_bot_on_scope_error():
    """P0-1 鈶? group + 99991679 鈫?fail loudly, exactly one (user) upload."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            upload = mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
                return_value=_feishu_upload_scope_denied()
            )
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages")
            _install_feishu_tenant_token(mock)
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_file(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="feishu",
                    filename="缇ゆ枃浠?txt",
                    mime_type="text/plain",
                    data=b"hello group",
                    to_handle="oc_group_1",
                    chat_type="group",
                    client_msg_id="p01-g-scope",
                )
        assert len(upload.calls) == 1, "only the user-identity upload may happen"
        assert upload.calls[0].request.headers["authorization"] == "Bearer user-token"
        assert not send.called, "no file message may be posted at all"
        assert payload["delivery_status"] == "failed"
        error = payload["error"] or ""
        assert "改用机器人身份" not in error
        assert "机器人身份发送也被拒绝" not in error, (
            "the bot fallback must not even be attempted in a group"
        )


@pytest.mark.asyncio
async def test_group_file_send_without_user_token_makes_zero_http_calls():
    """P0-1 鈶? group + missing user token 鈫?no network call whatsoever."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db, with_token=False)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            upload = mock.post("https://open.feishu.cn/open-apis/im/v1/files")
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages")
            _install_feishu_tenant_token(mock)
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_file(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="feishu",
                    filename="缇ゆ枃浠?txt",
                    mime_type="text/plain",
                    data=b"hello group",
                    to_handle="oc_group_1",
                    chat_type="group",
                    client_msg_id="p01-g-notoken",
                )
        assert not upload.called, "a missing user token must not trigger a bot upload"
        assert not send.called
        assert payload["delivery_status"] == "failed"
        error = payload["error"] or ""
        assert "user_access_token" in error
        assert "机器人身份发送也被拒绝" not in error


@pytest.mark.asyncio
async def test_direct_file_send_keeps_the_bot_fallback():
    """P0-1 鈶? direct chat keeps the fallback (positive control)."

    The bot cannot be in a 1:1 chat, so this path exists to produce a complete
    error 鈥?but it must still be reachable, and the auth order proves the user
    identity was tried first.
    """
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            upload = mock.post("https://open.feishu.cn/open-apis/im/v1/files")
            upload.side_effect = [
                _feishu_upload_scope_denied(),
                httpx.Response(200, json={"code": 0, "data": {"file_key": "fk_bot"}}),
            ]
            send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
                return_value=httpx.Response(
                    200, json={"code": 0, "data": {"message_id": "om_bot"}}
                )
            )
            _install_feishu_tenant_token(mock)
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_file(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="feishu",
                    filename="私聊.txt",
                    mime_type="text/plain",
                    data=b"hello direct",
                    to_handle="ou_peer",
                    chat_type="direct",
                    client_msg_id="p01-d-scope",
                )
        auth = [call.request.headers["authorization"] for call in upload.calls]
        assert auth == ["Bearer user-token", "Bearer tenant-tok"], (
            "the user identity must be attempted before the bot fallback"
        )
        assert send.called
        assert payload["delivery_status"] == "sent"
        assert payload["error"] is None


@pytest.mark.asyncio
async def test_direct_file_send_reports_both_identities_failing():
    """P0-1 鈶? direct + both identities rejected 鈫?both failures in one message."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db, with_token=False)
        adapter = FeishuAdapter(settings)
        with respx.mock(assert_all_called=False) as mock:
            mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
                return_value=_feishu_upload_scope_denied()
            )
            mock.post("https://open.feishu.cn/open-apis/im/v1/messages")
            _install_feishu_tenant_token(mock)
            async with db.session() as session:
                owner = await session.get(User, owner_id)
                payload = await send_file(
                    session,
                    settings=settings,
                    adapters=AdapterRegistry({"feishu": adapter}, demo_mode=False),
                    bus=EventBus(),
                    owner=owner,
                    platform="feishu",
                    filename="私聊.txt",
                    mime_type="text/plain",
                    data=b"hello direct",
                    to_handle="ou_peer",
                    chat_type="direct",
                    client_msg_id="p01-d-both",
                )
        assert payload["delivery_status"] == "failed"
        error = payload["error"] or ""
        assert "本人身份发送失败" in error
        assert "机器人身份发送也被拒绝" in error
        # Both halves must be attributed exactly once, and the pre-fix wording
        # ("改用机器人身份") must be gone. NOTE: the contract's ① also asked
        # that the bot half contain no "以本人身份. That cannot hold here: the
        # bot half is Feishu's own 99991679 mapping (feishu.py:243), whose text
        # begins "飞书拒绝了以本人身份上传文件". Rewording it is D-13 (explicitly
        # out of scope this round), so the guard below pins the part C-1 owns.
        assert error.count("本人身份发送失败") == 1
        assert "改用机器人身份" not in error


# --------------------------------------------------------------------------
# P0-3 / C-2: dws failures are structured JSON, not the word "login".
#
# Real dws receipts (t2, confirmed verbatim with ``dws chat +messages-reply
# --help``): an expired session reports
#   {"error": {"server_error_code": "invalidParameter.authCode.notFound", ...}}
# which contains no "login"/"鐧诲綍"/"authenticated", so the old substring test
# mislabelled it as a generic send failure and never told the operator to
# re-authenticate.
# --------------------------------------------------------------------------
class _RawProc:
    """A subprocess result with raw stdout/stderr bytes and a chosen exit code."""

    def __init__(self, stdout: bytes, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


def _dws_receipt(payload: dict[str, Any], *, returncode: int = 0, stderr: str = "") -> Any:
    """A fake dws process whose stdout is **pretty-printed**, exactly like dws.

    The indent matters: with single-line output a ``splitlines()[-1]`` parser
    still works, so a "pretty printed" test would keep passing even if the
    multi-line handling were removed. Real dws indents its JSON.
    """

    class Proc:
        def __init__(self) -> None:
            self.returncode = returncode
            self._stdout = json.dumps(payload, ensure_ascii=False, indent=2).encode()
            self._stderr = stderr.encode()

        async def communicate(self):
            return self._stdout, self._stderr

    return Proc


def _install_dws_raw(
    monkeypatch,
    send_proc,
    *,
    auth_payload: dict[str, Any] | None = None,
    auth_proc: Any = None,
):
    """Fake the CLI with a pre-built process object (full control of stderr).

    ``auth_proc`` overrides the login pre-check entirely, so a test can give it
    a non-zero exit code and stderr 鈥?which is how a *damaged dws profile*
    actually reports itself.
    """
    argv_seen: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            if auth_proc is not None:
                return auth_proc()
            # A healthy probe must name the expected identity or the second
            # gate rejects it.
            user = "staff_1"
            if "--profile" in argv:
                user = argv[argv.index("--profile") + 1].split(":", 1)[-1]
            return _FakeProc(auth_payload or _auth_ok_payload(user))
        argv_seen.append(argv)
        return send_proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return argv_seen


_EXPIRED_SESSION = {
    "error": {
        "reason": "auth_error",
        "server_error_code": "invalidParameter.authCode.notFound",
        "message": "authCode not found",
        "retryable": False,
    }
}


@pytest.mark.asyncio
async def test_expired_dws_session_is_classified_as_not_logged_in(monkeypatch):
    """P0-3 鈶? an authCode body with no "login" word still means re-auth."""
    _install_dws_raw(monkeypatch, _dws_receipt(_EXPIRED_SESSION, returncode=1))
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert "dws auth login" in exc.value.message
    assert exc.value.retryable is False


@pytest.mark.asyncio
async def test_expired_dws_session_makes_the_reply_path_say_not_logged_in(monkeypatch):
    """P0-3 鈶? the reply path used to hardcode dingtalk_dws_reply."""
    _install_dws_raw(monkeypatch, _dws_receipt(_EXPIRED_SESSION, returncode=1))
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id="cid_direct_conv",
        chat_type="direct",
        sender_platform_id="staff_peer_1",
        source_raw={},
    )
    with pytest.raises(PlatformError) as exc:
        await adapter.reply_text(_dingtalk_account(), ref, "收到")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert "dws auth login" in exc.value.message


@pytest.mark.asyncio
async def test_retryable_dws_failure_keeps_the_flag(monkeypatch):
    """P0-3 鈶? dws marks transient failures retryable=true; we must propagate."""
    body = {
        "error": {
            "reason": "business_error",
            "server_error_code": "OPEN_CID_INVALID",
            "retryable": True,
        }
    }
    _install_dws_raw(monkeypatch, _dws_receipt(body, returncode=1))
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.retryable is True
    assert exc.value.code == "dingtalk_dws_send"


@pytest.mark.asyncio
async def test_plain_text_login_error_still_classifies(monkeypatch):
    """P0-3 鈶? the old plain-text shape must not regress."""
    _install_dws_raw(
        monkeypatch,
        _dws_receipt({}, returncode=5, stderr="未登录，请先登录"),
    )
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"


def test_parse_dws_receipt_handles_pretty_printed_and_single_line():
    """P0-3 鈶?(D8): the reply path used to keep only the last line."""
    import backend.app.platform.dingtalk as dingtalk_module

    receipt = {
        "messageId": "om_pretty",
        "result": {"openMessageId": "om_inner", "success": True},
    }
    pretty_id, pretty_raw = dingtalk_module.parse_dws_receipt(
        json.dumps(receipt, indent=2)
    )
    assert pretty_id == "om_pretty"
    assert pretty_raw["result"]["openMessageId"] == "om_inner"

    single_id, _ = dingtalk_module.parse_dws_receipt(json.dumps(receipt))
    assert single_id == "om_pretty"

    empty_id, empty_raw = dingtalk_module.parse_dws_receipt("")
    assert empty_id == ""
    assert empty_raw == {"raw": ""}


@pytest.mark.asyncio
async def test_pretty_printed_reply_receipt_yields_a_message_id(monkeypatch):
    """P0-3 鈶?through the reply path: multi-line JSON must not lose the id."""
    receipt = {"result": {"openMessageId": "om_reply_pretty"}}
    _install_dws_raw(monkeypatch, _dws_receipt(receipt))
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id="cid_direct_conv",
        chat_type="direct",
        sender_platform_id="staff_peer_1",
        source_raw={},
    )
    result = await adapter.reply_text(_dingtalk_account(), ref, "收到")
    assert result.platform_msg_id == "om_reply_pretty"


# --------------------------------------------------------------------------
# P1-1 / C-3: dws login pre-check, cached 60s, best effort.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dead_dws_login_blocks_the_send_before_any_cli_send(monkeypatch):
    """P1-1 鈶? authenticated=false 鈫?no ``+messages-send`` subprocess at all."""
    sends: list[list[str]] = []
    auth_calls: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            auth_calls.append(argv)
            return _FakeProc({"authenticated": False, "token_valid": False})
        sends.append(argv)
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert "dws auth login" in exc.value.message
    assert sends == [], "a dead login must not even try to send"
    assert len(auth_calls) == 1


@pytest.mark.asyncio
async def test_live_dws_login_is_checked_once_per_window(monkeypatch):
    """P1-1 鈶? the pre-check is cached 鈥?1 auth call for 2 sends."""
    sends: list[list[str]] = []
    auth_calls: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            auth_calls.append(argv)
            return _FakeProc(_auth_ok_payload())
        sends.append(argv)
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "one")
    await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "two")
    assert len(auth_calls) == 1, "a live session must not spawn the CLI per send"
    assert len(sends) == 2, "both sends must still happen"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["missing_binary", "timeout", "non_json", "nonzero_exit"],
)
async def test_broken_precheck_never_blocks_the_send(monkeypatch, mode):
    """P1-1 鈶? a broken pre-check is best-effort 鈥?sending still works."""
    sends: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            if mode == "missing_binary":
                raise FileNotFoundError("dws")
            if mode == "timeout":
                raise asyncio.TimeoutError()
            if mode == "non_json":
                return _RawProc(b"not json at all", 0)
            return _RawProc(b"", 3)
        sends.append(argv)
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    result = await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert len(sends) == 1, f"pre-check failure ({mode}) must not block the send"
    assert result.platform_msg_id == "dt-msg-1"


@pytest.mark.asyncio
async def test_precheck_cache_expires_after_sixty_seconds(monkeypatch):
    """P1-1 鈶? after the window elapses the login is re-probed."""
    auth_calls: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            auth_calls.append(argv)
            return _FakeProc(_auth_ok_payload())
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "one")
    assert len(auth_calls) == 1
    # Rewind the cache stamp instead of sleeping 60s. The cache is keyed by
    # profile now, so rewind that profile's entry.
    adapter._dws_auth_checked_at[TEST_PROFILE] -= 61
    await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "two")
    assert len(auth_calls) == 2, "an expired cache must trigger a fresh probe"


# --------------------------------------------------------------------------
# G2: a *non-zero* pre-check exit can be a real dead login, not a broken check.
#
# dws exits non-zero when its profile is damaged, and ``_dws_send`` classifies
# that very stderr 鈥?so "rc != 0" alone must not mean "ignore the verdict".
# Two independent signals are honoured, and the ``raise`` is kept OUTSIDE the
# pre-check's try/except: an ``except Exception`` there would swallow our own
# PlatformError and let the send through (that is the trap both the reviewer
# and I hit).
#
# The real ``dws auth status`` body is top-level (no ``error`` nesting, no
# ``server_error_code``):
#   {"success": true, "authenticated": false,
#    "message": "... invalidParameter.authCode.notFound ..."}
# so the authoritative ``authenticated/token_valid`` signal is checked first.
# --------------------------------------------------------------------------
def test_real_auth_status_body_is_classified_as_not_logged_in():
    """G2 前置：真实 auth-status body 形状必须被判 not_logged_in.

    Captured verbatim from this host's ``dws auth status --format json``
    (top-level flags, no ``error`` envelope). Guards the authoritative-branch
    ordering in ``classify_dws_failure``.
    """
    import backend.app.platform.dingtalk as dingtalk_module

    real_body = {
        "version_check": {"current": "v1.0.67"},
        "success": True,
        "authenticated": False,
        "message": (
            "Token 鍒锋柊澶辫触 ... MCP token exchange failed: "
            "invalidParameter.authCode.notFound - 不合法的临时授权码"
        ),
        "reason": "token_refresh_failed",
        "hint": "请重新运行 dws auth login 完成授权。",
    }
    code, message, retryable = dingtalk_module.classify_dws_failure(
        json.dumps(real_body, ensure_ascii=False)
    )
    assert code == "dingtalk_dws_not_logged_in"
    assert "dws auth login" in message
    assert retryable is False


@pytest.mark.asyncio
async def test_nonzero_precheck_with_dead_login_blocks_before_any_send(monkeypatch):
    """G2 t1: rc≠0 + 顶层 authenticated:false → 拦住发送，零 ``+messages-send``."""
    real_body = {
        "version_check": {"current": "v1.0.67"},
        "success": True,
        "authenticated": False,
        "message": "Token 刷新失败: ... invalidParameter.authCode.notFound ...",
        "reason": "token_refresh_failed",
    }
    sends: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            return _RawProc(
                json.dumps(real_body, ensure_ascii=False, indent=2).encode(),
                returncode=1,
            )
        sends.append(argv)
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert "dws auth login" in exc.value.message
    assert sends == [], "a dead login must not reach +messages-send"


@pytest.mark.asyncio
async def test_nonzero_precheck_with_authcode_stderr_blocks(monkeypatch):
    """G2 t2: rc≠0 + stderr 的 authCode envelope → 分类器兜底仍判未登录。"""
    sends: list[list[str]] = []
    stderr_body = json.dumps(
        {"error": {"server_error_code": "invalidParameter.authCode.notFound"}}
    )

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            return _RawProc(b"", returncode=1, stderr=stderr_body.encode())
        sends.append(argv)
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert sends == []


@pytest.mark.asyncio
async def test_nonzero_precheck_without_auth_verdict_lets_the_send_through(monkeypatch):
    """G2 t3: rc≠0 但错误与登录无关 → 放行，best-effort 未被破坏。"""
    sends: list[list[str]] = []
    stderr_body = json.dumps({"error": {"server_error_code": "PARAM_ERROR"}})

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            return _RawProc(b"", returncode=1, stderr=stderr_body.encode())
        sends.append(argv)
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    result = await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert len(sends) == 1, "an unrelated rc≠0 must not block the send"
    assert result.platform_msg_id == "dt-msg-1"


@pytest.mark.asyncio
async def test_invalid_authentication_is_not_reported_as_a_dead_dws_login(monkeypatch):
    """R1: ``InvalidAuthentication`` is the *bot* token error, not a dws login.

    Telling the operator to re-run ``dws auth login`` for a healthy CLI profile
    sends them to fix the wrong thing.
    """
    stderr_body = json.dumps({"error": {"server_error_code": "InvalidAuthentication"}})

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            return _FakeProc(_auth_ok_payload())
        return _RawProc(b"", returncode=1, stderr=stderr_body.encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_send", (
        "InvalidAuthentication must not be mislabelled as a dead dws login"
    )
    assert "dws auth login" not in exc.value.message


def test_authcode_still_classifies_as_not_logged_in():
    """R1 防回归: 收紧匹配后 authCode 仍判未登录。"""
    import backend.app.platform.dingtalk as dingtalk_module

    body = json.dumps(
        {"error": {"server_error_code": "invalidParameter.authCode.notFound"}}
    )
    assert (
        dingtalk_module.classify_dws_failure(body)[0] == "dingtalk_dws_not_logged_in"
    )


def test_healthy_auth_status_body_is_not_a_login_failure():
    """G2 防回归: 健康 auth-status body 含 "authenticated" 字样，不能被子串兜底误判。

    收紧匹配后新增了「解析成功但无结论 → 直接返回」的出口；少了它，
    子串兜底的 ``"authenticated" in text`` 会把 ``{"authenticated": true}``
    报成「dws 未登录」，让每一次正常发送都被预检拦下。
    """
    import backend.app.platform.dingtalk as dingtalk_module

    healthy = {
        "version_check": {"current": "v1.0.67"},
        "success": True,
        "authenticated": True,
        "token_valid": True,
        "expires_at": "2026-12-04T00:00:00Z",
    }
    code, _message, _retryable = dingtalk_module.classify_dws_failure(
        json.dumps(healthy, ensure_ascii=False, indent=2)
    )
    assert code == "dingtalk_dws_send", (
        "a healthy auth-status document must not be read as a dead login"
    )


# --------------------------------------------------------------------------
# R5 / G6: the pre-check's verdict must not depend on WHICH channel was read.
#
# ``auth status`` puts its structured verdict on stdout; stderr is where
# unrelated noise (update notices, warnings) lands. The pre-check used to build
# a single ``detail = stderr or stdout`` string and judge that 鈥?so any stderr
# output masked a dead login that stdout had already reported. Both channels
# are classified now, and a leading UTF-8 BOM (common when dws output is
# captured and re-fed through Windows shells) must not change the verdict
# either way.
# --------------------------------------------------------------------------
_STDERR_NOISE = "DEPRECATION: something irrelevant\n"


def _install_auth_and_capture(monkeypatch, *, stdout: str, stderr: str, rc: int = 0):
    """Answer ``auth status`` with fixed streams; record ``+messages-send`` argv."""
    sends: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            return _RawProc(stdout.encode(), returncode=rc, stderr=stderr.encode())
        sends.append(argv)
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return sends


@pytest.mark.asyncio
async def test_stderr_noise_does_not_mask_a_dead_login_on_stdout(monkeypatch):
    """R5 t1: stderr noise + dead stdout 鈫?still blocked, zero ``+messages-send``."""
    dead = json.dumps(
        {"success": True, "authenticated": False, "token_valid": False},
        ensure_ascii=False,
        indent=2,
    )
    sends = _install_auth_and_capture(
        monkeypatch, stdout=dead, stderr=_STDERR_NOISE
    )
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert sends == [], "stderr noise must not hide the dead verdict on stdout"


@pytest.mark.asyncio
async def test_stderr_noise_does_not_block_a_healthy_stdout(monkeypatch):
    """R5 t2: stderr noise + healthy stdout 鈫?the send proceeds."""
    healthy = json.dumps(_auth_ok_payload(), ensure_ascii=False, indent=2)
    sends = _install_auth_and_capture(
        monkeypatch, stdout=healthy, stderr=_STDERR_NOISE
    )
    adapter = DingTalkAdapter(_settings())
    result = await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert len(sends) == 1, "unrelated stderr noise must not block a live session"
    assert result.platform_msg_id == "dt-msg-1"


@pytest.mark.asyncio
async def test_bom_prefixed_healthy_body_is_not_blocked(monkeypatch):
    """G6 t3: a BOM on a healthy body must not turn it into "not logged in"."""
    healthy = "\ufeff" + json.dumps(_auth_ok_payload(), ensure_ascii=False, indent=2)
    sends = _install_auth_and_capture(monkeypatch, stdout=healthy, stderr="")
    adapter = DingTalkAdapter(_settings())
    result = await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert len(sends) == 1, (
        "a BOM made json.loads fail and the substring heuristic then read the "
        "literal 'authenticated' as a dead login"
    )
    assert result.platform_msg_id == "dt-msg-1"


@pytest.mark.asyncio
async def test_bom_prefixed_dead_body_is_still_blocked(monkeypatch):
    """G6 t4: a BOM on a dead body must not hide the dead verdict."""
    dead = "\ufeff" + json.dumps(
        {"success": True, "authenticated": False, "token_valid": False},
        ensure_ascii=False,
        indent=2,
    )
    sends = _install_auth_and_capture(monkeypatch, stdout=dead, stderr="")
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert sends == []


@pytest.mark.asyncio
async def test_stderr_only_auth_failure_is_still_caught(monkeypatch):
    """R5 补: 失效信号只出现在 stderr 时也必须拦住（区分两侧判定用）。"""
    stderr_body = json.dumps(
        {"error": {"server_error_code": "invalidParameter.authCode.notFound"}}
    )
    sends = _install_auth_and_capture(
        monkeypatch, stdout="", stderr=stderr_body, rc=1
    )
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_not_logged_in"
    assert sends == []


@pytest.mark.asyncio
async def test_bom_healthy_session_is_still_cached_for_sixty_seconds(monkeypatch):
    """G6 补: BOM 前缀不能让「健康判定」丢失正缓存。

    若解析层不剥 BOM，payload 会是 None，代码走「无法判定」分支而不置
    ``_dws_auth_ok=True``；结果每一次发送都要重新起子进程探测，违反契约
    P1-1 的「结果必须缓存 ≥60s，绝不能每次发送起子进程」。
    """
    auth_calls: list[list[str]] = []
    healthy = "\ufeff" + json.dumps(_auth_ok_payload(), ensure_ascii=False, indent=2)

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            auth_calls.append(argv)
            return _RawProc(healthy.encode())
        return _dws_receipt(_sent_payload())()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "one")
    assert adapter._dws_auth_ok[TEST_PROFILE] is True, (
        "a BOM must not cost the 60s positive cache"
    )
    await adapter.send_text_as_user(_dingtalk_account(), "cid_group_1", "two")
    assert len(auth_calls) == 1, "the pre-check must not run per send"


# --------------------------------------------------------------------------
# P0-2 / C-4: a 1:1 quote reply must address the peer, not a group.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_direct_reply_targets_the_peer_not_a_group(monkeypatch):
    """P0-2 鈶? ``--open-dingtalk-id`` and never ``--group`` for a 1:1 chat."

    The peer comes from a bot-stream row, so its userId is resolved first;
    ``--ref-sender`` keeps the raw userId (its schema accepts both kinds).
    """
    calls: list[list[str]] = []
    _install_dws(
        monkeypatch,
        _sent_payload(),
        calls,
        search_payload={
            "result": [
                {"userId": "ou_peer", "openDingTalkId": "open_peer_1", "name": "对端"}
            ]
        },
    )
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id="ou_peer",
        chat_type="direct",
        sender_platform_id="ou_peer",
        source_raw={"message_id": "msg-1", "message_type": "text"},
    )
    await adapter.reply_text(_dingtalk_account(), ref, "收到", keyword="对端")
    argv = next(call for call in calls if "+messages-reply" in call)
    assert "+messages-reply" in argv
    assert "--open-dingtalk-id" in argv
    assert argv[argv.index("--open-dingtalk-id") + 1] == "open_peer_1"
    assert "--group" not in argv, "a 1:1 reply must not be addressed as a group"
    assert argv[argv.index("--message-id") + 1] == "msg-1"
    # --ref-sender accepts openDingTalkId OR userId; it must stay the userId.
    assert argv[argv.index("--ref-sender") + 1] == "ou_peer"
    assert argv[argv.index("--profile") + 1] == TEST_PROFILE


@pytest.mark.asyncio
async def test_group_reply_still_uses_the_group_flag(monkeypatch):
    """P0-2 鈶? an in-group quote keeps ``--group <chat_id>``."""
    calls: list[list[str]] = []
    _install_dws(monkeypatch, _sent_payload(), calls)
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id="cid_conv_1",
        chat_type="direct",
        sender_platform_id="staff_peer_1",
        source_raw={"message_id": "msg-1"},
    )
    await adapter.reply_text(_dingtalk_account(), ref, "收到")
    argv = next(call for call in calls if "+messages-reply" in call)
    assert argv[argv.index("--group") + 1] == "cid_conv_1"
    assert "--open-dingtalk-id" not in argv


@pytest.mark.asyncio
async def test_direct_reply_without_a_peer_id_is_rejected(monkeypatch):
    """P0-2 鈶? no group id, no peer id 鈫?an explicit, actionable error."""
    calls: list[list[str]] = []
    _install_dws(monkeypatch, _sent_payload(), calls)
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id="ou_peer",
        chat_type="direct",
        sender_platform_id="",
        source_raw={},
    )
    with pytest.raises(PlatformError) as exc:
        await adapter.reply_text(_dingtalk_account(), ref, "收到")
    assert exc.value.code == "dingtalk_reply_peer_missing"
    assert calls == [], "nothing may be sent without an addressable peer"


# --------------------------------------------------------------------------
# P1-2 / C-4: DINGTALK_USER_REPLY_ENABLED=false degrades, never raises.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_quote_reply_degrades_to_plain_send_when_disabled(monkeypatch):
    """P1-2 ①: quote link dropped, text still goes out as the operator."""
    calls: list[list[str]] = []
    _install_dws(
        monkeypatch,
        _sent_payload(),
        calls,
        search_payload={
            "result": [
                {
                    "userId": "staff_peer_1",
                    "openDingTalkId": "open_peer_1",
                    "name": "对端",
                }
            ]
        },
    )
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=False))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id="cid_conv_1",
        chat_type="direct",
        sender_platform_id="staff_peer_1",
        source_raw={"message_id": "msg-1"},
    )
    result = await adapter.reply_text(_dingtalk_account(), ref, "收到", keyword="对端")
    assert result.raw.get("quote_fallback") is True
    assert result.raw.get("chat_id") == "cid_conv_1"
    # A plain user send happened — not a quote reply.
    argv = next(call for call in calls if "+messages-send" in call)
    assert "+messages-reply" not in argv
    assert argv[argv.index("--identity") + 1] == "user"
    assert result.platform_msg_id == "dt-msg-1"


@pytest.mark.asyncio
async def test_quote_reply_uses_the_reply_subcommand_when_enabled(monkeypatch):
    """P1-2 鈶? enabled keeps the real quote call and no quote_fallback flag."""
    calls: list[list[str]] = []
    _install_dws(monkeypatch, {"messageId": "dt-reply"}, calls)
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id="cid_conv_1",
        chat_type="direct",
        sender_platform_id="staff_peer_1",
        source_raw={},
    )
    result = await adapter.reply_text(_dingtalk_account(), ref, "收到")
    assert any("+messages-reply" in call for call in calls)
    assert "quote_fallback" not in (result.raw or {})
