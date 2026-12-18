"""The aibot reply channel rejects text frames with errcode 40008.

Pins the fix: a finished stream is used, and an ack rejection is translated into
a PlatformError with a code instead of leaking an opaque Exception.
"""
from __future__ import annotations

import pytest

from backend.app.platform.base import PlatformError


def _runner(app):
    from backend.app.services.runners import WeComRunner

    return WeComRunner(
        app.state.settings, app.state.db, app.state.adapters, app.state.bus,
        owner_id="owner-1",
    )


class _OkClient:
    def __init__(self) -> None:
        self.calls: list[tuple[dict, dict]] = []

    async def reply(self, frame, body):  # noqa: ANN001
        self.calls.append((frame, body))
        return {"errcode": 0}


class _RejectingClient:
    """Mimics the SDK: an ack rejection surfaces as a generic Exception."""

    def __init__(self, message: str) -> None:
        self._message = message
        self.calls: list[tuple[dict, dict]] = []

    async def reply(self, frame, body):  # noqa: ANN001
        self.calls.append((frame, body))
        raise Exception(self._message)


def _frame() -> dict:
    return {"headers": {"req_id": "req-1"},
            "body": {"msgid": "msg-1", "msgtype": "text"}}


async def test_reply_uses_a_finished_stream(app):
    runner = _runner(app)
    runner.client = _OkClient()
    runner.remember_frame("msg-1", _frame())

    await runner.reply_in_conversation("msg-1", "你好")

    body = runner.client.calls[0][1]
    assert body["msgtype"] == "stream"
    assert body["stream"]["finish"] is True
    assert body["stream"]["content"] == "你好"


async def test_40008_becomes_a_platform_error(app):
    """The exact production failure: invalid message type on the ack."""
    runner = _runner(app)
    runner.client = _RejectingClient(
        "Reply ack error: errcode=40008, errmsg=invalid message type"
    )
    runner.remember_frame("msg-1", _frame())

    with pytest.raises(PlatformError) as excinfo:
        await runner.reply_in_conversation("msg-1", "你好")

    assert excinfo.value.code == "wecom_aibot_bad_msgtype"
    assert excinfo.value.message


async def test_other_ack_errors_get_their_own_code(app):
    runner = _runner(app)
    runner.client = _RejectingClient("Reply ack error: errcode=45009, rate limit")
    runner.remember_frame("msg-1", _frame())

    with pytest.raises(PlatformError) as excinfo:
        await runner.reply_in_conversation("msg-1", "你好")

    assert excinfo.value.code == "wecom_aibot_reply_failed"
    assert "45009" in excinfo.value.message


async def test_missing_frame_still_raises_frame_missing(app):
    runner = _runner(app)
    runner.client = _OkClient()

    with pytest.raises(PlatformError) as excinfo:
        await runner.reply_in_conversation("nope", "你好")

    assert excinfo.value.code == "wecom_aibot_frame_missing"
