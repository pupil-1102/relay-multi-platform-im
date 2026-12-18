from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
import respx

from backend.app.config import Settings
from backend.app.platform.base import AccountContext, OutboundFile, PlatformError
from backend.app.platform.dingtalk import DingTalkAdapter
from backend.app.platform.feishu import FeishuAdapter
from backend.app.platform.wecom import WeComAdapter


def settings() -> Settings:
    return Settings(
        demo_mode=False,
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        dingtalk_client_id="ding_test",
        dingtalk_client_secret="secret",
        dingtalk_robot_code="robot_test",
        wecom_corp_id="ww_test",
        wecom_secret="secret",
        wecom_agent_id="1000002",
        wecom_aibot_only=False,
    )


def account(platform: str) -> AccountContext:
    return AccountContext(
        platform=platform,
        user_id="user-1",
        platform_user_id={"feishu": "ou_1", "dingtalk": "staff_1", "wecom": "zhangsan"}[platform],
        union_id="union_1" if platform == "dingtalk" else None,
        display_name="测试用户",
        access_token="user-token",
    )


@pytest.mark.asyncio
async def test_feishu_send_file():
    adapter = FeishuAdapter(settings())
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "tenant-token", "expire": 7200},
            )
        )
        upload = mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "file_key_1"}})
        )
        send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_file_1"}})
        )
        result = await adapter.send_file(
            account("feishu"),
            "ou_1",
            OutboundFile(filename="hello.txt", mime_type="text/plain", data=b"hello"),
        )
        assert result.platform_msg_id == "om_file_1"
        assert upload.called
        body = json.loads(send.calls[0].request.content)
        assert body["msg_type"] == "file"
        assert json.loads(body["content"])["file_key"] == "file_key_1"


@pytest.mark.asyncio
async def test_wecom_send_file():
    adapter = WeComAdapter(settings())
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "access_token": "token", "expires_in": 7200})
        )
        upload = mock.post("https://qyapi.weixin.qq.com/cgi-bin/media/upload").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "media_id": "media_1"})
        )
        send = mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "msgid": "msg_1"})
        )
        result = await adapter.send_file(
            account("wecom"),
            "zhangsan",
            OutboundFile(filename="hello.txt", mime_type="text/plain", data=b"hello"),
        )
        assert result.platform_msg_id == "msg_1"
        assert upload.called
        body = json.loads(send.calls[0].request.content)
        assert body["msgtype"] == "file"
        assert body["file"]["media_id"] == "media_1"


@pytest.mark.asyncio
async def test_dingtalk_send_file():
    adapter = DingTalkAdapter(settings())
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://api.dingtalk.com/v1.0/oauth2/accessToken").mock(
            return_value=httpx.Response(200, json={"accessToken": "token", "expireIn": 7200})
        )
        mock.get("https://oapi.dingtalk.com/gettoken").mock(
            return_value=httpx.Response(200, json={"access_token": "legacy", "expires_in": 7200})
        )
        upload = mock.post("https://oapi.dingtalk.com/media/upload").mock(
            return_value=httpx.Response(200, json={"media_id": "media_1"})
        )
        send = mock.post("https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend").mock(
            return_value=httpx.Response(200, json={"processQueryKey": "pq_1"})
        )
        result = await adapter.send_file(
            account("dingtalk"),
            "staff_1",
            OutboundFile(filename="hello.txt", mime_type="text/plain", data=b"hello"),
        )
        assert result.platform_msg_id == "pq_1"
        assert upload.called
        body = json.loads(send.calls[0].request.content)
        assert body["msgKey"] == "sampleFile"
        assert json.loads(body["msgParam"])["mediaId"] == "media_1"


