"""Wire models for contract v1.

Field names and types mirror ``docs/wecom-p0-taskboard.md`` section 1.2 exactly —
nothing more, nothing less. ``extra="forbid"`` means a driver payload with an
invented field fails loudly in development instead of leaking into Relay.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

AGENT_STATES = ("running", "starting", "login_required", "client_not_running", "error")
CHAT_TYPES = ("direct", "group")
MESSAGE_TYPES = ("text", "image", "file", "voice", "video", "link", "system", "other")
TS_PRECISIONS = ("ms", "s", "batch")
RESOURCE_KINDS = ("image", "file", "voice", "video")
CONTACT_KINDS = ("internal", "external", "group_member")
HISTORY_BACKFILL = ("full", "window", "none")
CONTACTS_MODES = ("directory", "conversation_derived", "none")
PROFILES = ("bridge", "uia")

AgentState = Literal["running", "starting", "login_required", "client_not_running", "error"]
ChatType = Literal["direct", "group"]
MessageType = Literal["text", "image", "file", "voice", "video", "link", "system", "other"]
TsPrecision = Literal["ms", "s", "batch"]
ResourceKind = Literal["image", "file", "voice", "video"]
ContactKind = Literal["internal", "external", "group_member"]
HistoryBackfill = Literal["full", "window", "none"]
ContactsMode = Literal["directory", "conversation_derived", "none"]
Profile = Literal["bridge", "uia"]


class _ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ----------------------------------------------------------------- responses


class HealthResponse(_ContractModel):
    ok: bool
    state: AgentState
    logged_in: bool
    version: str
    last_event_at: str | None
    queue_depth: int


class SelfResponse(_ContractModel):
    userid: str
    name: str
    avatar_url: str
    corp_id: str
    corp_name: str


class CapabilitiesResponse(_ContractModel):
    profile: Profile
    stable_ids: bool
    per_message_ts: bool
    history_backfill: HistoryBackfill
    file_original: bool
    send_receipt: bool
    quote_reply: bool
    mentions: bool
    contacts: ContactsMode
    group_members: bool


class ConversationItem(_ContractModel):
    chat_id: str
    chat_type: ChatType
    title: str
    last_msg_at: str | None
    unread: int


class ConversationsResponse(_ContractModel):
    items: list[ConversationItem]
    next_cursor: str | None


class ResourceRef(_ContractModel):
    resource_id: str
    kind: ResourceKind
    filename: str
    size: int
    mime: str


class MessageResponse(_ContractModel):
    msg_id: str = Field(max_length=180)
    chat_id: str = Field(max_length=180)
    chat_type: ChatType
    sender_id: str = Field(max_length=160)
    sender_name: str
    is_self: bool
    type: MessageType
    text: str
    ts: str
    ts_precision: TsPrecision
    resources: list[ResourceRef]
    raw: dict[str, Any]


class MessagesResponse(_ContractModel):
    items: list[MessageResponse]
    next_cursor: str | None


class SendResponse(_ContractModel):
    msg_id: str = Field(max_length=180)
    ts: str
    quote_applied: bool


class SendFileResponse(_ContractModel):
    msg_id: str = Field(max_length=180)
    ts: str
    caption_msg_id: str | None = Field(default=None, max_length=180)


class ContactItem(_ContractModel):
    userid: str
    name: str
    kind: ContactKind
    avatar_url: str


class ContactsResponse(_ContractModel):
    items: list[ContactItem]


class MemberItem(_ContractModel):
    userid: str
    name: str


class MembersResponse(_ContractModel):
    items: list[MemberItem]


# ------------------------------------------------------------------ requests


class MentionInput(_ContractModel):
    userid: str = Field(min_length=1, max_length=160)
    name: str = ""


class SendRequest(_ContractModel):
    chat_id: str = Field(min_length=1, max_length=180)
    chat_type: ChatType = "direct"
    text: str
    reply_to_msg_id: str | None = Field(default=None, max_length=200)
    mentions: list[MentionInput] = Field(default_factory=list)
    client_msg_id: str | None = Field(default=None, max_length=200)


__all__ = [
    "AGENT_STATES",
    "CHAT_TYPES",
    "CONTACT_KINDS",
    "CONTACTS_MODES",
    "HISTORY_BACKFILL",
    "MESSAGE_TYPES",
    "PROFILES",
    "RESOURCE_KINDS",
    "TS_PRECISIONS",
    "CapabilitiesResponse",
    "ContactItem",
    "ContactsResponse",
    "ConversationItem",
    "ConversationsResponse",
    "HealthResponse",
    "MemberItem",
    "MembersResponse",
    "MessageResponse",
    "MessagesResponse",
    "ResourceRef",
    "SelfResponse",
    "SendFileResponse",
    "SendRequest",
    "SendResponse",
]
