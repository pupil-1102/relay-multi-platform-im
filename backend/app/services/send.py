from __future__ import annotations

import asyncio
import inspect
import json
import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import utcnow
from ..models import Direction, FileRecord, FileStatus, Message, Platform, ProcessedEvent, User
from ..platform.base import AccountContext, MessageRef, OutboundFile, PlatformError
from ..platform.feishu import MAX_FILE_BYTES as FEISHU_MAX_FILE_BYTES
from ..platform.registry import AdapterRegistry
from .accounts import context_for_user
from .events import EventBus
from .files import save_bytes
from .payloads import file_payload, message_payload
from .resilience import platform_gate

logger = logging.getLogger(__name__)


async def _dingtalk_account_display_name(
    session: AsyncSession, platform_user_id: str
) -> str | None:
    """``platform_accounts.display_name`` for a DingTalk userId.

    This is the ONLY field allowed as a ``contact user search`` keyword
    alongside ``messages.sender_name``. ``users.display_name`` is deliberately
    not consulted: two local Relay users are both named 测试甲 and each binds a
    different, real dws profile, so searching that name would match two people.
    """
    if not platform_user_id:
        return None
    from ..models import PlatformAccount

    return await session.scalar(
        select(PlatformAccount.display_name).where(
            PlatformAccount.platform == "dingtalk",
            PlatformAccount.platform_user_id == platform_user_id,
        )
    )


async def _dingtalk_mentions_with_keyword(
    session: AsyncSession, mentions: list[dict[str, str]] | None
) -> list[dict[str, str]] | None:
    """Attach the backend-resolved ``keyword`` to each @-mention.

    The adapter must not query the database itself (it is a per-platform
    singleton holding only settings), so the keyword is resolved here and
    injected. ``mention["name"]`` — the front-end's label, which comes from
    ``users.display_name`` — is kept for rewriting the body text but is never
    a search input.
    """
    if not mentions:
        return mentions
    enriched: list[dict[str, str]] = []
    for item in mentions:
        entry = dict(item)
        keyword = await _dingtalk_account_display_name(session, str(entry.get("id") or ""))
        if keyword:
            entry["keyword"] = keyword
        enriched.append(entry)
    return enriched


def _parse_source_raw(raw_json: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_json) if raw_json else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _accepts_kwarg(fn: Any, name: str) -> bool:
    """Whether an adapter method accepts a given keyword argument.

    Only the Feishu adapter consumes client_msg_id/chat_id for uuid
    idempotency; other adapters (and MockAdapter in demo mode) keep their
    original signatures. Inspect instead of forcing every adapter to change.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get(name)
    if param is not None and param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY):
        return True
    return any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values())


# Whitelisted keys from an adapter's SendResult.raw that are persisted into
# ``messages.raw_json`` for the outbound identity label (P2-1). Only routing /
# receipt metadata is kept: no tokens, no headers, no raw API bodies (other
# than the tiny chat/msg ids already stored in dedicated columns). ``chat_id``
# is deliberately NOT copied here — send.py already treats it as the canonical
# conversation key, and WeCom MCP's ``mcp_chat_id`` must stay separate so it is
# never mistaken for the conversation key.
_RAW_PERSIST_KEYS = (
    "channel",
    "identity",
    "source",
    "mcp_chat_id",
    "aibotid",
    "messageAiSendFlag",
    "quote_applied",
    "quote_fallback",
    "quote_unsupported",
    "caption_message_id",
    "caption_channel",
    "caption_error",
    "errmsg",
    "errcode",
    "msgid",
    "msg_id",
    "message_id",
    "messageId",
)
_RAW_PERSIST_TOKEN_HINTS = ("token", "secret", "authorization", "password", "apikey", "api_key")

# Longest string value persisted, so a large provider echo cannot bloat the row.
_RAW_PERSIST_MAX_LEN = 200


def _persistable_raw(raw: Any) -> dict[str, Any] | None:
    """Extract the safe, small subset of an adapter's SendResult.raw."""
    if not isinstance(raw, dict):
        return None
    kept: dict[str, Any] = {}
    for key in _RAW_PERSIST_KEYS:
        if key not in raw:
            continue
        lower = key.lower()
        if any(hint in lower for hint in _RAW_PERSIST_TOKEN_HINTS):
            continue
        value = raw[key]
        if isinstance(value, str):
            if not value or len(value) > _RAW_PERSIST_MAX_LEN:
                continue
            kept[key] = value
        elif isinstance(value, (int, float, bool)):
            kept[key] = value
    return kept or None


