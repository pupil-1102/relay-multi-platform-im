from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from ..models import FileRecord, FileView, Message, PlatformAccount, Task, TaskLink, User
from .emoji import normalize_feishu_emoji

# ``services/send.py`` prefixes a failed send's error with ``[code]`` (there is
# no error_code column, and adding one needs a migration). Extract it back so
# the client can branch on the code instead of matching Chinese prose.
_ERROR_CODE_RE = re.compile(r"^\[([A-Za-z0-9_]+)\]")

# Outbound channel identity, added 2026-12-15 (P2-1). The machine key is
# stored in ``messages.raw_json["channel"]`` by send.py (adapters tag their
# SendResult.raw); the label is what the message bubble shows. The tag answers
# "did this go out as the operator, or as a bot/application?", which matters
# because the same conversation can carry both identities.
CHANNEL_LABELS: dict[str, str] = {
    "wecom_mcp": "企业微信·本人身份（MCP）",
    "wecom_personal": "企业微信·本人身份",
    "wecom_app": "企业微信·应用",
    "aibot": "企业微信·机器人",
    "aibot_proactive": "企业微信·机器人",
    "feishu_user": "飞书·本人身份",
    "feishu_app": "飞书·机器人/应用",
    "dingtalk_user": "钉钉·本人身份",
    "dingtalk_bot": "钉钉·机器人",
}


def _raw_dict(raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def outbound_channel(message: Message) -> str | None:
    """Machine channel key for an outbound message, or None when unknown.

    New rows carry ``raw_json["channel"]`` written by send.py. Historical rows
    (before the marker existed) are inferred only where the raw payload makes
    the identity unambiguous; anything else stays None so the UI can degrade
    to plain "已发送" instead of inventing an identity.
    """
    if message.direction != "outbound":
        return None
    raw = _raw_dict(message.raw_json)
    explicit = raw.get("channel")
    if isinstance(explicit, str) and explicit in CHANNEL_LABELS:
        return explicit
    platform = message.platform
    if platform == "wecom":
        if raw.get("mcp_chat_id") or raw.get("source") == "wecom_mcp":
            return "wecom_mcp"
        if raw.get("aibotid"):
            return "aibot"
        # Official app /message/send response: errcode + msgid. The personal
        # bridge responds with msg_id (snake_case) and no errcode.
        if "errcode" in raw and "msgid" in raw:
            return "wecom_app"
        if "msg_id" in raw and "errcode" not in raw:
            return "wecom_personal"
        return None
    if platform == "dingtalk":
        if raw.get("identity") == "user" or raw.get("messageAiSendFlag") == "DWS":
            return "dingtalk_user"
        if "processQueryKey" in raw:
            return "dingtalk_bot"
        return None
    # Feishu message payloads look the same whether they were sent with the
    # tenant token or the user token; a legacy row cannot be classified.
    return None


def sender_identity(message: Message) -> str | None:
    """Human-readable identity label for the bubble, or None when unknown."""
    channel = outbound_channel(message)
    return CHANNEL_LABELS.get(channel) if channel else None


def _error_code(error: str | None) -> str | None:
    if not error:
        return None
    match = _ERROR_CODE_RE.match(error)
    return match.group(1) if match else None


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def user_payload(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "display_name": user.display_name,
        "email": user.email,
        "avatar_url": user.avatar_url,
    }


def account_payload(account: PlatformAccount) -> dict[str, Any]:
    return {
        "platform": account.platform,
        "display_name": account.display_name,
        "status": account.status,
        "platform_user_id": account.platform_user_id,
    }


def file_payload(file: FileRecord, view: FileView | None = None, message: Message | None = None) -> dict[str, Any]:
    return {
        "id": file.id,
        "filename": file.filename,
        "mime_type": file.mime_type,
        "size_bytes": file.size_bytes,
        "platform": file.platform,
        "message_id": file.message_id,
        "download_status": file.download_status,
        "created_at": iso(file.created_at),
        "opened": bool(view and view.open_count),
        "last_opened_at": iso(view.last_opened_at) if view else None,
        "open_count": view.open_count if view else 0,
        "sender_name": message.sender_name if message else None,
        "message_text": (message.text[:140] if message and message.text else None),
    }


def message_payload(
    message: Message,
    *,
    files: list[dict[str, Any]] | None = None,
    task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": message.id,
        "platform": message.platform,
        "direction": message.direction,
        "text": normalize_feishu_emoji(message.text) if message.platform == "feishu" else message.text,
        "content_type": message.content_type,
        "sender_name": message.sender_name,
        "sender_user_id": message.sender_user_id,
        "platform_chat_id": message.platform_chat_id,
        "chat_type": message.chat_type,
        "task_id": message.task_id,
        "auto_reply_rule_id": message.auto_reply_rule_id,
        "reply_to_message_id": message.reply_to_message_id,
        "reply_to_platform_msg_id": message.reply_to_platform_msg_id,
        "delivery_status": message.delivery_status,
        "error": message.error,
        "error_code": _error_code(message.error),
        # Additive fields (P2-1): machine key + display label. Both are None
        # for inbound rows, unknown channels and legacy rows we cannot
        # classify, so older clients and old data keep working unchanged.
        "channel": outbound_channel(message),
        "sender_identity": sender_identity(message),
        "created_at": iso(message.created_at),
        "files": files or [],
        "task": task,
    }


def task_brief(task: Task | None) -> dict[str, Any] | None:
    if task is None:
        return None
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "sync_state": task.sync_state,
        "source_platform": task.source_platform,
    }


