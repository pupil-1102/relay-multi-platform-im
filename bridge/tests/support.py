"""Contract assertions shared by the bridge tests.

These check the frozen taskboard section 1.2 shape field-by-field: exact key
sets (no missing fields, no invented fields) and exact JSON types (``bool`` is
checked with ``isinstance`` before ``int`` because ``bool`` subclasses ``int``).
"""
from __future__ import annotations

import socket
from datetime import datetime
from pathlib import Path
from typing import Any

#: Shared secret used by the test clients and by spawned subprocesses.
TOKEN = "bridge-test-token"
TOKEN_HEADER = "X-Relay-Token"
REPO_ROOT = Path(__file__).resolve().parents[2]

HEALTH_FIELDS = {
    "ok": bool,
    "state": str,
    "logged_in": bool,
    "version": str,
    "last_event_at": (str, type(None)),
    "queue_depth": int,
}
SELF_FIELDS = {
    "userid": str,
    "name": str,
    "avatar_url": str,
    "corp_id": str,
    "corp_name": str,
}
CAPABILITY_FIELDS = {
    "profile": str,
    "stable_ids": bool,
    "per_message_ts": bool,
    "history_backfill": str,
    "file_original": bool,
    "send_receipt": bool,
    "quote_reply": bool,
    "mentions": bool,
    "contacts": str,
    "group_members": bool,
}
CONVERSATION_FIELDS = {
    "chat_id": str,
    "chat_type": str,
    "title": str,
    "last_msg_at": (str, type(None)),
    "unread": int,
}
MESSAGE_FIELDS = {
    "msg_id": str,
    "chat_id": str,
    "chat_type": str,
    "sender_id": str,
    "sender_name": str,
    "is_self": bool,
    "type": str,
    "text": str,
    "ts": str,
    "ts_precision": str,
    "resources": list,
    "raw": dict,
}
RESOURCE_FIELDS = {
    "resource_id": str,
    "kind": str,
    "filename": str,
    "size": int,
    "mime": str,
}
SEND_FIELDS = {"msg_id": str, "ts": str, "quote_applied": bool}
SEND_FILE_FIELDS = {
    "msg_id": str,
    "ts": str,
    "caption_msg_id": (str, type(None)),
}
CONTACT_FIELDS = {
    "userid": str,
    "name": str,
    "kind": str,
    "avatar_url": str,
}
MEMBER_FIELDS = {"userid": str, "name": str}

MESSAGE_TYPES = {
    "text",
    "image",
    "file",
    "voice",
    "video",
    "link",
    "system",
    "other",
}
TS_PRECISIONS = {"ms", "s", "batch"}
RESOURCE_KINDS = {"image", "file", "voice", "video"}
CONTACT_KINDS = {"internal", "external", "group_member"}
STATES = {"running", "starting", "login_required", "client_not_running", "error"}


def assert_exact_fields(payload: dict[str, Any], expected: dict[str, Any]) -> None:
    assert isinstance(payload, dict), payload
    assert set(payload) == set(expected), (
        f"字段集合不符: 多出 {sorted(set(payload) - set(expected))}, "
        f"缺少 {sorted(set(expected) - set(payload))}"
    )
    for key, expected_type in expected.items():
        value = payload[key]
        # bool must be checked before int: bool is a subclass of int.
        if expected_type is int:
            assert isinstance(value, int) and not isinstance(value, bool), (
                f"{key} 应为 int，实际 {type(value).__name__}: {value!r}"
            )
        else:
            assert isinstance(value, expected_type), (
                f"{key} 类型不符: 期望 {expected_type}, 实际 {type(value).__name__}: {value!r}"
            )


def assert_rfc3339(value: str) -> datetime:
    assert isinstance(value, str) and value, f"时间字段应为非空字符串: {value!r}"
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None, f"RFC3339 必须带时区偏移: {value!r}"
    return parsed


