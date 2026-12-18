"""Regression: starting a 1:1 DingTalk chat must look at p2p conversations too.

``+conversation-list`` returns GROUP chats only unless ``--types`` says
otherwise, so ``resolve_dingtalk_conversation`` could never find a 1:1 cid and
the caller failed with "未能解析钉钉单聊会话 ID（cid…）".

These tests call the real function with ``_run_dws_json`` stubbed, so the argv
it builds is asserted directly — a mock of the whole function (as the existing
``test_conversations_start.py`` does) cannot catch this.
"""
from __future__ import annotations

import sys
from typing import Any

import pytest

sys.stdout.reconfigure(encoding="utf-8")

from backend.app.config import Settings  # noqa: E402
from backend.app.services import contacts as contacts_service  # noqa: E402


def _settings() -> Settings:
    return Settings(_env_file=None, dingtalk_dws_command="dws-test")


@pytest.mark.asyncio
async def test_resolution_asks_for_p2p_conversations(monkeypatch):
    captured: dict[str, Any] = {}

    async def fake_run(settings, args, *, profile):  # noqa: ANN001
        captured["args"] = list(args)
        captured["profile"] = profile
        return {"conversations": []}

    monkeypatch.setattr(contacts_service, "_run_dws_json", fake_run)

    await contacts_service.resolve_dingtalk_conversation(
        _settings(), "周予安", profile="corp:user"
    )

    args = captured["args"]
    assert "chat" in args and "+conversation-list" in args
    assert "--page-all" in args
    # The defect: without --types the CLI returns group chats only.
    assert "--types" in args, args
    types_value = args[args.index("--types") + 1]
    assert "p2p" in types_value, types_value
    assert "group" in types_value, types_value
    # Still profile-scoped (contract I-7).
    assert captured["profile"] == "corp:user"


@pytest.mark.asyncio
async def test_a_p2p_conversation_is_resolved_by_name(monkeypatch):
    async def fake_run(settings, args, *, profile):  # noqa: ANN001
        return {
            "conversations": [
                {
                    "conversationName": "群聊",
                    "openConversationId": "cid_group_1",
                    "conversationType": "group",
                },
                {
                    "conversationName": "周予安",
                    "openConversationId": "cid_p2p_1",
                    "conversationType": "direct",
                },
            ]
        }

    monkeypatch.setattr(contacts_service, "_run_dws_json", fake_run)

    resolved = await contacts_service.resolve_dingtalk_conversation(
        _settings(), "周予安", profile="corp:user"
    )
    assert resolved == "cid_p2p_1"


@pytest.mark.asyncio
async def test_an_unknown_name_resolves_to_nothing(monkeypatch):
    """dws only knows conversations that already exist; no match -> empty.

    The caller turns that into the "先给对方发一条消息" 502, which is the
    correct failure for a person never messaged.
    """

    async def fake_run(settings, args, *, profile):  # noqa: ANN001
        return {"conversations": [{"conversationName": "别人", "openConversationId": "cid_x"}]}

    monkeypatch.setattr(contacts_service, "_run_dws_json", fake_run)

    assert (
        await contacts_service.resolve_dingtalk_conversation(
            _settings(), "周予安", profile="corp:user"
        )
        == ""
    )


@pytest.mark.asyncio
async def test_a_blank_name_short_circuits_without_calling_dws(monkeypatch):
    called = {"n": 0}

    async def fake_run(settings, args, *, profile):  # noqa: ANN001
        called["n"] += 1
        return {"conversations": []}

    monkeypatch.setattr(contacts_service, "_run_dws_json", fake_run)

    assert (
        await contacts_service.resolve_dingtalk_conversation(
            _settings(), "   ", profile="corp:user"
        )
        == ""
    )
    assert called["n"] == 0, "a blank name must not spawn dws"