def message_brief(message: Message | None) -> dict[str, Any] | None:
    if message is None:
        return None
    text = message.text.strip()
    if len(text) > 180:
        text = text[:180] + "…"
    return {
        "id": message.id,
        "platform": message.platform,
        "text": text,
        "sender_name": message.sender_name,
        "chat_type": message.chat_type,
        "created_at": iso(message.created_at),
    }


def link_payload(link: TaskLink) -> dict[str, Any]:
    return {
        "id": link.id,
        "platform": link.platform,
        "platform_task_id": link.platform_task_id,
        "platform_status": link.platform_status,
        "last_synced_at": iso(link.last_synced_at),
        "state": link.link_state,
        "sync_pending": bool(link.sync_token and link.expected_until),
    }


def task_payload(
    task: Task,
    *,
    source_message: Message | None = None,
    assignee_name: str | None = None,
    links: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "status": task.status,
        "source_platform": task.source_platform,
        "source_message_id": task.source_message_id,
        "origin": task.origin,
        "assignee_id": task.assignee_id,
        "assignee_name": assignee_name,
        "due_at": iso(task.due_at),
        # Reminder columns. New keys only; every pre-existing key above is
        # untouched so existing clients keep parsing this payload.
        "remind_before_minutes": task.remind_before_minutes,
        "remind_at": iso(task.remind_at),
        "reminded_at": iso(task.reminded_at),
        "remind_dismissed_at": iso(task.remind_dismissed_at),
        "priority": task.priority,
        "sync_state": task.sync_state,
        "sync_error": task.sync_error,
        "version": task.version,
        "created_at": iso(task.created_at),
        "updated_at": iso(task.updated_at),
        "closed_at": iso(task.closed_at),
        "links": links if links is not None else [link_payload(link) for link in task.links],
        "source_message": message_brief(source_message),
    }


def contact_payload(user: User, accounts: list[PlatformAccount]) -> dict[str, Any]:
    return {
        "id": user.id,
        "display_name": user.display_name,
        "email": user.email,
        "initials": (user.display_name or "?")[:2],
        "platforms": [
            {
                "platform": account.platform,
                "handle": account.platform_user_id,
                "display_name": account.display_name,
            }
            for account in accounts
        ],
    }