# Machine channel keys the UI knows how to label (see payloads.CHANNEL_LABELS).
_KNOWN_CHANNELS = {
    "wecom_mcp",
    "wecom_personal",
    "wecom_app",
    "aibot",
    "aibot_proactive",
    "feishu_user",
    "feishu_app",
    "dingtalk_user",
    "dingtalk_bot",
}


def _record_send_raw(message: Message, result_raw: Any) -> None:
    """Persist the channel marker onto the outbound row after a successful send.

    Existing raw_json keys are preserved; only the whitelisted keys above are
    merged. An adapter-provided channel wins over anything already stored,
    because it names the path that actually carried this send. Never raises: a
    malformed body must not turn a delivered message into a failure.
    """
    persisted = _persistable_raw(result_raw)
    if not persisted:
        return
    try:
        existing = _parse_source_raw(message.raw_json)
        if message.raw_json and message.raw_json.strip() not in ("", "null") and not existing:
            # Unparseable/non-object legacy raw_json: leave it untouched rather
            # than silently replacing content we do not understand.
            return
        channel = persisted.get("channel")
        merged = dict(existing)
        for key, value in persisted.items():
            if key != "channel":
                merged[key] = value
        if isinstance(channel, str) and channel in _KNOWN_CHANNELS:
            merged["channel"] = channel
        elif not (
            isinstance(existing.get("channel"), str)
            and existing["channel"] in _KNOWN_CHANNELS
        ):
            merged.pop("channel", None)
        message.raw_json = json.dumps(merged, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - tagging must never fail a delivered send
        logger.debug("Could not persist outbound channel marker", exc_info=True)


def sent_marker(owner_id: str, platform_msg_id: str) -> str:
    """Owner-scoped ProcessedEvent id (no schema migration needed)."""
    return f"sent:{owner_id}:{platform_msg_id}"


def legacy_sent_marker(platform_msg_id: str) -> str:
    """Pre-R-08 marker, still readable so old rows keep working."""
    return f"sent:{platform_msg_id}"


def _error_text(exc: PlatformError) -> str:
    """Render a PlatformError for ``Message.error`` — code first, then text.

    ``PlatformError.code`` used to be dropped here, so a failed send told the
    operator nothing about whether to retry, re-login or fix configuration.
    The code is prefixed into the text (no schema migration); ``payloads``
    extracts it back into a structured ``error_code`` field and the API layer
    keeps returning a plain string (the frontend only parses string/array
    ``detail``).

    ``message`` is guaranteed non-empty: an adapter that raises
    ``PlatformError("")`` still yields a readable class name.
    """
    text = (exc.message or "").strip() or exc.__class__.__name__
    return f"[{exc.code}] {text}"


# Prefixes that denote an actual platform conversation id. A bare ``ou_``
# open_id, email or mobile is a *recipient*, not a chat: passing it as the
# adapter's ``chat_id`` makes Feishu treat it as a ``chat_id`` receive_id and
# reply ``invalid receive_id`` (this broke "start a private chat from the
# contact directory"). The adapter must decide the receive_id_type from
# ``to_platform_id`` in that case, and will write back the real ``oc_`` chat id
# returned by Feishu.
_CONVERSATION_ID_PREFIXES = ("oc_", "cid", "$")


def _is_conversation_chat_id(value: str | None) -> bool:
    return bool(value) and str(value).startswith(_CONVERSATION_ID_PREFIXES)


def _adapter_chat_id(chat_id: str | None) -> str | None:
    """Only forward a genuine conversation id to the platform adapter."""
    return chat_id if _is_conversation_chat_id(chat_id) else None


async def _register_sent(
    session: AsyncSession, *, owner_id: str, platform: str, platform_msg_id: str, event_type: str
) -> None:
    """Idempotently mark a message Relay itself sent (mirror dedupe)."""
    event_id = sent_marker(owner_id, platform_msg_id)
    known = await session.scalar(
        select(ProcessedEvent.id).where(
            ProcessedEvent.platform == platform,
            ProcessedEvent.event_id == event_id,
        )
    )
    if known is None:
        session.add(
            ProcessedEvent(
                platform=platform,
                event_id=event_id,
                event_type=event_type,
                outcome="sent",
            )
        )


def wecom_personal_ready(settings: Settings) -> bool:
    """Whether the WeCom personal bridge is actually usable.

    ``wecom_personal_enabled`` alone is not enough: when the flag is set via
    the environment but the address/token are missing, WeComAdapter still
    falls back to the official/aibot paths. Using the flag alone would route
    sends into ``send_text_as_user`` (which raises CapabilityError) and would
    wrongly put official API calls in the fast "wecom_personal" rate-limit
    bucket.
    """
    return bool(
        settings.wecom_personal_enabled
        and (settings.wecom_personal_base_url or "").strip()
        and (settings.wecom_personal_token or "").strip()
    )


def _gate_key(platform: str, settings: Settings) -> str:
    """Pick the rate-limit bucket for a platform call.

    The WeCom personal bridge is a local HTTP hop, not a platform API, so it
    must not inherit the 2.5s interval that exists for the official app API.
    """
    if platform == "wecom" and wecom_personal_ready(settings):
        return "wecom_personal"
    return platform


async def _resolve_handle(
    session: AsyncSession,
    *,
    owner: User,
    platform: str,
    to_user_id: str | None,
    to_handle: str | None,
) -> str:
    if to_handle:
        return to_handle
    if not to_user_id:
        raise ValueError("缺少收件人")
    from ..models import PlatformAccount

    account = await session.scalar(
        select(PlatformAccount).where(
            PlatformAccount.user_id == to_user_id,
            PlatformAccount.platform == platform,
        )
    )
    if account is None:
        raise ValueError("该联系人没有绑定目标平台账号")
    return account.platform_user_id


async def _send_context(
    session: AsyncSession,
    owner: User,
    platform: str,
    settings: Settings,
    *,
    need_user_token: bool,
) -> AccountContext:
    try:
        return await context_for_user(session, owner.id, platform, settings)
    except PlatformError as exc:
        if need_user_token or exc.code != "account_missing":
            raise
        # Bot/tenant APIs don't need the operator's platform account. This is
        # important for groups before DingTalk/WeCom OAuth has been completed.
        return AccountContext(
            platform=platform,
            user_id=owner.id,
            platform_user_id="",
            union_id=None,
            display_name=owner.display_name,
            access_token=None,
        )


async def _infer_chat_type(
    session: AsyncSession, owner_id: str, platform: str, handle: str
) -> str | None:
    """Recover a conversation's chat type from its most recent inbound row.

    Outbound rows are deliberately ignored: a previously mislabelled send must
    not poison the type of every later message in the same conversation.
    """
    return await session.scalar(
        select(Message.chat_type)
        .where(
            Message.owner_id == owner_id,
            Message.platform == platform,
            Message.platform_chat_id == handle,
            Message.direction == Direction.INBOUND,
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )


async def send_text(
    session: AsyncSession,
    *,
    settings: Settings,
    adapters: AdapterRegistry,
    bus: EventBus,
    owner: User,
    platform: str,
    text: str,
    to_user_id: str | None = None,
    to_handle: str | None = None,
    client_msg_id: str | None = None,
    reply_to_message_id: str | None = None,
    chat_id: str | None = None,
    chat_type: str | None = None,
    mentions: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    text = text.strip()
    if not text:
        raise ValueError("消息内容不能为空")
    if platform not in {Platform.FEISHU, Platform.DINGTALK, Platform.WECOM}:
        raise ValueError("不支持的平台")

    client_msg_id = client_msg_id or uuid.uuid4().hex
    gate_key = _gate_key(platform, settings)
    wire_text = text
    if platform == "feishu" and mentions:
        from html import escape

        for mention in mentions:
            mention_id = str(mention.get("id") or "").strip()
            mention_name = str(mention.get("name") or "").strip()
            if not mention_id or not mention_name:
                continue
            marker = f"@{mention_name}"
            if marker in wire_text:
                wire_text = wire_text.replace(
                    marker,
                    f'<at user_id="{escape(mention_id, quote=True)}">{escape(mention_name)}</at>',
                    1,
                )
    existing = await session.scalar(
        select(Message).where(Message.owner_id == owner.id, Message.client_msg_id == client_msg_id)
    )
    if existing:
        return message_payload(existing)

    source: Message | None = None
    if reply_to_message_id:
        source = await session.get(Message, reply_to_message_id)
        if source is None or source.owner_id != owner.id:
            raise ValueError("被回复的消息不存在")

    if source is not None:
        handle = source.platform_chat_id or source.sender_platform_id or ""
        if not handle:
            raise ValueError("原消息缺少会话上下文，无法回复")
    else:
        handle = await _resolve_handle(
            session, owner=owner, platform=platform, to_user_id=to_user_id, to_handle=to_handle
        )
    adapter = adapters.get(platform)
    if source is not None:
        chat_id = source.platform_chat_id or chat_id
        chat_type = source.chat_type or chat_type
    elif chat_id is None and (handle.startswith("oc_") or handle.startswith("cid") or handle.startswith("$")):
        chat_id = handle
    if chat_type is None and platform in {"wecom", Platform.FEISHU}:
        # An opaque WeCom chat id, or an ``oc_`` id (Feishu uses it for p2p as
        # well as group chats), says nothing about p2p vs group. Guessing
        # mislabels sends, poisons `_require_chat`'s latest-message lookup, and
        # picks the wrong Feishu identity. Reuse the type already recorded for
        # this conversation from an INBOUND row only.
        chat_type = await _infer_chat_type(session, owner.id, platform, handle)
    chat_type = chat_type or (
        "group"
        if handle.startswith(("cid", "$"))
        else "direct"
        if handle.startswith("ou_")
        else "group"
    )
    if chat_id is None:
        # A send always needs a stable conversation key. Direct chats use the
        # peer handle; group chats use the group handle. Without it the message
        # is delivered yet never shows up in the inbox (filtered out by
        # conversations.py), and later replies lose their chat context.
        chat_id = handle
    if (
        platform == "dingtalk"
        and chat_type == "direct"
        and chat_id
        and not chat_id.startswith("cid")
        and not settings.group_send_as_user
    ):
        # Only the bot path needs a real cid... conversation id. The dws user
        # path can address a 1:1 chat by the peer's userId/openDingTalkId.
        raise PlatformError(
            "钉钉单聊必须先解析真实会话 ID（cid…）。请确认 dws 已登录后重试，"
            "或在钉钉客户端先给对方发一条消息，让会话出现在 dws 会话列表里。",
            code="dingtalk_direct_chat_id_missing",
        )
    personal_wecom = platform == "wecom" and wecom_personal_ready(settings)
    # WeCom defines send_text_as_user unconditionally, so mere presence of the
    # method must not force an operator account into the aibot path.
    independent_user_identity = (
        hasattr(adapter, "send_text_as_user") and platform != "wecom"
    )
    # Groups speak as the operator too (product requirement): a bot-authored
    # bubble in a group is visibly wrong. ``group_send_as_user`` keeps an escape
    # hatch for deployments without a user token / dws login.
    want_user_identity = chat_type == "direct" or (
        chat_type == "group" and settings.group_send_as_user
    )
    # DingTalk authorises through the dws CLI login, not a user_access_token, so
    # it must not require a bound platform account here.
    token_identity = independent_user_identity and platform != Platform.DINGTALK
    need_user_token = (
        want_user_identity and token_identity
    ) or personal_wecom
    account = await _send_context(
        session, owner, platform, settings, need_user_token=need_user_token
    )

    message = Message(
        owner_id=owner.id,
        platform=platform,
        direction=Direction.OUTBOUND,
        platform_chat_id=chat_id,
        chat_type=chat_type,
        receiver_platform_id=handle,
        sender_name=owner.display_name or "我",
        content_type="text",
        text=text,
        client_msg_id=client_msg_id,
        reply_to_message_id=source.id if source else None,
        reply_to_platform_msg_id=source.platform_msg_id if source else None,
        delivery_status="pending",
        created_at=utcnow(),
    )
    session.add(message)
    # The pending commit used to sit OUTSIDE the try: a CancelledError there
    # left a row that spins "发送中" forever. Wrap creation + commit + send in
    # one try/finally so every BaseException path converges the status.
    try:
        await session.commit()
        await session.refresh(message)
        if source and source.platform_msg_id:
            source_raw = _parse_source_raw(source.raw_json)
            ref = MessageRef(
                id=source.id,
                platform=source.platform,
                platform_msg_id=source.platform_msg_id,
                chat_id=source.platform_chat_id,
                chat_type=source.chat_type,
                sender_platform_id=source.sender_platform_id,
                sender_name=source.sender_name,
                source_raw=source_raw,
            )
            reply_kwargs: dict[str, Any] = {}
            if platform == "dingtalk" and _accepts_kwarg(adapter.reply_text, "keyword"):
                # Keyword for resolving a bot-stream userId target: the source
                # row's own sender_name first, then the account display name.
                reply_kwargs["keyword"] = (
                    source.sender_name
                    or await _dingtalk_account_display_name(
                        session, str(source.sender_platform_id or "")
                    )
                )
            result = await platform_gate.once(
                gate_key,
                lambda: adapter.reply_text(account, ref, wire_text, **reply_kwargs),
            )
        else:
            adapter_handle = handle
            peer_source_raw: dict[str, Any] | None = None
            peer_keyword: str | None = None
            if (
                platform == "dingtalk"
                and chat_type == "direct"
                and not adapter_handle.startswith("cid")
            ):
                peer = await session.scalar(
                    select(Message)
                    .where(
                        Message.owner_id == owner.id,
                        Message.platform == "dingtalk",
                        Message.platform_chat_id == chat_id,
                        Message.direction == "inbound",
                    )
                    .order_by(Message.created_at.desc())
                    .limit(1)
                )
                if peer and peer.sender_platform_id:
                    adapter_handle = peer.sender_platform_id
                    peer_source_raw = _parse_source_raw(peer.raw_json)
                    peer_keyword = peer.sender_name or await _dingtalk_account_display_name(
                        session, str(peer.sender_platform_id)
                    )
            uses_user_identity = (
                hasattr(adapter, "send_text_as_user")
                and want_user_identity
                and (platform != "wecom" or personal_wecom)
            )
            # DingTalk @-mentions need the structured argv that only the dws
            # path builds (--at-open-dingtalk-ids); that path already sends as
            # the signed-in user, so it stays first for group+mentions.
            if chat_type == "group" and mentions and platform == "dingtalk":
                dingtalk_mentions = await _dingtalk_mentions_with_keyword(session, mentions)
                result = await platform_gate.once(
                    gate_key,
                    lambda: adapter.send_text(
                        account, adapter_handle, wire_text, mentions=dingtalk_mentions
                    ),
                )
            elif uses_user_identity:
                send_as_user = adapter.send_text_as_user
                kwargs: dict[str, Any] = {}
                if platform == Platform.FEISHU:
                    kwargs = {
                        key: value
                        for key, value in {
                            # Only a real ``oc_`` chat is a chat_id. When the
                            # conversation key is the peer's open_id (a new
                            # private chat started from the directory), let
                            # _receive_id_type pick open_id/email instead.
                            "chat_id": _adapter_chat_id(chat_id),
                            "client_msg_id": client_msg_id,
                        }.items()
                        if value is not None and _accepts_kwarg(send_as_user, key)
                    }
                elif platform == "dingtalk":
                    # The adapter must judge the ID kind of a 1:1 target, and
                    # that judgement needs the originating row's raw payload
                    # plus a search keyword.
                    for key, value in {
                        "source_raw": peer_source_raw,
                        "keyword": peer_keyword,
                    }.items():
                        if _accepts_kwarg(send_as_user, key):
                            kwargs[key] = value
                result = await platform_gate.once(
                    gate_key,
                    lambda: send_as_user(account, adapter_handle, wire_text, **kwargs),
                )
            else:
                send_bot = adapter.send_text
                bot_kwargs: dict[str, Any] = {}
                if platform == Platform.FEISHU and _accepts_kwarg(send_bot, "client_msg_id"):
                    bot_kwargs = {"client_msg_id": client_msg_id}
                if mentions and platform == "wecom":
                    bot_kwargs["mentions"] = mentions
                result = await platform_gate.once(
                    gate_key, lambda: send_bot(account, adapter_handle, wire_text, **bot_kwargs)
                )
        message.platform_msg_id = result.platform_msg_id or None
        result_chat_id = result.raw.get("chat_id") if result.raw else None
        if result_chat_id:
            message.platform_chat_id = result_chat_id
        # Persist the channel marker (not chat_id: that keeps its dedicated
        # column, and an MCP session id must never overwrite it).
        _record_send_raw(message, result.raw)
        message.delivery_status = "sent"
        message.error = None
        if message.platform_msg_id:
            await _register_sent(
                session,
                owner_id=owner.id,
                platform=platform,
                platform_msg_id=message.platform_msg_id,
                event_type="outbound_text",
            )
    except asyncio.CancelledError:
        message.delivery_status = "failed"
        message.error = "发送被取消"
        raise
    except PlatformError as exc:
        message.delivery_status = "failed"
        message.error = _error_text(exc)
    except Exception as exc:  # noqa: BLE001
        message.delivery_status = "failed"
        # ``str(TimeoutError())`` is empty, which used to surface as a failure
        # with no reason at all; always leave the operator something to read.
        message.error = str(exc) or exc.__class__.__name__
    finally:
        # No await inside the cancelled except branch: a second CancelledError
        # from commit() would escape and leave the row pending. The outer
        # finally always runs (including on CancelledError) and commits the
        # converged status with a shielded task.
        try:
            await asyncio.shield(session.commit())
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("Failed to converge send_text status for %s", client_msg_id)

    await session.refresh(message)
    payload = message_payload(message)
    # Only this owner's browser may react: an outbound send must never pop a
    # "new message" toast anywhere (its owner is the sender).
    await bus.publish("message.created", payload, owner_id=owner.id)
    return payload


async def send_file(
    session: AsyncSession,
    *,
    settings: Settings,
    adapters: AdapterRegistry,
    bus: EventBus,
    owner: User,
    platform: str,
    filename: str,
    mime_type: str,
    data: bytes,
    text: str | None = None,
    to_user_id: str | None = None,
    to_handle: str | None = None,
    client_msg_id: str | None = None,
    chat_id: str | None = None,
    chat_type: str | None = None,
) -> dict[str, Any]:
    client_msg_id = client_msg_id or uuid.uuid4().hex
    if not data:
        raise ValueError("文件内容为空")
    if platform not in {Platform.FEISHU, Platform.DINGTALK, Platform.WECOM}:
        raise ValueError("不支持的平台")
    # Validate against the target platform's real limit BEFORE save_bytes:
    # a 35MB Feishu file used to be written to disk and given a pending row,
    # then rejected by the adapter with CapabilityError. Return a failed
    # payload (no disk write, no FileRecord) so the UI shows a truthful state.
    platform_limit = FEISHU_MAX_FILE_BYTES if platform == Platform.FEISHU else settings.max_file_bytes
    if len(data) > platform_limit:
        limit_mb = platform_limit // (1024 * 1024)
        reason = (
            f"文件超过飞书 {limit_mb}MB 上限"
            if platform == Platform.FEISHU
            else f"文件超过 {settings.max_file_mb}MB 上限"
        )
        failed = Message(
            owner_id=owner.id,
            platform=platform,
            direction=Direction.OUTBOUND,
            platform_chat_id=chat_id,
            chat_type=chat_type or "direct",
            receiver_platform_id=to_handle or to_user_id,
            sender_name=owner.display_name or "我",
            content_type="image" if mime_type.startswith("image/") else "file",
            text=(text or "").strip(),
            client_msg_id=client_msg_id or uuid.uuid4().hex,
            delivery_status="failed",
            error=reason,
            created_at=utcnow(),
        )
        session.add(failed)
        await session.commit()
        await session.refresh(failed)
        payload = message_payload(failed)
        await bus.publish("message.created", payload, owner_id=owner.id)
        return payload

    existing = await session.scalar(
        select(Message).where(Message.owner_id == owner.id, Message.client_msg_id == client_msg_id)
    )
    if existing:
        await session.refresh(existing, ["files"])
        return message_payload(existing, files=[file_payload(file, message=existing) for file in existing.files])

    handle = await _resolve_handle(
        session, owner=owner, platform=platform, to_user_id=to_user_id, to_handle=to_handle
    )
    adapter = adapters.get(platform)
    if not hasattr(adapter, "send_file"):
        raise ValueError("该平台暂不支持发送文件")
    if chat_id is None and (handle.startswith("oc_") or handle.startswith("cid") or handle.startswith("$")):
        chat_id = handle
    if chat_type is None and platform in {Platform.FEISHU, "wecom"} and (chat_id or handle):
        # Only INBOUND history may seed the type: a previously mislabelled
        # outbound row must not decide the operator's identity for this send.
        chat_type = await _infer_chat_type(session, owner.id, platform, chat_id or handle)
    chat_type = chat_type or (
        "group"
        if handle.startswith(("cid", "$"))
        else "direct"
        if handle.startswith("ou_")
        else "group"
    )
    # A personal chat belongs to the operator, not to the bot. Feishu rejects
    # tenant-token sends there with 230002 "Bot/User can NOT be out of the
    # chat", so direct chats must upload and send as the operator. Groups now
    # follow the same rule (product requirement): a bot bubble in a group is
    # visibly wrong. ``group_send_as_user`` keeps the old behaviour available.
    # Demo mode has no real platform account behind the owner, so it keeps the
    # bot path. WeCom personal is the same idea: the bridge holds the
    # operator's login, so files can only leave under their identity.
    group_as_user = (chat_type or "direct") == "group" and settings.group_send_as_user
    feishu_as_user = (
        platform == Platform.FEISHU
        and ((chat_type or "direct") == "direct" or group_as_user)
        and not settings.demo_mode
    )
    # DingTalk uses the ``dws`` CLI login instead of a user_access_token, so it
    # is not part of ``need_user_token``: it only needs the CLI on the host.
    dingtalk_as_user = (
        platform == Platform.DINGTALK
        and ((chat_type or "direct") == "direct" or group_as_user)
        and bool(settings.dingtalk_dws_command)
    )
    send_as_user = feishu_as_user or dingtalk_as_user or (
        platform == Platform.WECOM and wecom_personal_ready(settings)
    )
    gate_key = _gate_key(platform, settings)
    account = await _send_context(
        session, owner, platform, settings, need_user_token=feishu_as_user
    )
    adapter_handle = handle
    peer_source_raw: dict[str, Any] | None = None
    peer_keyword: str | None = None
    if platform == "dingtalk" and chat_type == "direct":
        peer = await session.scalar(
            select(Message)
            .where(
                Message.owner_id == owner.id,
                Message.platform == "dingtalk",
                Message.platform_chat_id == chat_id,
                Message.direction == "inbound",
            )
            .order_by(Message.created_at.desc())
            .limit(1)
        )
        if peer and peer.sender_platform_id:
            adapter_handle = peer.sender_platform_id
            peer_source_raw = _parse_source_raw(peer.raw_json)
            peer_keyword = peer.sender_name or await _dingtalk_account_display_name(
                session, str(peer.sender_platform_id)
            )

    if chat_id is None:
        # A send always needs a stable conversation key; otherwise the file
        # row is filtered out of the inbox and later replies lose context.
        chat_id = handle
    key, digest, size = save_bytes(settings, data, filename)
    message = Message(
        owner_id=owner.id,
        platform=platform,
        direction=Direction.OUTBOUND,
        platform_chat_id=chat_id,
        chat_type=chat_type or "direct",
        receiver_platform_id=handle,
        sender_name=owner.display_name or "我",
        content_type="image" if mime_type.startswith("image/") else "file",
        text=(text or "").strip(),
        client_msg_id=client_msg_id,
        delivery_status="pending",
        created_at=utcnow(),
    )
    session.add(message)
    await session.flush()
    record = FileRecord(
        owner_id=owner.id,
        message_id=message.id,
        platform=platform,
        filename=filename,
        mime_type=mime_type or "application/octet-stream",
        size_bytes=size,
        sha256=digest,
        storage_key=key,
        download_status=FileStatus.READY,
    )
    session.add(record)
    # See send_text: creation, commit and the whole send live inside one
    # try/finally so a CancelledError cannot leave a spinning "pending" row.
    try:
        await session.commit()
        await session.refresh(message)
        await session.refresh(message, ["files"])
        try:
            kwargs: dict[str, Any] = {}
            if platform == Platform.FEISHU and _accepts_kwarg(adapter.send_file, "client_msg_id"):
                kwargs = {"client_msg_id": client_msg_id}
            if platform == "dingtalk":
                # Same source-based target judgement as the text path.
                for key, value in {
                    "source_raw": peer_source_raw,
                    "keyword": peer_keyword,
                }.items():
                    if _accepts_kwarg(adapter.send_file, key):
                        kwargs[key] = value
            if platform == "wecom" and _accepts_kwarg(adapter.send_file, "chat_type"):
                # WeCom needs to know whether the target is a 1:1 chat (touser
                # / aibot chat_type=1) or a group (chatid / chat_type=2): the
                # application API rejects a group chatid passed as touser
                # (82001) and the aibot needs the hint to resolve the id.
                kwargs["chat_type"] = chat_type
            # A bare open_id/email recipient must not be forwarded as a
            # ``chat_id`` to Feishu (it becomes an invalid chat_id receive_id).
            # The real ``oc_`` chat id is written back from result.raw below.
            adapter_chat_id = (
                _adapter_chat_id(chat_id) if platform == Platform.FEISHU else chat_id
            )
            result = await platform_gate.once(
                gate_key,
                lambda: adapter.send_file(
                    account,
                    adapter_handle,
                    OutboundFile(filename=filename, mime_type=mime_type, data=data),
                    text=(text or "").strip() or None,
                    chat_id=adapter_chat_id,
                    as_user=send_as_user,
                    **kwargs,
                ),
            )
        except PlatformError as exc:
            # The bot fallback is FORBIDDEN in group chats: a bot-authored file
            # bubble in a group is visibly wrong (the same product rule that
            # forces group *text* to fail rather than downgrade). In a direct
            # chat the bot cannot even be in the conversation (Feishu 230002),
            # and there the fallback exists purely to report a complete error,
            # so it stays reachable for direct chats only.
            if (
                not send_as_user
                or (chat_type or "direct") != "direct"
                or exc.code
                not in {
                    "feishu_user_scope_missing",
                    "feishu_user_token_missing",
                    "feishu_user_token_refresh_failed",
                }
            ):
                raise
            identity_error = exc
            try:
                result = await platform_gate.once(
                    gate_key,
                    lambda: adapter.send_file(
                        account,
                        adapter_handle,
                        OutboundFile(filename=filename, mime_type=mime_type, data=data),
                        text=(text or "").strip() or None,
                        chat_id=adapter_chat_id,
                        as_user=False,
                        **kwargs,
                    ),
                )
            except PlatformError as bot_exc:
                raise PlatformError(
                    f"本人身份发送失败：{identity_error.message}"
                    f"（机器人身份发送也被拒绝：{bot_exc.message}）",
                    code="feishu_file_send_blocked",
                ) from bot_exc
        message.platform_msg_id = result.platform_msg_id or None
        result_chat_id = result.raw.get("chat_id") if isinstance(result.raw, dict) else None
        if result_chat_id:
            message.platform_chat_id = result_chat_id
        _record_send_raw(message, result.raw)
        message.delivery_status = "sent"
        message.error = None
        if message.platform_msg_id:
            await _register_sent(
                session,
                owner_id=owner.id,
                platform=platform,
                platform_msg_id=message.platform_msg_id,
                event_type="outbound_file",
            )
        caption_id = (result.raw or {}).get("caption_message_id") if isinstance(result.raw, dict) else None
        if caption_id:
            await _register_sent(
                session,
                owner_id=owner.id,
                platform=platform,
                platform_msg_id=caption_id,
                event_type="outbound_text",
            )
    except asyncio.CancelledError:
        message.delivery_status = "failed"
        message.error = "发送被取消"
        raise
    except PlatformError as exc:
        message.delivery_status = "failed"
        message.error = _error_text(exc)
    except Exception as exc:  # noqa: BLE001
        message.delivery_status = "failed"
        # ``str(TimeoutError())`` is empty, which used to surface as a failure
        # with no reason at all; always leave the operator something to read.
        message.error = str(exc) or exc.__class__.__name__
    finally:
        try:
            await asyncio.shield(session.commit())
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("Failed to converge send_file status for %s", client_msg_id)

    await session.refresh(message)
    payload = message_payload(message, files=[file_payload(file, message=message) for file in message.files])
    await bus.publish("message.created", payload, owner_id=owner.id)
    return payload