def assert_msg_id(value: str) -> None:
    assert isinstance(value, str) and value
    assert value.startswith("sc:"), f"msg_id 必须带 sc: 前缀: {value!r}"
    assert len(value) <= 180, f"msg_id 超长: {len(value)}"


def assert_health(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, HEALTH_FIELDS)
    assert payload["state"] in STATES
    assert isinstance(payload["queue_depth"], int)
    if payload["last_event_at"] is not None:
        assert_rfc3339(payload["last_event_at"])


def assert_self(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, SELF_FIELDS)


def assert_capabilities(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, CAPABILITY_FIELDS)
    assert payload["profile"] in {"bridge", "uia"}
    assert payload["history_backfill"] in {"full", "window", "none"}
    assert payload["contacts"] in {"directory", "conversation_derived", "none"}


def assert_conversation(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, CONVERSATION_FIELDS)
    assert payload["chat_type"] in {"direct", "group"}
    assert 0 < len(payload["chat_id"]) <= 180
    if payload["last_msg_at"] is not None:
        assert_rfc3339(payload["last_msg_at"])


def assert_resource(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, RESOURCE_FIELDS)
    assert payload["kind"] in RESOURCE_KINDS
    assert 0 < len(payload["resource_id"]) <= 180
    assert isinstance(payload["size"], int) and payload["size"] >= 0
    assert "/" in payload["mime"]


def assert_message(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, MESSAGE_FIELDS)
    assert_msg_id(payload["msg_id"])
    assert 0 < len(payload["chat_id"]) <= 180
    assert payload["chat_type"] in {"direct", "group"}
    assert 0 < len(payload["sender_id"]) <= 160
    assert isinstance(payload["is_self"], bool)
    assert payload["type"] in MESSAGE_TYPES
    assert payload["ts_precision"] in TS_PRECISIONS
    assert_rfc3339(payload["ts"])
    for resource in payload["resources"]:
        assert_resource(resource)


def assert_send(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, SEND_FIELDS)
    assert_msg_id(payload["msg_id"])
    assert_rfc3339(payload["ts"])


def assert_send_file(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, SEND_FILE_FIELDS)
    assert_msg_id(payload["msg_id"])
    assert_rfc3339(payload["ts"])
    if payload["caption_msg_id"] is not None:
        assert_msg_id(payload["caption_msg_id"])


def assert_contact(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, CONTACT_FIELDS)
    assert payload["kind"] in CONTACT_KINDS


def assert_member(payload: dict[str, Any]) -> None:
    assert_exact_fields(payload, MEMBER_FIELDS)
    assert payload["userid"]


def assert_envelope(
    payload: dict[str, Any], *, code: str, retryable: bool | None = None
) -> None:
    assert isinstance(payload, dict), payload
    assert set(payload) == {"error"}, f"错误体应只有 error 键: {payload!r}"
    error = payload["error"]
    assert isinstance(error, dict)
    assert set(error) == {"code", "message", "retryable"}, error
    assert error["code"] == code, error
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["retryable"], bool)
    if retryable is not None:
        assert error["retryable"] is retryable, error


def no_traceback(raw_text: str) -> None:
    lowered = raw_text.lower()
    for marker in ("traceback (most recent call last)", "runtimeerror", "stack trace"):
        assert marker not in lowered, f"响应泄漏了内部堆栈信息: {marker}"


def free_port() -> int:
    """Reserve an ephemeral port for a spawned bridge process."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


__all__ = [
    "REPO_ROOT",
    "TOKEN",
    "TOKEN_HEADER",
    "assert_capabilities",
    "assert_contact",
    "assert_conversation",
    "assert_envelope",
    "assert_exact_fields",
    "assert_health",
    "assert_member",
    "assert_message",
    "assert_msg_id",
    "assert_resource",
    "assert_rfc3339",
    "assert_self",
    "assert_send",
    "assert_send_file",
    "free_port",
    "no_traceback",
]