@pytest.mark.asyncio
async def test_feishu_send_file_as_user_uses_the_operator_token():
    """Personal chats reject the bot (230002), so Relay must speak as the user."""
    adapter = FeishuAdapter(settings())
    with respx.mock(assert_all_called=True) as mock:
        upload = mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "file_key_2"}})
        )
        send = mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_file_2"}})
        )
        result = await adapter.send_file(
            account("feishu"),
            "oc_chat_1",
            OutboundFile(filename="hello.txt", mime_type="text/plain", data=b"hello"),
            as_user=True,
        )
        assert result.platform_msg_id == "om_file_2"
        assert upload.calls[0].request.headers["authorization"] == "Bearer user-token"
        assert send.calls[0].request.headers["authorization"] == "Bearer user-token"


@pytest.mark.asyncio
async def test_feishu_send_file_reports_a_missing_user_scope():
    adapter = FeishuAdapter(settings())
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://open.feishu.cn/open-apis/im/v1/files").mock(
            return_value=httpx.Response(
                400,
                json={"code": 99991679, "msg": "Unauthorized. You do not have permission."},
            )
        )
        with pytest.raises(PlatformError) as excinfo:
            await adapter.send_file(
                account("feishu"),
                "oc_chat_1",
                OutboundFile(filename="hello.txt", mime_type="text/plain", data=b"hello"),
                as_user=True,
            )
    assert excinfo.value.code == "feishu_user_scope_missing"
    assert "im:resource:upload" in excinfo.value.message


@pytest.mark.asyncio
async def test_feishu_send_file_without_a_user_token_for_a_direct_chat():
    adapter = FeishuAdapter(settings())
    bare = AccountContext(
        platform="feishu",
        user_id="user-1",
        platform_user_id="ou_1",
        display_name="测试用户",
        access_token=None,
    )
    with pytest.raises(PlatformError) as excinfo:
        await adapter.send_file(
            bare,
            "oc_chat_1",
            OutboundFile(filename="hello.txt", mime_type="text/plain", data=b"hello"),
            as_user=True,
        )
    assert excinfo.value.code == "feishu_user_token_missing"


def test_outbound_file_dataclass():
    item = OutboundFile(filename="a.txt", mime_type="text/plain", data=b"x")
    assert item.filename == "a.txt"


# --------------------------------------------------------------------------
# P1-3: dws reserves a 5-minute floor for direct file uploads, so a 45s kill
# reported a failure for a send that had already landed.
# --------------------------------------------------------------------------
class _StubProc:
    def __init__(self) -> None:
        self.returncode = 0

    async def communicate(self):
        return b'{"messageId": "dt-file-1"}', b""


class _AuthProc:
    """A healthy ``auth status`` answer naming the expected identity."""

    def __init__(self, argv: list[str]) -> None:
        self.returncode = 0
        user = "staff_1"
        if "--profile" in argv:
            user = argv[argv.index("--profile") + 1].split(":", 1)[-1]
        self._payload = {
            "success": True,
            "authenticated": True,
            # No ``token_valid`` on purpose: the real response carries
            # ``refresh_token_valid`` only, and requiring ``token_valid``
            # would misjudge a healthy session as failed.
            "refresh_token_valid": True,
            "corp_id": "dingTestCorp0000000000000000000000",
            "user_id": user,
        }

    async def communicate(self):
        import json as _json

        return _json.dumps(self._payload).encode(), b""


