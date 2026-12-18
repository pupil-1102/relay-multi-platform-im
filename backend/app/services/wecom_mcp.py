"""Official WeCom MCP client for the 「消息」 capability.

Why this exists: after a member authorises the bot's 「消息」 permission, the MCP
tool ``message_send`` sends **as that member** — verified on this deployment: the
message reads back with the operator's own name and userid, not the bot's. That
is the only official way to send as a person; the app API is application
identity and the aibot frame is robot identity.

Wire: streamable HTTP + JSON-RPC 2.0, POST to
``https://qyapi.weixin.qq.com/mcp/v2/bot/msg?apikey=<key>``. Failures arrive as
a JSON *string* inside ``result.content[0].text`` (``{"errcode": N, ...}``), so
a transport-level 200 still has to be inspected.

The apikey is a credential: it is never logged and never put in an error message.
It expires 7 days after authorisation (WeCom's own limit) — 850001 means it
needs re-copying from the console.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import mimetypes
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import Settings
from ..platform.base import PlatformError

logger = logging.getLogger(__name__)

#: Prefix stored in ``FileRecord.platform_file_key`` for a file whose bytes
#: only exist behind the MCP ``message_files_get`` tool (no URL). The
#: ``wecom`` adapter's ``download_file`` reads the id back out of this key, so
#: the generic lazy-download path (``files.ensure_ready``) can retry a failed
#: ingest without any MCP-specific branch in the files service.
MEDIA_KEY_PREFIX = "wecom_mcp_media:"
#: Upper bound for one MCP media payload we are willing to decode. A 20MB
#: WeCom file base64-encodes to ~27MB of JSON text; anything above this is
#: either not a media response or far over the platform's own limit.
MAX_MEDIA_BYTES = 25 * 1024 * 1024

MCP_BASE = "https://qyapi.weixin.qq.com/mcp/v2/bot"
#: The 消息 capability's path. Other capabilities (doc/todo/...) have their own
#: path and their own apikey; only this one is wired into Relay today.
MESSAGE_PATH = "/msg"
DEFAULT_TIMEOUT = 30.0

#: errcode -> one actionable sentence. A bare "企微接口失败" would leave the
#: operator guessing whether to re-authorise or to fix the chat id.
_ERROR_HINTS = {
    850001: "MCP apikey 无效或已过期（企业微信授权有效期 7 天），请到后台重新复制",
    850002: "机器人未获授权该能力，请到企业微信「工作台 → 智能机器人 → 可使用权限」授权",
    40073: "chat_id 不合法：单聊要传企微侧的不透明会话 ID，不是成员 userid",
}


class WeComMcpError(PlatformError):
    """An MCP call failed."""


def _endpoint(settings: Settings) -> str:
    api_key = (getattr(settings, "wecom_mcp_api_key", "") or "").strip()
    if not api_key:
        raise WeComMcpError(
            "未配置企微 MCP apikey（WECOM_MCP_API_KEY）", code="wecom_mcp_unconfigured"
        )
    return f"{MCP_BASE}{MESSAGE_PATH}?apikey={api_key}"


async def _rpc(
    settings: Settings,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """One JSON-RPC round trip. Raises WeComMcpError on transport failures."""
    url = _endpoint(settings)
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url,
                json=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
    except httpx.HTTPError as exc:
        # The URL carries the apikey: never echo it back in the message.
        raise WeComMcpError(
            f"企微 MCP 不可达: {exc.__class__.__name__}",
            code="wecom_mcp_unreachable",
            retryable=True,
        ) from exc
    try:
        payload = resp.json()
    except ValueError as exc:
        raise WeComMcpError(
            f"企微 MCP 返回非 JSON ({resp.status_code})", code="wecom_mcp_bad_json"
        ) from exc
    return payload if isinstance(payload, dict) else {}


def _tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Unwrap a tools/call response into the WeCom result object."""
    if payload.get("error"):
        error = payload["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise WeComMcpError(
            f"企微 MCP 调用失败: {str(message)[:200]}", code="wecom_mcp_error"
        )
    result = payload.get("result") or {}
    content = result.get("content") if isinstance(result, dict) else None
    inner: dict[str, Any] = {}
    for item in content or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "")
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            inner = parsed
            break
    errcode = inner.get("errcode")
    if errcode not in (0, None):
        hint = _ERROR_HINTS.get(int(errcode), "")
        raise WeComMcpError(
            f"企微 MCP 失败({errcode}): {inner.get('errmsg') or ''} {hint}".strip(),
            code=f"wecom_mcp_{errcode}",
        )
    return inner


