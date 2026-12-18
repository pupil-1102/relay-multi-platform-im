"""Regression: every dws user-identity send must disable the AI badge.

dws defaults ``--ai-tag`` to true, so a message Relay sends on the operator's
behalf arrives badged "通过AI发送". That misreports who sent it, which is the
whole point of the identity work. Both argv builders in ``dingtalk.py`` are
checked: ``_dws_send`` (``+messages-send``) and the hand-written reply path
(``+messages-reply``), which is a separate argv and was easy to miss.
"""
from __future__ import annotations

import sys
from typing import Any

import pytest

sys.stdout.reconfigure(encoding="utf-8")

from backend.app.config import Settings  # noqa: E402
from backend.app.platform import dingtalk as module  # noqa: E402
from backend.app.platform.dingtalk import DingTalkAdapter  # noqa: E402


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, dingtalk_dws_command="dws-test", **overrides)


def _capture_send(monkeypatch, adapter: DingTalkAdapter) -> list[str]:
    captured: list[str] = []

    async def fake_ensure(user_id: str) -> str:
        return "corp:user"

    async def fake_exec(*args: Any, **kwargs: Any):
        captured.extend(str(a) for a in args)
        raise RuntimeError("stop here — argv already captured")

    monkeypatch.setattr(adapter, "_ensure_dws_auth", fake_ensure)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_exec)
    return captured


@pytest.mark.asyncio
async def test_messages_send_disables_the_ai_badge(monkeypatch):
    adapter = DingTalkAdapter(_settings())
    captured = _capture_send(monkeypatch, adapter)

    with pytest.raises(RuntimeError):
        await adapter._dws_send(["--text", "hi"], user_id="user-1")

    assert "--ai-tag=false" in captured, captured
    # Guard the shape: it must be a single token, not "--ai-tag false".
    assert captured.count("--ai-tag=false") == 1
    assert "--ai-tag" not in [a for a in captured if a != "--ai-tag=false"]


@pytest.mark.asyncio
async def test_messages_reply_disables_the_ai_badge(monkeypatch):
    """The reply path builds its own argv and must not be forgotten."""
    from backend.app.platform.base import AccountContext, MessageRef

    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    captured: list[str] = []

    async def fake_ensure(user_id: str) -> str:
        return "corp:user"

    async def fake_target_args(**kwargs: Any) -> list[str]:
        return ["--open-dingtalk-id", "D_open_id"]

    async def fake_exec(*args: Any, **kwargs: Any):
        captured.extend(str(a) for a in args)
        raise RuntimeError("stop here — argv already captured")

    monkeypatch.setattr(adapter, "_ensure_dws_auth", fake_ensure)
    monkeypatch.setattr(adapter, "_direct_target_args", fake_target_args)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_exec)

    account = AccountContext(
        platform="dingtalk", user_id="u1", platform_user_id="user-1"
    )
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="om_1",
        chat_id="cid_1",
        chat_type="direct",
        sender_platform_id="peer",
        source_raw={"mirror": True},
    )

    with pytest.raises(RuntimeError):
        await adapter._reply_one_to_one(account, ref, "hi")

    assert "+messages-reply" in captured, captured
    assert "--ai-tag=false" in captured, captured


def test_no_dws_send_path_omits_the_flag():
    """Static guard: both argv builders mention the flag."""
    import inspect

    send_src = inspect.getsource(DingTalkAdapter._dws_send)
    reply_src = inspect.getsource(DingTalkAdapter._reply_one_to_one)
    assert '"--ai-tag=false"' in send_src, "send path lost the flag"
    assert '"--ai-tag=false"' in reply_src, "reply path lost the flag"
