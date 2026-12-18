from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

# Reminder lead time. 30 minutes is the product default ("提醒我提前 30 分钟");
# the upper bound only exists to reject nonsense such as 10**9, which would
# push remind_at decades into the past and fire immediately.
DEFAULT_REMIND_LEAD_MINUTES = 30
DEFAULT_REMIND_LEAD_MINUTES_MAX = 60 * 24 * 30


class SendRequest(BaseModel):
    platform: Literal["feishu", "dingtalk", "wecom"]
    to_user_id: str | None = None
    to_handle: str | None = None
    text: str = Field(min_length=1, max_length=8000)
    client_msg_id: str | None = None
    reply_to_message_id: str | None = None
    # Optional conversation context. Without these an ``oc_`` p2p handle was
    # guessed as a group chat and the send used the wrong (bot) identity.
    chat_id: str | None = None
    chat_type: Literal["direct", "group"] | None = None


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)
    display_name: str | None = Field(default=None, max_length=120)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class PasswordRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)
    current_password: str | None = Field(default=None, max_length=128)


class DingTalkQrCallbackRequest(BaseModel):
    """Result of the embedded ``DTFrameLogin`` QR login.

    ``auth_code`` is a credential: it travels in the POST body only, never in a
    URL query (which would land in history, Referer and access logs).
    """

    auth_code: str = Field(min_length=1, max_length=512)
    state: str = Field(min_length=1, max_length=256)


class DwsFlowRequest(BaseModel):
    """Opaque handle of a dws authorization flow started by this user."""

    flow_id: str = Field(min_length=8, max_length=128)


class PlatformConfigRequest(BaseModel):
    enabled: bool = False
    values: dict[str, str | bool | None] = Field(default_factory=dict)


class AutoReplyRuleRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    platform: Literal["feishu", "dingtalk", "wecom"] | None = None
    match_type: Literal["keyword", "any"] = "keyword"
    keywords: str = Field(default="", max_length=1000)
    reply_text: str = Field(min_length=1, max_length=2000)
    attachment_file_id: str | None = Field(default=None, max_length=32)
    enabled: bool = True
    priority: int = Field(default=100, ge=0, le=9999)
    cooldown_seconds: int = Field(default=30, ge=0, le=86400)


class CreateTaskRequest(BaseModel):
    source_message_id: str
    title: str | None = None
    description: str | None = None
    assignee_id: str | None = None
    due_at: datetime | None = None
    sync_platform: bool = True
    # Lead time for the due reminder. Omitted + due_at set => DEFAULT_REMIND_LEAD_MINUTES.
    # Explicitly null => no reminder for this task. The route distinguishes the two
    # with ``model_fields_set``, because both look like ``None`` on the field itself.
    remind_before_minutes: int | None = Field(default=None, ge=0, le=DEFAULT_REMIND_LEAD_MINUTES_MAX)


class UpdateTaskRequest(BaseModel):
    """Partial edit of a task. Every field is optional; unset means "leave alone".

    ``remind_before_minutes`` follows the same rule as on create: omitted keeps
    the current lead, explicit null cancels the reminder.
    """

    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = None
    due_at: datetime | None = None
    clear_due_at: bool = False
    remind_before_minutes: int | None = Field(default=None, ge=0, le=DEFAULT_REMIND_LEAD_MINUTES_MAX)


class TaskActionRequest(BaseModel):
    client_action_id: str = Field(min_length=4, max_length=80)
    action_type: str = "action"
    reply_text: str | None = Field(default=None, max_length=8000)
    target_status: Literal["open", "in_progress", "done"] | None = None


class TaskExtractRequest(BaseModel):
    """Either a stored message or raw text. Cross-field rules live in the route."""

    message_id: str | None = Field(default=None, max_length=32)
    text: str | None = Field(default=None, min_length=1, max_length=8000)


class WeComLinkRequest(BaseModel):
    todo_id: str = Field(min_length=2, max_length=200)


class SimulateMessageRequest(BaseModel):
    platform: Literal["feishu", "dingtalk", "wecom"] = "feishu"
    text: str = Field(min_length=1)
    sender_name: str = "模拟用户"
    sender_handle: str = "ou_sim"
    chat_id: str = "sim_chat"
    chat_type: Literal["direct", "group"] = "direct"


class SimulateTaskEventRequest(BaseModel):
    platform: Literal["feishu", "dingtalk", "wecom"] = "feishu"
    platform_task_id: str
    status: Literal["open", "in_progress", "done"]
    title: str = ""
    event_id: str | None = None


class SimulatePlatformTaskRequest(BaseModel):
    platform: Literal["feishu", "dingtalk", "wecom"] = "feishu"
    platform_task_id: str
    status: Literal["open", "in_progress", "done"]
