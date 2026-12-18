from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from ..config import Settings
from .base import (
    AccountContext,
    CapabilityError,
    MessageRef,
    OutboundFile,
    PlatformAdapter,
    PlatformError,
    PlatformTaskRef,
    PlatformTaskState,
    SendResult,
    TaskDraft,
)

BASE = "https://qyapi.weixin.qq.com/cgi-bin"
MAX_FILE_BYTES = 20 * 1024 * 1024
logger = logging.getLogger(__name__)
# The bridge contract caps identifiers at 180 chars so they always fit into
# Message.platform_msg_id / platform_chat_id (both String(200)).
PERSONAL_MAX_ID = 180

_IP_IN_MESSAGE_RE = re.compile(r"from ip:\s*([0-9a-fA-F.:]+)")


def _extract_ip(errmsg: str) -> str:
    """Pull the caller IP out of WeCom's 60020 message so we can name it.

    The message looks like:
      "not allow to access from your ip, hint: [...], from ip: 1.2.3.4, more info..."
    """
    match = _IP_IN_MESSAGE_RE.search(errmsg or "")
    return match.group(1) if match else ""
# Capability probes are cheap but not free; one call per minute per adapter.
PERSONAL_CAPS_TTL = 60.0
# handle -> MCP chat id resolution is two API calls; cache it briefly.
MCP_CHAT_TTL = 300.0
# A member directory discovery walks the group list + group messages; that is
# a handful of read-only MCP calls, so only redo it when a lookup misses and at
# most once a minute (the MCP receive mirror keeps the directory warm anyway).
MCP_DISCOVERY_TTL = 60.0
# Display-name lookups hit the app directory API; cache both directions.
MEMBER_NAME_TTL = 300.0