async def call_tool(
    settings: Settings, name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Invoke one MCP tool and return its WeCom result object."""
    payload = await _rpc(
        settings, "tools/call", {"name": name, "arguments": arguments or {}}
    )
    return _tool_result(payload)


async def send_text(settings: Settings, *, chat_id: str, text: str) -> dict[str, Any]:
    """Send ``text`` to ``chat_id`` **as the authorised member**.

    ``chat_id`` must be the WeCom-side opaque conversation id (``woswjTest…``),
    not a member userid — a userid is rejected with 40073. The adapter resolves
    it before calling here.
    """
    return await call_tool(
        settings,
        "message_send",
        {"chat_id": chat_id, "msg_type": "text", "text": {"content": text}},
    )


async def list_sessions(settings: Settings) -> list[dict[str, Any]]:
    """The bot's recent conversations: ``[{chat_id, chat_name, chat_type}]``.

    Used to map a Relay handle (member userid) onto the opaque chat id.
    """
    data = await call_tool(settings, "message_aibot_sessions_list", {})
    sessions = data.get("sessions") or []
    return [item for item in sessions if isinstance(item, dict)]


async def list_messages(
    settings: Settings,
    *,
    chat_id: str,
    begin: str,
    end: str,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Read messages in one conversation (receive half of the MCP capability).

    ``begin`` / ``end`` are Beijing wall-clock strings
    (``YYYY-MM-DD HH:MM:SS``); the MCP only serves the last 7 days. Returns the
    inner result object: ``{messages: [...], messages_count, has_more,
    next_cursor}``.
    """
    args: dict[str, Any] = {"chat_id": chat_id, "begin_time": begin, "end_time": end}
    if cursor:
        args["cursor"] = cursor
    return await call_tool(settings, "chat_messages_list", args)


@dataclass(slots=True)
class McpMedia:
    """One media payload fetched through ``message_files_get``.

    Verified live 2026-12-18: the tool's inner result carries

        "media_item": {
            "media_id": "…",
            "file_name": "<media_id>.jpeg",
            "media_type": "image",
            "file_path": {"content": "<base64>", "file_name": "…"}
        }

    ``file_name`` is often synthesised from the media id (no original name for
    images); ``media_type`` is ``image`` / ``file`` / ``voice`` / ``video``.
    """

    media_id: str
    filename: str
    mime_type: str
    media_type: str
    data: bytes


def media_file_key(media_id: str) -> str:
    """FileRecord.platform_file_key for an MCP-only media id."""
    return f"{MEDIA_KEY_PREFIX}{(media_id or '').strip()}"


def parse_media_file_key(key: str | None) -> str:
    """Recover the MCP media id from a FileRecord.platform_file_key ('' if not ours)."""
    text = (key or "").strip()
    if not text.startswith(MEDIA_KEY_PREFIX):
        return ""
    return text[len(MEDIA_KEY_PREFIX):].strip()


def _media_item(inner: dict[str, Any]) -> dict[str, Any]:
    """Locate the media object in a ``message_files_get`` inner result.

    The documented shape is ``media_item``. Older/looser shapes we have seen in
    tool descriptions nest it under the media type (``image``/``file``/…), and
    a fixture may put the fields at top level; accept all three so one server
    shape change cannot silently empty the preview.
    """
    item = inner.get("media_item")
    if isinstance(item, dict):
        return item
    for key in ("image", "file", "voice", "video"):
        nested = inner.get(key)
        if isinstance(nested, dict) and ("file_path" in nested or "content" in nested):
            return nested
    return inner


def _decode_base64(value: Any) -> bytes:
    text = str(value or "").strip()
    if not text:
        return b""
    if text.startswith("data:") and "," in text:
        # ``data:image/jpeg;base64,....`` — tolerate a data URL.
        text = text.split(",", 1)[1]
    text = "".join(text.split())
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise WeComMcpError(
            "企微 MCP 媒体内容不是合法的 base64", code="wecom_mcp_media_decode"
        ) from exc


async def fetch_media(settings: Settings, media_id: str) -> McpMedia:
    """Download one media payload via ``message_files_get``.

    The MCP tool returns the bytes inline as base64 inside a JSON *string*
    (same envelope as every other tool result), so the generic ``call_tool``
    unwrap applies. Raises ``WeComMcpError`` (a ``PlatformError``) when the
    payload is missing or malformed; callers keep a PENDING FileRecord so the
    download can be retried later.
    """
    wanted = (media_id or "").strip()
    if not wanted:
        raise WeComMcpError("缺少 media_id，无法下载企微媒体", code="wecom_mcp_media_missing")
    inner = await call_tool(settings, "message_files_get", {"media_id": wanted})
    item = _media_item(inner)
    file_path = item.get("file_path") if isinstance(item.get("file_path"), dict) else {}
    raw_content = file_path.get("content") or item.get("content") or item.get("data")
    data = _decode_base64(raw_content)
    if not data:
        raise WeComMcpError(
            "企微 MCP 媒体响应里没有文件内容（media_id 可能已过期）",
            code="wecom_mcp_media_empty",
        )
    if len(data) > MAX_MEDIA_BYTES:
        raise WeComMcpError(
            f"企微 MCP 媒体超过 {MAX_MEDIA_BYTES // (1024 * 1024)}MB 上限",
            code="wecom_mcp_media_too_large",
        )
    media_type = str(item.get("media_type") or "").strip().lower()
    filename = str(
        item.get("file_name")
        or file_path.get("file_name")
        or item.get("filename")
        or ""
    ).strip()
    if not filename:
        filename = f"{media_type or 'media'}-{wanted[:12]}"
    guessed, _ = mimetypes.guess_type(filename)
    mime_type = guessed or ("image/jpeg" if media_type == "image" else "application/octet-stream")
    return McpMedia(
        media_id=str(item.get("media_id") or wanted),
        filename=filename,
        mime_type=mime_type,
        media_type=media_type,
        data=data,
    )


def media_mime_hint(media_type: str, filename: str = "") -> str:
    """Best-effort MIME for a media message *before* the bytes exist.

    ``MessageItem`` renders an image preview only when the attachment's
    ``mime_type`` starts with ``image/``. A PENDING placeholder must therefore
    carry the right MIME up front (or the preview never appears even after a
    successful download). The bytes are still sniffed by ``files.ensure_ready``
    on download, so a wrong hint cannot survive into the stored record.
    """
    kind = (media_type or "").strip().lower()
    if kind == "image":
        guessed, _ = mimetypes.guess_type(filename or "")
        if guessed and guessed.startswith("image/"):
            return guessed
        return "image/jpeg"
    if kind == "voice":
        return "audio/amr"
    if kind == "video":
        return "video/mp4"
    guessed, _ = mimetypes.guess_type(filename or "")
    return guessed or "application/octet-stream"


def _identity_from_notice(text: str) -> tuple[str, str]:
    """Pull (userid, name) of the authorised member out of the MCP identity block.

    The MCP returns an ``extra_identity_context`` string:

        机器人身份：
        名字：relay平台
        ID：aib1TestBotId-...
        授权真人用户身份：
        名字：测试甲
        ID：woswjTestAAcL-...
        CLI 调用一定由你的机器人身份代用户执行。

    Returns ``("", "")`` when the block is absent or unparseable.
    """
    if not text or "授权真人用户身份" not in text:
        return "", ""
    tail = text.split("授权真人用户身份", 1)[1]
    name = ""
    userid = ""
    for line in tail.splitlines():
        stripped = line.strip().replace("：", ":")
        if stripped.startswith("名字:") and not name:
            name = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("ID:") and not userid:
            userid = stripped.split(":", 1)[1].strip()
        elif userid:
            break
    return userid, name


async def authorised_identity(settings: Settings) -> tuple[str, str]:
    """(userid, name) of the member who authorised the MCP 「消息」 capability."""
    inner = await call_tool(settings, "message_aibot_sessions_list", {})
    notice = str(inner.get("extra_identity_context") or "")
    return _identity_from_notice(notice)


def mcp_enabled(settings: Settings) -> bool:
    """Whether the MCP 「消息」 capability is configured and usable."""
    return bool((getattr(settings, "wecom_mcp_api_key", "") or "").strip())