@pytest.mark.asyncio
async def test_dingtalk_file_send_uses_a_long_timeout(monkeypatch):
    """P1-3: file sends get 360s; text sends keep the 45s default."""
    import asyncio as asyncio_module

    from backend.app.platform.dingtalk import DingTalkAdapter as Adapter

    timeouts: list[float] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            return _AuthProc(argv)
        return _StubProc()

    # The adapter now resolves the caller's full profile first; inject the
    # module-level resolver so no real ``dws profile list`` is spawned.
    async def fake_resolve(settings, user_id):  # noqa: ANN001
        return f"dingTestCorp0000000000000000000000:{user_id}"

    monkeypatch.setattr(
        "backend.app.platform.dingtalk.resolve_dws_profile", fake_resolve
    )

    real_wait_for = asyncio_module.wait_for

    async def spying_wait_for(awaitable, *, timeout):
        timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(asyncio_module, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio_module, "wait_for", spying_wait_for)

    adapter = Adapter(
        settings().model_copy(update={"dingtalk_dws_command": "dws-test"})
    )
    # Pre-check is answered by the same fake process (returncode 0, non-JSON →
    # best-effort pass); it contributes one 10s wait_for.
    await adapter.send_file(
        account("dingtalk"),
        "cid_group_1",
        OutboundFile(filename="报告.pdf", mime_type="application/pdf", data=b"%PDF-1.4"),
        as_user=True,
    )
    assert 360 in timeouts, f"file sends must allow 360s, saw {timeouts}"

    timeouts.clear()
    await adapter.send_text_as_user(account("dingtalk"), "cid_group_1", "hi")
    assert 45 in timeouts, f"text sends must keep the 45s default, saw {timeouts}"


# --------------------------------------------------------------------------
# P1-7: the caption id was thrown away, so the mirror re-ingested Relay's own
# caption as a new inbound message.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dingtalk_bot_file_returns_the_caption_id(monkeypatch):
    """P1-7: the DingTalk bot path must report ``caption_message_id``."""

    async def fake_send_text(self, account, to_platform_id, text, mentions=None):
        from backend.app.platform.base import SendResult

        return SendResult(platform_msg_id="cap-msg-1", raw={})

    monkeypatch.setattr(DingTalkAdapter, "send_text", fake_send_text)
    adapter = DingTalkAdapter(settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__startswith="https://oapi.dingtalk.com/gettoken").mock(
            return_value=httpx.Response(
                200, json={"access_token": "legacy", "expires_in": 7200}
            )
        )
        mock.post("https://oapi.dingtalk.com/media/upload").mock(
            return_value=httpx.Response(200, json={"media_id": "media-1"})
        )
        mock.post("https://api.dingtalk.com/v1.0/oauth2/accessToken").mock(
            return_value=httpx.Response(
                200, json={"accessToken": "v1-token", "expireIn": 7200}
            )
        )
        mock.post("https://api.dingtalk.com/v1.0/robot/groupMessages/send").mock(
            return_value=httpx.Response(200, json={"processQueryKey": "pq-1"})
        )
        result = await adapter.send_file(
            account("dingtalk"),
            "cid_group_1",
            OutboundFile(filename="报告.pdf", mime_type="application/pdf", data=b"%PDF-1.4"),
            text="请看报告",
            as_user=False,
        )
    assert result.raw["caption_message_id"] == "cap-msg-1"
    assert result.platform_msg_id == "pq-1"


@pytest.mark.asyncio
async def test_wecom_official_file_returns_the_caption_id(monkeypatch):
    """P1-7: the WeCom official path must report ``caption_message_id``."""

    async def fake_send_text(self, account, to_platform_id, text, mentions=None):
        from backend.app.platform.base import SendResult

        return SendResult(platform_msg_id="wx-cap-1", raw={})

    monkeypatch.setattr(WeComAdapter, "send_text", fake_send_text)
    adapter = WeComAdapter(settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
            return_value=httpx.Response(
                200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200}
            )
        )
        mock.post("https://qyapi.weixin.qq.com/cgi-bin/media/upload").mock(
            return_value=httpx.Response(200, json={"media_id": "media-2"})
        )
        mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "msgid": "wx-file-1"})
        )
        result = await adapter.send_file(
            account("wecom"),
            "zhangsan",
            OutboundFile(filename="报告.pdf", mime_type="application/pdf", data=b"%PDF-1.4"),
            text="请看报告",
            as_user=False,
        )
    assert result.raw["caption_message_id"] == "wx-cap-1"
    assert result.platform_msg_id == "wx-file-1"