def _rfc3339(value: datetime) -> str:
    """Contract time format: RFC3339 with an explicit offset."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat(timespec="milliseconds")


class WeComAdapter(PlatformAdapter):
    platform = "wecom"
    supports_task_creation = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._token = ""
        self._expires = 0.0
        self._ticket = ""
        self._ticket_expires = 0.0
        # Set by WeComRunner once the aibot WebSocket is live. Aibot chats are
        # a different conversation from application messages, so replies must
        # go back through the original frame instead of /message/send.
        self._aibot: Any = None
        # Cached /v1/capabilities payload from the personal bridge.
        self._personal_caps: dict[str, Any] = {}
        self._personal_caps_expires = 0.0
        # handle (member userid) -> MCP chat id, short TTL.
        self._mcp_chat_cache: dict[str, str] = {}
        self._mcp_chat_expires = 0.0
        # Display-name lookup caches (user/get and user/list are slow app API
        # calls; a send should never pay them twice in a row).
        self._member_name_cache: dict[str, str] = {}
        self._member_name_expires = 0.0
        self._userid_by_name_cache: dict[str, str] = {}
        self._userid_by_name_expires = 0.0
        self._member_list_expires = 0.0
        # Last time this adapter ran a full MCP member discovery; throttled so
        # a burst of sends for unknown members cannot spam the MCP.
        self._mcp_discovery_at = 0.0

    def bind_aibot(self, channel: Any) -> None:
        self._aibot = channel

    # --------------------------------------------------------------- MCP 消息
    #
    # The official MCP 「消息」 capability exposes `message_send`, which sends
    # **as the authorised member** — verified: the message reads back under the
    # operator's own name and userid, not the bot's. That makes it the only
    # official user-identity send path; the app API is application identity and
    # the aibot frame is robot identity.
    #
    # Address form (verified live 2026-12-18): the tools' schema describes a
    # single chat's ``chat_id`` as the member's ``userid``, but that means the
    # member's **opaque MCP userid** (``woswjTestAA…``), NOT the directory
    # userid (``TestUserA`` / ``17605f…``). A directory userid is rejected with
    # ``errcode 40073`` by both ``message_send`` and ``chat_messages_list``.
    # The opaque id is what ``chat_messages_list`` returns per message in
    # ``userid`` and what a single-chat session row uses as ``chat_id``.
    #
    # Resolution is keyed on **display name <-> opaque userid**: the directory
    # gives userid -> name, then the MCP member directory gives name -> opaque.
    # Never map plain userid directly to opaque — for some members the two
    # strings are unrelated (测试庚: ``17605f…`` vs ``woswjTestAARcg…``).

    @property
    def _mcp_configured(self) -> bool:
        return bool((getattr(self.settings, "wecom_mcp_api_key", "") or "").strip())

    def _mcp_directory(self):
        from ..services.wecom_mcp_members import shared_directory

        return shared_directory()

    async def _mcp_chat_id(self, handle: str) -> str:
        """Resolve a Relay handle to the MCP chat id (opaque userid).

        Order: local cache -> already an opaque id / known conversation ->
        bot session list -> app directory name -> MCP member directory
        (display name -> opaque) -> one throttled MCP discovery pass.

        Raises ``wecom_mcp_chat_not_found`` with an actionable message when the
        member has never appeared in an MCP-visible conversation. The caller
        must NOT silently downgrade to the application identity: that is what
        made recipients see 「多IM集成」 instead of the operator.
        """
        from ..services import wecom_mcp
        from ..services.wecom_mcp_members import discover_members, looks_like_mcp_chat_id

        wanted = (handle or "").strip()
        if not wanted:
            raise PlatformError("缺少企微会话目标", code="wecom_mcp_chat_missing")
        # Cache: a send should not pay extra API round-trips every time.
        cached = self._mcp_chat_cache.get(wanted)
        if cached and time.monotonic() < self._mcp_chat_expires:
            return cached
        directory = self._mcp_directory()
        # 1) An opaque-looking id is already an MCP conversation id (a single
        #    chat's chat_id IS the peer's opaque userid; a group's chat_id is a
        #    group id). Directory userids in this tenant are short ASCII or
        #    lowercase hex, so they never match this shape.
        if looks_like_mcp_chat_id(wanted):
            self._remember_chat(wanted, wanted)
            return wanted
        # 2) The bot's recent session list (small: at most 20, often stale).
        sessions = await wecom_mcp.list_sessions(self.settings)
        for item in sessions:
            chat_id = str(item.get("chat_id") or "")
            if not chat_id:
                continue
            directory.remember_chat(
                chat_id,
                str(item.get("chat_name") or ""),
                str(item.get("chat_type") or "single"),
            )
            if chat_id == wanted:
                self._remember_chat(wanted, wanted)
                return wanted
        # 3) Relay handle is a directory userid: userid -> display name, then
        #    display name -> opaque userid from the shared member directory.
        name = await self._member_name(wanted)
        if name:
            chat_id = directory.opaque_for_name(name)
            if chat_id:
                directory.remember_member(chat_id, name)
                self._remember_chat(wanted, chat_id)
                return chat_id
        # 4) A member may have been discovered from a group without us seeing
        #    the session row; re-discover at most once a minute.
        if time.monotonic() - self._mcp_discovery_at >= MCP_DISCOVERY_TTL:
            self._mcp_discovery_at = time.monotonic()
            try:
                await discover_members(self.settings, directory)
            except PlatformError as exc:
                # Discovery is best-effort: a group read failure must not turn
                # into a send error with a misleading code. Fall through to the
                # actionable not-found error below.
                logger.warning("wecom MCP member discovery failed: %s", exc.message)
            if name:
                chat_id = directory.opaque_for_name(name)
                if chat_id:
                    self._remember_chat(wanted, chat_id)
                    return chat_id
        if name and directory.is_ambiguous_name(name):
            raise PlatformError(
                f"企微成员「{name}」在通讯录中有多个同名 MCP 会话，无法确定发给谁。"
                "请从已有会话进入后发送。",
                code="wecom_mcp_chat_ambiguous",
            )
        raise PlatformError(
            f"未能把企微目标 {wanted!r} 解析为 MCP 会话 ID：{wanted!r} 最近 7 天内"
            "没有出现在 MCP 可见的会话/群聊里，无法确定对方的企微会话。"
            "企业微信只允许以授权成员本人身份给「最近 7 天在群聊或会话里出现过」的成员发私聊；"
            "请让对方在企微里给授权成员本人发一条消息，或在共同群里 @ 他后重试。",
            code="wecom_mcp_chat_not_found",
        )

    def _remember_chat(self, handle: str, chat_id: str) -> None:
        self._mcp_chat_cache[handle] = chat_id
        self._mcp_chat_expires = time.monotonic() + MCP_CHAT_TTL

    async def _member_name(self, userid: str) -> str:
        """userid -> display name via the app API (returns '' when unavailable)."""
        wanted = (userid or "").strip()
        if not wanted:
            return ""
        cached = self._member_name_cache.get(wanted)
        if cached and time.monotonic() < self._member_name_expires:
            return cached
        try:
            token = await self._access_token()
        except PlatformError:
            return ""
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(
                    f"{BASE}/user/get",
                    params={"access_token": token, "userid": wanted},
                )
            data = resp.json()
        except Exception:  # noqa: BLE001
            return ""
        if data.get("errcode") not in (0, None):
            return ""
        name = str(data.get("name") or "").strip()
        if name:
            self._member_name_cache[wanted] = name
            self._member_name_expires = time.monotonic() + MEMBER_NAME_TTL
        return name

    async def _directory_members(self) -> list[dict[str, Any]]:
        """Cached ``user/list`` (department 1 + children).

        ``fetch_child=1`` matters: the tenant has a second department ("其他
        （待设置部门）") holding testee / 测试戊 / 测试辛 / 。 — without the flag
        looking those people up by display name silently returned nothing.
        """
        if self._member_list_expires and time.monotonic() < self._member_list_expires:
            return getattr(self, "_member_list_cache", [])
        try:
            token = await self._access_token()
        except PlatformError:
            return []
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(
                    f"{BASE}/user/list",
                    params={
                        "access_token": token,
                        "department_id": 1,
                        "fetch_child": 1,
                    },
                )
            data = resp.json()
        except Exception:  # noqa: BLE001
            return []
        if data.get("errcode") not in (0, None):
            return []
        users = [user for user in data.get("userlist") or [] if isinstance(user, dict)]
        self._member_list_cache = users
        self._member_list_expires = time.monotonic() + MEMBER_NAME_TTL
        return users

    async def member_userid_by_name(self, name: str) -> str:
        """Display name -> directory userid via the app API ('' when unavailable).

        The MCP mirror needs it to key a single conversation by the peer's
        userid before that peer has sent anything (a fresh chat has no sender
        id to read yet). Cached because the inbox listing calls it per session.
        """
        wanted = (name or "").strip()
        if not wanted:
            return ""
        cached = self._userid_by_name_cache.get(wanted)
        if cached and time.monotonic() < self._userid_by_name_expires:
            return cached
        for user in await self._directory_members():
            if str(user.get("name") or "").strip() == wanted:
                userid = str(user.get("userid") or "").strip()
                if userid:
                    self._userid_by_name_cache[wanted] = userid
                    self._userid_by_name_expires = time.monotonic() + MEMBER_NAME_TTL
                return userid
        return ""

    async def _mcp_send(self, handle: str, text: str) -> SendResult:
        from ..services import wecom_mcp

        chat_id = await self._mcp_chat_id(handle)
        result = await wecom_mcp.send_text(self.settings, chat_id=chat_id, text=text)
        return SendResult(
            platform_msg_id="",
            # NOT "chat_id": send.py treats result.raw["chat_id"] as the canonical
            # conversation key and would rewrite platform_chat_id to this opaque
            # id, splitting the message into a brand-new conversation that no
            # inbound row can ever match (inbound is keyed by the member userid).
            raw={"channel": "wecom_mcp", "mcp_chat_id": chat_id, "result": result},
        )

    # ------------------------------------------------------- personal bridge
    #
    # An unverified WeCom tenant has no official user-identity surface: it
    # cannot mint a user token, cannot read personal chats and cannot send as
    # the operator. The only way in is an out-of-process bridge that holds the
    # official client's login. Everything below is a thin HTTP client for that
    # contract; no platform semantics live here.

    @property
    def _personal_configured(self) -> bool:
        return bool(
            self.settings.wecom_personal_enabled
            and (self.settings.wecom_personal_base_url or "").strip()
            and (self.settings.wecom_personal_token or "").strip()
        )

    def _personal_base(self) -> str:
        return (self.settings.wecom_personal_base_url or "").strip().rstrip("/")

    def _personal_headers(self) -> dict[str, str]:
        return {"X-Relay-Token": self.settings.wecom_personal_token}

    def _personal_timeout(self, *, write: bool = False) -> float:
        base = max(int(self.settings.wecom_personal_timeout or 10), 1)
        return float(base * 3) if write else float(base)

    @staticmethod
    def _personal_check(resp: httpx.Response) -> dict[str, Any]:
        """Decode a bridge response, mapping its error envelope to PlatformError."""
        if resp.status_code < 400:
            try:
                payload = resp.json()
            except ValueError as exc:
                raise PlatformError(
                    "企微通道桥返回非 JSON", code="wecom_bridge_bad_json"
                ) from exc
            return payload if isinstance(payload, dict) else {}

        code = ""
        message = ""
        retryable = resp.status_code >= 500 or resp.status_code == 429
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            code = str(error.get("code") or "")
            message = str(error.get("message") or "")
            retryable = bool(error.get("retryable", retryable))
        raise PlatformError(
            f"企微通道桥失败 {resp.status_code}: {message or resp.text[:200]}",
            code=f"wecom_bridge_{code or resp.status_code}",
            retryable=retryable,
        )

    async def _personal_get(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{self._personal_base()}{path}"
        try:
            async with httpx.AsyncClient(timeout=self._personal_timeout()) as client:
                resp = await client.get(
                    url, params=params or {}, headers=self._personal_headers()
                )
        except httpx.HTTPError as exc:
            raise PlatformError(
                f"企微通道桥不可达: {exc}", code="wecom_bridge_unreachable", retryable=True
            ) from exc
        return self._personal_check(resp)

    async def _personal_post(
        self, path: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        url = f"{self._personal_base()}{path}"
        try:
            async with httpx.AsyncClient(timeout=self._personal_timeout(write=True)) as client:
                resp = await client.post(url, json=body, headers=self._personal_headers())
        except httpx.HTTPError as exc:
            raise PlatformError(
                f"企微通道桥不可达: {exc}", code="wecom_bridge_unreachable", retryable=True
            ) from exc
        return self._personal_check(resp)

    async def _personal_fetch_bytes(self, url: str) -> bytes:
        try:
            async with httpx.AsyncClient(timeout=max(self._personal_timeout(), 60)) as client:
                resp = await client.get(url, headers=self._personal_headers())
        except httpx.HTTPError as exc:
            raise PlatformError(
                f"企微通道桥不可达: {exc}", code="wecom_bridge_unreachable", retryable=True
            ) from exc
        if resp.status_code >= 400:
            raise PlatformError(
                f"企微文件下载失败 HTTP {resp.status_code}",
                code="wecom_bridge_resource_download",
                retryable=resp.status_code >= 500,
            )
        return resp.content

    async def personal_health(self) -> dict[str, Any]:
        return await self._personal_get("/v1/health")

    async def personal_self(self) -> dict[str, Any]:
        return await self._personal_get("/v1/self")

    async def personal_capabilities(self, *, refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not refresh and self._personal_caps and now < self._personal_caps_expires:
            return self._personal_caps
        payload = await self._personal_get("/v1/capabilities")
        self._personal_caps = payload
        self._personal_caps_expires = now + PERSONAL_CAPS_TTL
        return payload

    async def list_personal_conversations(
        self, since: datetime, *, limit: int = 50
    ) -> dict[str, Any]:
        return await self._personal_get(
            "/v1/conversations", {"since": _rfc3339(since), "limit": min(limit, 50)}
        )

    async def list_personal_messages(
        self,
        chat_id: str,
        since: datetime,
        cursor: str | None = None,
        *,
        limit: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "since": _rfc3339(since),
            "limit": min(limit, 50),
        }
        if cursor:
            params["cursor"] = cursor
        return await self._personal_get("/v1/messages", params)

    async def download_personal_resource(self, msg_id: str, resource_id: str) -> bytes:
        url = (
            f"{self._personal_base()}/v1/messages/{quote(msg_id, safe='')}"
            f"/resources/{quote(resource_id, safe='')}"
        )
        return await self._personal_fetch_bytes(url)

    async def _personal_send(
        self,
        *,
        chat_id: str,
        text: str,
        chat_type: str | None = None,
        reply_to: str | None = None,
        mentions: list[dict[str, str]] | None = None,
        client_msg_id: str | None = None,
    ) -> SendResult:
        if not chat_id:
            raise CapabilityError("企微个人通道发送需要会话 ID")
        body: dict[str, Any] = {"chat_id": chat_id, "text": text}
        # chat_type is a hint only: the bridge resolves the conversation from
        # chat_id, which is authoritative.
        if chat_type:
            body["chat_type"] = chat_type
        if reply_to:
            body["reply_to_msg_id"] = reply_to
        if mentions:
            body["mentions"] = mentions
        if client_msg_id:
            body["client_msg_id"] = client_msg_id
        payload = await self._personal_post("/v1/send", body)
        raw = dict(payload)
        # Machine-readable identity of the path that actually carried the
        # message; send.py persists only this whitelist into messages.raw_json.
        raw["channel"] = "wecom_personal"
        if reply_to and not payload.get("quote_applied"):
            # Unlike DingTalk, a missing quote still lands in the right
            # conversation, so this degrades instead of failing loudly.
            raw["quote_unsupported"] = True
        return SendResult(platform_msg_id=str(payload.get("msg_id") or ""), raw=raw)

    async def _personal_send_file(
        self, chat_id: str, file: OutboundFile, text: str | None
    ) -> SendResult:
        if not self._personal_configured:
            raise CapabilityError("企微个人通道未启用")
        data: dict[str, Any] = {"chat_id": chat_id}
        if text:
            data["text"] = text
        files = {
            "file": (
                file.filename,
                file.data,
                file.mime_type or "application/octet-stream",
            )
        }
        url = f"{self._personal_base()}/v1/send-file"
        try:
            async with httpx.AsyncClient(
                timeout=max(self._personal_timeout(write=True), 60)
            ) as client:
                resp = await client.post(
                    url, data=data, files=files, headers=self._personal_headers()
                )
        except httpx.HTTPError as exc:
            raise PlatformError(
                f"企微通道桥不可达: {exc}", code="wecom_bridge_unreachable", retryable=True
            ) from exc
        payload = self._personal_check(resp)
        raw = dict(payload)
        raw["channel"] = "wecom_personal"
        caption = payload.get("caption_msg_id")
        if caption:
            # send.py turns this into the "sent:<id>" marker so the mirror can
            # skip the caption it would otherwise see as a brand-new message.
            raw["caption_message_id"] = caption
        return SendResult(platform_msg_id=str(payload.get("msg_id") or ""), raw=raw)

    async def send_text_as_user(
        self, account: AccountContext, to_platform_id: str, text: str
    ) -> SendResult:
        """Send as the operator through the bridge (personal channel only)."""
        if not self._personal_configured:
            raise CapabilityError("企微个人通道未启用（WECOM_PERSONAL_ENABLED/BASE_URL/TOKEN）")
        return await self._personal_send(chat_id=to_platform_id, text=text)

    async def list_chat_members(
        self, account: AccountContext, chat_id: str
    ) -> list[dict[str, str]]:
        if not self._personal_configured:
            return []
        payload = await self._personal_get(
            f"/v1/conversations/{quote(chat_id, safe='')}/members"
        )
        members: list[dict[str, str]] = []
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            userid = str(item.get("userid") or "").strip()
            if not userid:
                continue
            members.append({"id": userid, "name": str(item.get("name") or "")})
        return members

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._expires:
            return self._token
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(
                f"{BASE}/gettoken",
                params={"corpid": self.settings.wecom_corp_id, "corpsecret": self.settings.wecom_secret},
            )
        data = self._json(resp)
        if data.get("errcode") != 0:
            raise PlatformError(f"企微 token 获取失败: {data.get('errmsg')}", code="wecom_token")
        self._token = data["access_token"]
        self._expires = time.monotonic() + max(int(data.get("expires_in", 7200)) - 300, 60)
        return self._token

    @staticmethod
    def _json(resp: httpx.Response) -> dict[str, Any]:
        try:
            return resp.json()
        except ValueError as exc:
            raise PlatformError(f"企微返回非 JSON ({resp.status_code})", code="wecom_bad_response") from exc

    def _check(self, resp: httpx.Response) -> dict[str, Any]:
        data = self._json(resp)
        if resp.status_code >= 400 or data.get("errcode", 0) != 0:
            raise PlatformError(
                f"企微接口失败: {data.get('errmsg') or resp.text[:200]}",
                code=f"wecom_{data.get('errcode', resp.status_code)}",
                retryable=resp.status_code >= 500,
            )
        return data

    async def send_text(
        self,
        account: AccountContext,
        to_platform_id: str,
        text: str,
        mentions: list[dict[str, str]] | None = None,
    ) -> SendResult:
        if self._personal_configured:
            # chat_type is left out on purpose: send.py only hands us a handle,
            # and the bridge resolves the conversation from chat_id.
            return await self._personal_send(
                chat_id=to_platform_id, text=text, mentions=mentions
            )
        if self._mcp_configured:
            # Official MCP 「消息」: sends AS THE AUTHORISED MEMBER. Preferred over
            # every bot/application identity path because the recipient sees the
            # operator, not the bot.
            try:
                return await self._mcp_send(to_platform_id, text)
            except PlatformError as exc:
                if exc.code in {"wecom_mcp_unconfigured"}:
                    pass  # fall through to the older paths
                elif self.settings.wecom_aibot_only:
                    # The aibot path is the configured channel (aibot-only
                    # deployment): keep the message delivered and report which
                    # identity actually carried it.
                    logger.warning("wecom MCP send failed (%s), falling back to aibot", exc.code)
                else:
                    # NEVER silently downgrade to /message/send: that is the
                    # application identity, which is exactly what made the
                    # recipient see the app 「多IM集成」 instead of the operator
                    # (and the peer's reply then landed outside the MCP chat).
                    # Fail with the actionable reason (which chat_id could not
                    # be resolved) rather than delivering under the wrong name.
                    raise
        if self.settings.wecom_aibot_only:
            if self._aibot is None:
                raise CapabilityError("企微 aibot 尚未连接")
            await self._aibot.send_to_chat(to_platform_id, text)
            return SendResult(platform_msg_id="", raw={"channel": "aibot"})
        token = await self._access_token()
        payload: dict[str, Any] = {
            "msgtype": "text",
            "agentid": int(self.settings.wecom_agent_id or 0),
            "text": {"content": text},
        }
        payload["touser"] = to_platform_id
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(f"{BASE}/message/send", params={"access_token": token}, json=payload)
        data = self._check(resp)
        # Application (self-built app) identity: the recipient sees the app, not
        # the operator. Tagged so the UI can tell it apart from the user paths.
        return SendResult(platform_msg_id=str(data.get("msgid", "")), raw={**data, "channel": "wecom_app"})

    async def reply_text(self, account: AccountContext, message: MessageRef, text: str) -> SendResult:
        if self._personal_configured:
            chat_id = message.chat_id or ""
            if not chat_id:
                raw = message.source_raw or {}
                chat_id = str(raw.get("chatid") or "")
            if not chat_id and (message.chat_type or "direct") == "direct":
                # Only a 1:1 chat may use the peer handle as its key.
                chat_id = str(message.sender_platform_id or "")
            if not chat_id:
                # Falling back to sender_platform_id for a group would send the
                # reply into a private chat with that member instead of the
                # group, so fail loudly instead.
                raise PlatformError(
                    "原消息缺少会话上下文，无法回复群聊",
                    code="wecom_reply_chat_missing",
                )
            return await self._personal_send(
                chat_id=chat_id,
                chat_type=message.chat_type or "direct",
                text=text,
                reply_to=message.platform_msg_id or None,
            )
        # An MCP-sourced conversation is a personal chat: answering it through
        # the application API would show the *app* as the sender, which is the
        # one thing this channel exists to avoid. The message carries the
        # opaque chat id, which the adapter already accepts as a handle.
        raw = message.source_raw or {}
        if self._mcp_configured and raw.get("source") == "wecom_mcp":
            # The mirror stores the opaque MCP session id on the row; prefer it
            # (a single chat is keyed by the peer's userid in platform_chat_id,
            # which would need a directory round-trip to resolve back).
            chat_id = str(raw.get("mcp_chat_id") or message.chat_id or "")
            if not chat_id and (message.chat_type or "direct") == "direct":
                chat_id = str(message.sender_platform_id or "")
            if not chat_id:
                raise PlatformError(
                    "原消息缺少会话上下文，无法回复群聊",
                    code="wecom_reply_chat_missing",
                )
            try:
                return await self._mcp_send(chat_id, text)
            except PlatformError as exc:
                if not self.settings.wecom_aibot_only:
                    raise
                logger.warning("wecom MCP reply failed (%s), falling back to aibot", exc.code)
        # Aibot conversations must be answered inside the same WebSocket frame,
        # otherwise the text lands in the application chat and the operator sees
        # a "reply" in a different conversation.
        channel = self._aibot
        if channel is not None and message.platform_msg_id:
            if channel.has_frame(message.platform_msg_id):
                await channel.reply_in_conversation(message.platform_msg_id, text)
                return SendResult(platform_msg_id="", raw={"channel": "aibot"})
            if (message.source_raw or {}).get("aibotid"):
                if self.settings.wecom_aibot_only and hasattr(channel, "send_to_chat"):
                    raw = message.source_raw or {}
                    chat_id = str(raw.get("chatid") or message.sender_platform_id or "")
                    if chat_id:
                        await channel.send_to_chat(chat_id, text)
                        return SendResult(platform_msg_id="", raw={"channel": "aibot_proactive"})
                raise PlatformError(
                    "企微 aibot 消息帧已失效（Relay 可能重启过），请在企微里重新发一条消息再回复",
                    code="wecom_aibot_frame_missing",
                )
        # WeCom has no native quote-reply API for self-built apps. The product
        # contract is "deliver a reply", so use the reliable app message channel.
        token = await self._access_token()
        payload: dict[str, Any] = {
            "msgtype": "text",
            "agentid": int(self.settings.wecom_agent_id or 0),
            "text": {"content": text},
        }
        if message.chat_type == "group" and message.chat_id:
            payload["chatid"] = message.chat_id
        else:
            payload["touser"] = message.sender_platform_id or ""
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(f"{BASE}/message/send", params={"access_token": token}, json=payload)
        data = self._check(resp)
        return SendResult(platform_msg_id=str(data.get("msgid", "")), raw={**data, "channel": "wecom_app"})

    async def create_task(
        self, account: AccountContext, draft: TaskDraft, assignee: AccountContext | None = None
    ) -> PlatformTaskRef:
        raise CapabilityError(
            "企业微信服务端不支持创建待办。请使用企微客户端 H5 的 JS-SDK 创建，"
            "并把返回的 todo_id 回传到统一任务。"
        )

    async def send_file(
        self,
        account: AccountContext,
        to_platform_id: str,
        file: OutboundFile,
        text: str | None = None,
        *,
        chat_id: str | None = None,
        as_user: bool = False,
        chat_type: str | None = None,
    ) -> SendResult:
        """Send one image/file.

        Routing (all verified against the live deployment 2026-12-18):

        * personal bridge: file + caption in one request (operator identity);
        * group chat: the application API can only address groups the app
          itself created (``appchat``); an ordinary conversation group id is
          rejected with ``82001 All touser & toparty & totag & ticket invalid``
          (that is what the three failed outbound image rows were). The
          intelligent robot is the ONLY channel that can drop media into a
          normal group, so a group uses the aibot WebSocket proactively;
        * direct chat: the application API addresses the member by
          ``touser=userid`` and works for every member (application identity);
          the aibot is the fallback when app credentials are missing or the
          app call fails. WeCom has no official user-identity API for media —
          MCP ``message_send`` is text-only, so images/files always show as
          the application or the bot, never as the operator.

        The caption is sent AFTER the file: an orphan caption with no file is
        worse than no caption at all. It stays best-effort — the file was
        already delivered, so a caption failure is recorded on the raw result
        instead of turning a delivered file into a failed send.
        """
        if not file.data:
            raise CapabilityError("不能发送空文件")
        if len(file.data) > MAX_FILE_BYTES:
            raise CapabilityError("企微单文件不能超过 20MB")
        if self._personal_configured:
            # One request carries both the file and its caption, so the bridge
            # can emit them as a single logical send and report the caption id.
            return await self._personal_send_file(
                chat_id or to_platform_id, file, text
            )
        target = chat_id or to_platform_id
        kind = "group" if (chat_type or "").lower() == "group" else "direct"
        if self.settings.wecom_aibot_only:
            # aibot-only deployments speak only through the bot (and there the
            # bot is the configured channel for every conversation).
            if self._aibot is None:
                raise CapabilityError("企微 aibot 尚未连接")
            result = await self._aibot_send_media(target, file, kind)
            return await self._attach_caption(account, result, kind, to_platform_id, chat_id, text)

        if kind == "group":
            if self._aibot is None:
                raise CapabilityError(
                    "企业微信群聊的图片/文件只能由智能机器人（aibot）发送，但机器人当前未连接；"
                    "自建应用只能给单聊成员（touser）发消息，无法发到普通群聊。"
                )
            result = await self._aibot_send_media(target, file, kind)
            return await self._attach_caption(account, result, kind, to_platform_id, chat_id, text)

        # Direct chat: application API first (touser), aibot as fallback.
        app_error: PlatformError | None = None
        if (self.settings.wecom_corp_id or "").strip() and (self.settings.wecom_secret or "").strip():
            try:
                result = await self._app_send_media(to_platform_id, file)
            except PlatformError as exc:
                app_error = exc
                logger.warning("wecom app media send failed (%s), trying aibot", exc.code)
            else:
                return await self._attach_caption(account, result, kind, to_platform_id, chat_id, text)
        if self._aibot is not None:
            if app_error is not None:
                logger.warning("wecom app media send failed (%s); falling back to aibot", app_error.code)
            result = await self._aibot_send_media(to_platform_id, file, kind)
            return await self._attach_caption(account, result, kind, to_platform_id, chat_id, text)
        if app_error is not None:
            raise app_error
        raise CapabilityError(
            "企业微信未配置应用凭据（WECOM_CORP_ID / WECOM_SECRET），且 aibot 未连接，无法发送文件"
        )

    async def _app_send_media(
        self, to_platform_id: str, file: OutboundFile
    ) -> SendResult:
        """Application-identity media send to ONE member (``touser``).

        The app API's ``chatid`` only accepts an app-created group id, so this
        helper is deliberately single-chat only; groups go through the aibot.
        Images are uploaded as ``type=image`` and sent as ``msgtype=image`` so
        the recipient sees a picture, not a file attachment.
        """
        is_image = (file.mime_type or "").lower().startswith("image/")
        upload_type = "image" if is_image else "file"
        token = await self._access_token()
        async with httpx.AsyncClient(timeout=120) as client:
            upload = await client.post(
                f"{BASE}/media/upload",
                params={"access_token": token, "type": upload_type},
                files={"media": (file.filename, file.data, file.mime_type or "application/octet-stream")},
            )
            upload_data = self._json(upload)
            media_id = upload_data.get("media_id")
            if upload.status_code >= 400 or not media_id:
                raise PlatformError(
                    f"企微文件上传失败: {upload_data.get('errmsg') or upload.status_code}",
                    code="wecom_file_upload",
                )
            payload: dict[str, Any] = {
                "msgtype": upload_type,
                "agentid": int(self.settings.wecom_agent_id or 0),
                upload_type: {"media_id": media_id},
                "touser": to_platform_id,
            }
            resp = await client.post(f"{BASE}/message/send", params={"access_token": token}, json=payload)
        data = self._check(resp)
        raw: dict[str, Any] = dict(data) if isinstance(data, dict) else {"data": data}
        raw["channel"] = "wecom_app"
        return SendResult(platform_msg_id=str(data.get("msgid", "")), raw=raw)

    async def _aibot_send_media(
        self, target: str, file: OutboundFile, kind: str
    ) -> SendResult:
        """Robot-identity media send over the aibot WebSocket.

        ``kind`` (``direct``/``group``) selects the aibot ``chat_type`` hint
        (1 = userid, 2 = group) so a group id is not resolved as a userid.
        """
        if self._aibot is None:
            raise CapabilityError("企微 aibot 尚未连接")
        send_media = self._aibot.send_media
        accepts_kind = False
        try:
            import inspect

            accepts_kind = "chat_type" in inspect.signature(send_media).parameters
        except (TypeError, ValueError):
            accepts_kind = False
        if accepts_kind:
            await send_media(
                target,
                file.data,
                file.mime_type or "application/octet-stream",
                file.filename,
                chat_type=kind,
            )
        else:
            # A stub/older channel without the chat_type keyword: keep it
            # working (single chats) rather than failing on the signature.
            await send_media(
                target,
                file.data,
                file.mime_type or "application/octet-stream",
                file.filename,
            )
        return SendResult(platform_msg_id="", raw={"channel": "aibot"})

    async def _attach_caption(
        self,
        account: AccountContext,
        result: SendResult,
        kind: str,
        to_platform_id: str,
        chat_id: str | None,
        text: str | None,
    ) -> SendResult:
        """Send the optional caption AFTER a delivered file (best effort)."""
        if not text:
            return result
        target = (chat_id or to_platform_id) if kind == "group" else to_platform_id
        raw: dict[str, Any] = dict(result.raw) if isinstance(result.raw, dict) else {}
        try:
            caption = await self.send_text(account, target, text)
        except PlatformError as exc:
            logger.warning(
                "wecom file was delivered but its caption failed (%s): %s",
                exc.code,
                exc.message,
            )
            raw["caption_error"] = f"[{exc.code}] {exc.message}"[:200]
            return SendResult(platform_msg_id=result.platform_msg_id, raw=raw)
        if caption.platform_msg_id:
            raw["caption_message_id"] = caption.platform_msg_id
        if isinstance(caption.raw, dict) and caption.raw.get("channel"):
            raw["caption_channel"] = str(caption.raw["channel"])[:60]
        return SendResult(platform_msg_id=result.platform_msg_id, raw=raw)

    async def update_task_status(self, account: AccountContext, link: Any, status: str, token: str) -> None:
        access_token = await self._access_token()
        todo_status = 0 if status == "done" else 1
        body = {
            "todo_id": link.platform_task_id,
            "status": todo_status,
            "attendees": [{"userid": account.platform_user_id, "status": todo_status}],
        }
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(f"{BASE}/todo/update", params={"access_token": access_token}, json=body)
        self._check(resp)

    async def fetch_task(self, account: AccountContext, link: Any) -> PlatformTaskState:
        access_token = await self._access_token()
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/todo/get",
                params={"access_token": access_token},
                json={"todo_id_list": [link.platform_task_id]},
            )
        data = self._check(resp)
        items = data.get("data_list") or []
        item = items[0] if items else {}
        todo_status = item.get("todo_status")
        status = "done" if todo_status == 0 else ("in_progress" if todo_status == 1 else "open")
        return PlatformTaskState(
            status=status,
            raw_status=str(todo_status),
            updated_at=None,
            title=item.get("content"),
        )

    async def jsapi_config(self, url: str) -> dict[str, Any]:
        token = await self._access_token()
        if not self._ticket or time.monotonic() >= self._ticket_expires:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(f"{BASE}/get_jsapi_ticket", params={"access_token": token})
            data = self._json(resp)
            if data.get("errcode") != 0:
                raise PlatformError(f"企微 jsapi_ticket 获取失败: {data.get('errmsg')}", code="wecom_ticket")
            self._ticket = data["ticket"]
            self._ticket_expires = time.monotonic() + max(int(data.get("expires_in", 7200)) - 300, 60)
        nonce = secrets.token_hex(8)
        timestamp = int(time.time())
        raw = f"jsapi_ticket={self._ticket}&noncestr={nonce}&timestamp={timestamp}&url={url}"
        signature = hashlib.sha1(raw.encode()).hexdigest()
        return {
            "corp_id": self.settings.wecom_corp_id,
            "agent_id": self.settings.wecom_agent_id,
            "timestamp": timestamp,
            "nonce_str": nonce,
            "signature": signature,
            "url": url,
        }

    async def list_directory_users(self, account: AccountContext) -> list[dict[str, Any]]:
        """List WeCom directory members with the app/contact secret."""
        if self._personal_configured:
            # Same return shape as the app API so services/contacts.py stays
            # unchanged regardless of which identity path is active.
            payload = await self._personal_get("/v1/contacts", {"limit": 200})
            personal_users: list[dict[str, Any]] = []
            for item in payload.get("items") or []:
                if not isinstance(item, dict):
                    continue
                userid = str(item.get("userid") or "").strip()
                if not userid:
                    continue
                personal_users.append(
                    {
                        "open_id": userid,
                        "name": item.get("name") or "企微联系人",
                        "email": item.get("email") or "",
                        "title": item.get("title") or "",
                        "union_id": item.get("union_id") or "",
                        "departments": [],
                    }
                )
            return personal_users
        secret = self.settings.wecom_contact_secret or self.settings.wecom_secret
        if not (self.settings.wecom_corp_id and secret):
            raise CapabilityError(
                "企业微信通讯录未配置：需要 WECOM_CORP_ID 和 "
                "WECOM_SECRET/WECOM_CONTACT_SECRET"
            )
        async with httpx.AsyncClient(timeout=30) as client:
            token_resp = await client.get(
                f"{BASE}/gettoken",
                params={
                    "corpid": self.settings.wecom_corp_id,
                    "corpsecret": secret,
                },
            )
            token_data = self._json(token_resp)
            token = token_data.get("access_token")
            if token_data.get("errcode") != 0 or not token:
                raise PlatformError(
                    f"企业微信通讯录 token 失败: {token_data.get('errmsg')}",
                    code="wecom_contact_token",
                )
            dept_resp = await client.get(
                f"{BASE}/department/list", params={"access_token": token}
            )
            dept_data = self._json(dept_resp)
            if dept_data.get("errcode", 0) != 0:
                errcode = dept_data.get("errcode")
                errmsg = str(dept_data.get("errmsg") or "")
                # 60020 means the caller's egress IP is not on the app's trusted
                # list. The raw English message ("not allow to access from your
                # ip") tells an operator nothing actionable, so explain where the
                # switch lives and what value to add.
                if errcode == 60020:
                    raise PlatformError(
                        "企业微信拒绝本次调用：服务器出口 IP 不在「企业可信IP」白名单内。"
                        "请在 企业微信管理后台 → 应用管理 → 本自建应用 → 企业可信IP "
                        f"中添加服务器出口 IP（{_extract_ip(errmsg) or '见报错中的 from ip'}）后重试。"
                        f"原始报错：{errmsg[:160]}",
                        code="wecom_ip_not_allowed",
                    )
                raise PlatformError(
                    f"企业微信部门读取失败: {errmsg}",
                    code="wecom_department_scope",
                )
            user_resp = await client.get(
                f"{BASE}/user/list",
                params={
                    "access_token": token,
                    "department_id": 1,
                    "fetch_child": 1,
                },
            )
            user_data = self._json(user_resp)
            if user_data.get("errcode", 0) != 0:
                raise PlatformError(
                    f"企业微信成员读取失败: {user_data.get('errmsg')}",
                    code="wecom_member_scope",
                )
        users: list[dict[str, Any]] = []
        for item in user_data.get("userlist") or []:
            user_id = str(item.get("userid") or "").strip()
            if not user_id:
                continue
            users.append(
                {
                    "open_id": user_id,
                    "name": item.get("name") or "企微联系人",
                    "email": item.get("email") or "",
                    "title": item.get("position") or "",
                    "union_id": item.get("unionid") or "",
                    "departments": item.get("department") or [],
                }
            )
        return users

    async def download_file(self, account: AccountContext, file: Any) -> bytes:
        # 1) WeCom MCP media: no URL, bytes live behind message_files_get. The
        #    FileRecord keeps ``wecom_mcp_media:<media_id>`` in platform_file_key
        #    so the lazy-download path (files.ensure_ready) can retry a failed
        #    mirror-time download without any MCP-specific branch there.
        from ..services import wecom_mcp

        file_key = (
            file.platform_file_key
            if hasattr(file, "platform_file_key")
            else file.get("platform_file_key")
        )
        media_id = wecom_mcp.parse_media_file_key(str(file_key or ""))
        if media_id:
            fetched = await wecom_mcp.fetch_media(self.settings, media_id)
            return fetched.data
        url = file.source_url if hasattr(file, "source_url") else file.get("source_url")
        personal_base = self._personal_base()
        # The empty-base guard is load-bearing: "".startswith("") is True, so
        # without it every aibot file would be misrouted once the personal
        # channel is merely configured but not enabled.
        if (
            self._personal_configured
            and personal_base
            and isinstance(url, str)
            and url.startswith(personal_base)
        ):
            return await self._personal_fetch_bytes(url)
        aeskey = file.aeskey if hasattr(file, "aeskey") else file.get("aeskey")
        if not url:
            raise PlatformError("企微文件缺少下载 URL", code="wecom_file_url")
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.get(url)
        if resp.status_code >= 400:
            raise PlatformError(f"企微文件下载 HTTP {resp.status_code}", code="wecom_file_download")
        data = resp.content
        if aeskey:
            try:
                from wecom_aibot_sdk.crypto import decrypt_file
            except ImportError as exc:
                raise PlatformError("缺少 wecom-aibot-sdk，无法解密企微文件", code="wecom_sdk_missing") from exc
            try:
                data = decrypt_file(data, aeskey)
            except Exception as exc:  # noqa: BLE001
                raise PlatformError(f"企微文件解密失败: {exc}", code="wecom_decrypt") from exc
        return data
