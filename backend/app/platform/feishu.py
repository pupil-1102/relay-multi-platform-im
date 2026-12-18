from __future__ import annotations

import json
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from ..services.files import mime_extension, sniff_mime
from ..services.feishu_quota import (
    QUOTA_ERROR_CODE,
    QUOTA_EXHAUSTED_CODE,
    QUOTA_EXHAUSTED_MESSAGE,
    quota_guard,
)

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

BASE = "https://open.feishu.cn/open-apis"
MAX_FILE_BYTES = 30 * 1024 * 1024
# Codes that are transient: IM rate limiting, task throttling, app-level
# throttling. resilience.PlatformGate only retries exc.retryable.
RETRYABLE_CODES = {
    230020,   # IM frequency limit (HTTP 400, not 429)
    99991400,  # app frequency limit
    99991401,  # app frequency limit
    232096,    # resource download throttled
    234044,    # resource download throttled
    1470500,   # task API throttled
    1470422,   # task API throttled
}
# Monthly tenant-wide OpenAPI quota exhausted (HTTP 429, code 99991403).
# Unlike 99991400/99991401 this is NOT a transient rate limit: the quota only
# refreshes next month or after a plan upgrade. Retrying it (3x per idempotent
# call) only multiplies the waste, so it is explicitly non-retryable.
from ..services.feishu_quota import QUOTA_ERROR_CODE, QUOTA_EXHAUSTED_CODE, QUOTA_EXHAUSTED_MESSAGE

# Feishu path parameters come from inbound payloads (message_id / file_key /
# chat_id). Never leave them unquoted: a "?" or "#" would rewrite the request.
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.:@-]+$")


def normalize_feishu_chat_type(value: Any) -> str | None:
    """Map Feishu chat_type/chat_mode to Relay's direct/group vocabulary.

    Unknown values deliberately return ``None``: guessing "direct" for a
    topic group silently disables @ mentions and mislabels the conversation.
    """
    mode = str(value or "").strip().lower()
    if mode in {"p2p", "direct"}:
        return "direct"
    if mode in {"group", "topic", "topic_group"}:
        return "group"
    return None


def _message_uuid(client_msg_id: str | None = None) -> str:
    """Deterministic 32-hex idempotency key for POST /im/v1/messages."""
    if client_msg_id:
        return uuid.uuid5(uuid.NAMESPACE_URL, str(client_msg_id)).hex
    return uuid.uuid4().hex


def _path_id(value: Any) -> str:
    """Quote a single path segment; reject obviously hostile separators."""
    text = str(value or "")
    if not _SAFE_ID.fullmatch(text):
        # Keep the value usable (tests exercise '?' and '/') but make sure the
        # URL path cannot be escaped and the query cannot be rewritten.
        return quote(text, safe="")
    return quote(text, safe="")


# Feishu message types Relay does not render as rich content still deserve a
# readable placeholder; a bare "[interactive]" tells the operator nothing.
MESSAGE_TYPE_LABELS = {
    "folder": "[文件夹]",
    "media": "[音视频]",
    "audio": "[语音]",
    "video": "[视频]",
    "interactive": "[卡片消息]",
    "share_chat": "[群名片]",
    "share_user": "[个人名片]",
    "system": "[系统消息]",
    "location": "[位置]",
    "todo": "[任务]",
    "vote": "[投票]",
    "hongbao": "[红包]",
    "calendar": "[日程]",
    "calendar_share": "[日程分享]",
    "video_chat": "[视频会议]",
    "merge_forward": "[合并转发]",
}


def message_type_label(msg_type: str) -> str:
    """Human label for a message type Relay cannot unpack further."""
    return MESSAGE_TYPE_LABELS.get(msg_type, f"[{msg_type}]")


class FeishuAdapter(PlatformAdapter):
    platform = "feishu"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._tenant_token = ""
        self._tenant_expires = 0.0
        self._user_tokens: dict[str, tuple[str, float]] = {}
        self._chat_names: dict[str, tuple[str, float]] = {}
        self._user_names: dict[str, tuple[str, float]] = {}

    async def get_user_name(self, account: AccountContext, open_id: str) -> str:
        if not open_id:
            return ""
        cached = self._user_names.get(open_id)
        if cached and time.monotonic() < cached[1]:
            return cached[0]
        try:
            headers = await self._headers(account, prefer_user=False)
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{BASE}/contact/v3/users/{_path_id(open_id)}",
                    headers=headers,
                    params={"user_id_type": "open_id"},
                )
            data = self._check(resp)
            user = data.get("user") or {}
            name = str(user.get("name") or user.get("en_name") or "").strip()
        except Exception:  # noqa: BLE001
            name = ""
        self._user_names[open_id] = (name, time.monotonic() + 600)
        return name

    async def get_chat_name(self, account: AccountContext, chat_id: str) -> str:
        """Resolve a Feishu group/direct chat display name; empty when unavailable."""
        if not chat_id:
            return ""
        cached = self._chat_names.get(chat_id)
        if cached and time.monotonic() < cached[1]:
            return cached[0]
        try:
            headers = await self._headers(account, prefer_user=False)
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{BASE}/im/v1/chats/{_path_id(chat_id)}", headers=headers
                )
            data = self._check(resp)
            name = str(data.get("name") or data.get("chat_name") or "").strip()
        except Exception:  # noqa: BLE001
            name = ""
        self._chat_names[chat_id] = (name, time.monotonic() + 600)
        return name

    async def _tenant_access_token(self) -> str:
        if self._tenant_token and time.monotonic() < self._tenant_expires:
            return self._tenant_token
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/auth/v3/tenant_access_token/internal",
                json={"app_id": self.settings.feishu_app_id, "app_secret": self.settings.feishu_app_secret},
            )
        data = self._json(resp)
        if data.get("code") != 0:
            raise PlatformError(f"飞书 tenant token 获取失败: {data.get('msg')}", code="feishu_token")
        self._tenant_token = data["tenant_access_token"]
        self._tenant_expires = time.monotonic() + max(int(data.get("expire", 7200)) - 300, 60)
        return self._tenant_token

    async def _headers(self, account: AccountContext, *, prefer_user: bool) -> dict[str, str]:
        """Explicit identity selection: never silently fall back to the bot.

        Every call site must say whether it needs the operator's user token.
        A missing user token is an actionable OAuth error, not a reason to send
        a message as the wrong identity into the wrong conversation.
        """
        if prefer_user:
            if not account.access_token:
                raise PlatformError(
                    "以本人身份访问飞书需要 user_access_token，请重新完成飞书授权",
                    code="feishu_user_token_missing",
                )
            token = account.access_token
        else:
            token = await self._tenant_access_token()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"}

    @staticmethod
    def _receive_id_type(to_platform_id: str, *, chat_id: str | None = None) -> tuple[str, str]:
        """One place decides the recipient: returns (receive_id, id_type)."""
        if chat_id:
            return chat_id, "chat_id"
        target = str(to_platform_id or "")
        if target.startswith("oc_"):
            return target, "chat_id"
        if "@" in target:
            return target, "email"
        return target, "open_id"

    @staticmethod
    def _json(resp: httpx.Response) -> dict[str, Any]:
        try:
            return resp.json()
        except ValueError as exc:
            raise PlatformError(f"飞书返回非 JSON ({resp.status_code})", code="feishu_bad_response") from exc

    def _check(self, resp: httpx.Response) -> dict[str, Any]:
        data = self._json(resp)
        code = data.get("code", 0)
        app_id = str(getattr(self.settings, "feishu_app_id", "") or "")
        if resp.status_code >= 400 or code != 0:
            # HTTP 400/500 with code=0 used to produce the meaningless
            # "feishu_0"; use the HTTP status as the code instead.
            error_code = f"feishu_{code}" if code else f"feishu_http_{resp.status_code}"
            if code == QUOTA_EXHAUSTED_CODE:
                # Monthly quota: NOT transient even though it arrives as 429.
                # Retrying would burn the remaining budget and log spam three
                # times per poll; surface an actionable message once instead.
                quota_guard.note_exhausted(app_id, detail=str(data.get("msg") or ""))
                raise PlatformError(
                    QUOTA_EXHAUSTED_MESSAGE,
                    code=QUOTA_ERROR_CODE,
                    retryable=False,
                )
            retryable = (
                resp.status_code >= 500
                or resp.status_code == 429
                or code in RETRYABLE_CODES
            )
            raise PlatformError(
                f"飞书接口失败: {data.get('msg') or resp.text[:200]}",
                code=error_code,
                retryable=retryable,
            )
        # Every successful response here is (conservatively) counted against
        # the monthly budget tracker. A success must NOT clear a quota pause:
        # uncounted endpoints (contact, auth) also succeed while the counted
        # quota is gone, and clearing on those made the mirror re-probe every
        # poll — exactly the 30s error loop this guard exists to stop. The
        # mirror clears the pause only after a whole poll round succeeds.
        quota_guard.record_call(app_id)
        return data.get("data", data)

    def _check_file_upload(self, resp: httpx.Response) -> dict[str, Any]:
        """Turn Feishu's 99991679 into an actionable message.

        Uploading a file with a user token needs the *user* identity scope
        ``im:resource:upload``; without it Feishu answers 99991679 with a long
        English blob that tells the operator nothing. The same mapping must
        apply to caption sends (R-08), so ``_message_send`` uses it too.
        """
        try:
            return self._check(resp)
        except PlatformError as exc:
            if exc.code == "feishu_99991679":
                raise PlatformError(
                    "飞书拒绝了以本人身份上传文件：应用缺少用户授权 im:resource:upload。"
                    "请在飞书开放平台给应用勾选该权限（用户身份），重新授权后再试。",
                    code="feishu_user_scope_missing",
                ) from exc
            raise

    def _check_download(self, resp: httpx.Response, *, what: str) -> None:
        """Parse Feishu's JSON error body so 234043 stays distinguishable."""
        if resp.status_code < 400:
            # A successful resource download is also a counted OpenAPI call.
            quota_guard.record_call(str(getattr(self.settings, "feishu_app_id", "") or ""))
            return
        data: dict[str, Any] = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        except ValueError:
            data = {}
        code = data.get("code")
        code_str = f"feishu_{code}" if code else f"feishu_http_{resp.status_code}"
        msg = str(data.get("msg") or resp.text[:200])
        if code == QUOTA_EXHAUSTED_CODE:
            quota_guard.note_exhausted(
                str(getattr(self.settings, "feishu_app_id", "") or ""), detail=msg
            )
            raise PlatformError(
                f"飞书{what}下载失败: {msg}（本月 API 调用额度已用尽，次月 1 日重置或升级版本）",
                code=QUOTA_ERROR_CODE,
                retryable=False,
            )
        raise PlatformError(
            f"飞书{what}下载失败: {msg}",
            code=code_str,
            retryable=(
                resp.status_code >= 500
                or resp.status_code == 429
                or code in RETRYABLE_CODES
                or isinstance(code, int) and code >= 500
            ),
        )

    async def _send_message(
        self,
        *,
        receive_id: str,
        receive_id_type: str,
        msg_type: str,
        content: dict[str, Any],
        authorization: str,
        client_msg_id: str | None = None,
        check=None,
        channel: str | None = None,
    ) -> SendResult:
        """Single implementation for POST /im/v1/messages (uuid + chat_id).

        ``channel`` records which identity carried the message
        (``feishu_user`` vs ``feishu_app``). It is a server-internal marker in
        ``SendResult.raw`` that send.py persists for the UI label; it never
        reaches the wire.
        """
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/im/v1/messages",
                params={"receive_id_type": receive_id_type},
                headers={"Authorization": authorization, "Content-Type": "application/json; charset=utf-8"},
                json={
                    "receive_id": receive_id,
                    "msg_type": msg_type,
                    "content": json.dumps(content, ensure_ascii=False),
                    "uuid": _message_uuid(client_msg_id),
                },
            )
        data = (check or self._check)(resp)
        raw: dict[str, Any] = dict(data) if isinstance(data, dict) else {"data": data}
        # Feishu returns the real chat_id for open_id/email targets. Returning
        # it lets the service layer keep one stable conversation key (R-03).
        raw.setdefault("chat_id", raw.get("chat_id") or (receive_id if receive_id_type == "chat_id" else None))
        if channel:
            raw["channel"] = channel
        return SendResult(platform_msg_id=raw.get("message_id", ""), raw=raw)

    async def send_text(
        self, account: AccountContext, to_platform_id: str, text: str, *, client_msg_id: str | None = None
    ) -> SendResult:
        """Bot identity (tenant token). Used for group chats and bot replies."""
        headers = await self._headers(account, prefer_user=False)
        receive_id, receive_type = self._receive_id_type(to_platform_id)
        return await self._send_message(
            receive_id=receive_id,
            receive_id_type=receive_type,
            msg_type="text",
            content={"text": text},
            authorization=headers["Authorization"],
            client_msg_id=client_msg_id,
            channel="feishu_app",
        )

    async def reply_text(self, account: AccountContext, message: MessageRef, text: str) -> SendResult:
        # Replies to the operator's own messages must appear as the operator;
        # the reply endpoint itself is tenant/user agnostic but needs the user
        # token when the source came through the personal mirror.
        headers = await self._headers(account, prefer_user=True)
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/im/v1/messages/{_path_id(message.platform_msg_id)}/reply",
                headers=headers,
                json={
                    "msg_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                    "uuid": _message_uuid(),
                },
            )
        data = self._check(resp)
        raw: dict[str, Any] = dict(data) if isinstance(data, dict) else {"data": data}
        raw.setdefault("chat_id", message.chat_id)
        raw["channel"] = "feishu_user"
        return SendResult(platform_msg_id=raw.get("message_id", ""), raw=raw)

    async def send_text_as_user(
        self,
        account: AccountContext,
        to_platform_id: str,
        text: str,
        *,
        chat_id: str | None = None,
        client_msg_id: str | None = None,
    ) -> SendResult:
        """Send as the authenticated operator (user_access_token), not the bot."""
        headers = await self._headers(account, prefer_user=True)
        receive_id, receive_type = self._receive_id_type(to_platform_id, chat_id=chat_id)
        return await self._send_message(
            receive_id=receive_id,
            receive_id_type=receive_type,
            msg_type="text",
            content={"text": text},
            authorization=headers["Authorization"],
            client_msg_id=client_msg_id,
            check=self._check_file_upload,
            channel="feishu_user",
        )

    async def resolve_open_id_by_mobile(
        self, account: AccountContext, mobile: str
    ) -> str:
        """Resolve a Feishu directory mobile to its open_id.

        External contacts are generally outside the tenant directory and will
        not resolve here; callers should ask for their open_id/email instead.
        """
        return await self._resolve_open_id(account, "mobiles", mobile)

    async def resolve_open_id_by_email(
        self, account: AccountContext, email: str
    ) -> str:
        """Resolve a Feishu directory email to its open_id."""
        return await self._resolve_open_id(account, "emails", email)

    async def download_image(
        self, account: AccountContext, message_id: str, image_key: str
    ) -> tuple[bytes, str, str]:
        """Download an inbound Feishu image resource from its message."""
        return await self.download_message_resource(account, message_id, image_key, "image")

    async def download_message_resource(
        self,
        account: AccountContext,
        message_id: str,
        file_key: str,
        resource_type: str,
        *,
        as_user: bool = False,
        max_bytes: int | None = None,
    ) -> tuple[bytes, str, str]:
        """Download a message resource (image/file) from Feishu.

        ``max_bytes`` caps the buffered response; a malicious "image" must not
        be allowed to exhaust memory before the file-size check runs.
        """
        headers = await self._headers(account, prefer_user=as_user)
        limit = max_bytes if max_bytes is not None else MAX_FILE_BYTES
        async with httpx.AsyncClient(timeout=30) as client:
            async with client.stream(
                "GET",
                f"{BASE}/im/v1/messages/{_path_id(message_id)}/resources/{_path_id(file_key)}",
                params={"type": resource_type},
                headers={"Authorization": headers["Authorization"]},
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    self._check_download(resp, what="资源")
                declared = (resp.headers.get("content-type") or "").split(";")[0].strip()
                content_length = resp.headers.get("content-length")
                if content_length and content_length.isdigit() and int(content_length) > limit:
                    raise PlatformError(
                        f"飞书资源超过 {limit // (1024 * 1024)}MB 上限，已拒绝下载",
                        code="feishu_resource_too_large",
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise PlatformError(
                            f"飞书资源超过 {limit // (1024 * 1024)}MB 上限，已中断下载",
                            code="feishu_resource_too_large",
                        )
                    chunks.append(chunk)
                data = b"".join(chunks)
        mime = sniff_mime(data, declared)
        ext = mime_extension(mime).lstrip(".") or "bin"
        return data, mime, f"feishu-{resource_type}-{str(file_key)[:12]}.{ext}"

    async def list_chat_members(
        self, account: AccountContext, chat_id: str
    ) -> list[dict[str, str]]:
        headers = await self._headers(account, prefer_user=False)
        items: list[dict[str, str]] = []
        page_token = ""
        async with httpx.AsyncClient(timeout=20) as client:
            for _ in range(50):
                params: dict[str, Any] = {"member_id_type": "open_id", "page_size": 100}
                if page_token:
                    params["page_token"] = page_token
                resp = await client.get(
                    f"{BASE}/im/v1/chats/{_path_id(chat_id)}/members",
                    params=params,
                    headers=headers,
                )
                data = self._check(resp)
                for item in data.get("items") or []:
                    member_id = str(item.get("member_id") or "")
                    name = str(item.get("name") or "").strip()
                    if member_id and member_id.startswith("ou_"):
                        items.append({"id": member_id, "name": name or "飞书成员"})
                if not data.get("has_more"):
                    break
                page_token = str(data.get("page_token") or "")
                if not page_token:
                    break
        return items

    async def list_user_chats(self, account: AccountContext) -> list[dict[str, Any]]:
        headers = await self._headers(account, prefer_user=True)
        chats: list[dict[str, Any]] = []
        page_token = ""
        async with httpx.AsyncClient(timeout=30) as client:
            for _ in range(50):
                params: dict[str, Any] = {"page_size": 100, "user_id_type": "open_id"}
                if page_token:
                    params["page_token"] = page_token
                resp = await client.get(f"{BASE}/im/v1/chats", params=params, headers=headers)
                data = self._check(resp)
                chats.extend(data.get("items") or [])
                if not data.get("has_more"):
                    break
                page_token = str(data.get("page_token") or "")
                if not page_token:
                    break
        return chats

    async def list_user_chat_messages(
        self,
        account: AccountContext,
        chat_id: str,
        page_size: int = 50,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        max_pages: int = 50,
    ) -> list[dict[str, Any]]:
        """Read a personal chat's messages, newest first.

        ``start_time`` / ``end_time`` (epoch seconds) are the incremental window
        the mirror passes from its per-chat watermark; without them every poll
        re-read the entire chat history, which is what burned the monthly
        tenant quota. ``max_pages`` bounds how far back a single sync goes.
        """
        headers = await self._headers(account, prefer_user=True)
        items: list[dict[str, Any]] = []
        page_token = ""
        size = min(max(page_size, 1), 50)
        pages = max(int(max_pages), 1)
        async with httpx.AsyncClient(timeout=30) as client:
            for _ in range(pages):
                params: dict[str, Any] = {
                    "container_id_type": "chat",
                    "container_id": chat_id,
                    # Keep the sort order identical on every page; changing it
                    # mid-pagination would duplicate or skip messages.
                    "sort_type": "ByCreateTimeDesc",
                    "page_size": size,
                }
                if start_time is not None:
                    params["start_time"] = str(int(start_time))
                if end_time is not None:
                    params["end_time"] = str(int(end_time))
                if page_token:
                    params["page_token"] = page_token
                resp = await client.get(f"{BASE}/im/v1/messages", params=params, headers=headers)
                data = self._check(resp)
                items.extend(data.get("items") or [])
                if not data.get("has_more"):
                    break
                page_token = str(data.get("page_token") or "")
                if not page_token:
                    break
        return items

    async def search_user_p2p_chats(
        self, account: AccountContext, days: int = 7
    ) -> list[dict[str, Any]]:
        """Discover personal p2p chat IDs through user message search.

        The chat-list API intentionally excludes p2p conversations. Feishu's
        message search returns ``chat_id`` + ``is_p2p_chat`` for the user's
        visible messages, which gives us the missing IDs.
        """
        headers = await self._headers(account, prefer_user=True)
        # ``days`` used to be dead: the search API returned *all* history while
        # the UI claimed "last 7 days". Wire it into the request filter.
        start = int((datetime.now(UTC) - timedelta(days=max(days, 1))).timestamp())
        body: dict[str, Any] = {
            "filter": {"chat_type": "p2p"},
            "time_range": {"start_time": str(start), "end_time": str(int(datetime.now(UTC).timestamp()))},
        }
        chats: dict[str, dict[str, Any]] = {}
        page_token = ""
        pages = 0
        async with httpx.AsyncClient(timeout=30) as client:
            for _ in range(20):
                pages += 1
                params = {"page_size": 30, "user_id_type": "open_id"}
                if page_token:
                    params["page_token"] = page_token
                resp = await client.post(
                    f"{BASE}/im/v1/messages/search",
                    params=params,
                    headers=headers,
                    json=body,
                )
                data = self._check(resp)
                for item in data.get("items") or []:
                    meta = item.get("meta_data") or {}
                    chat_id = str(meta.get("chat_id") or item.get("chat_id") or "")
                    if not chat_id:
                        continue
                    display = str(item.get("display_info") or "").strip()
                    display_name = display.split("\n", 1)[0].strip() if display else ""
                    if len(display_name) > 40:
                        display_name = display_name[:40]
                    chats[chat_id] = {
                        "chat_id": chat_id,
                        "chat_mode": "p2p",
                        "name": display_name,
                    }
                if not data.get("has_more"):
                    break
                page_token = str(data.get("page_token") or "")
                if not page_token:
                    break
            else:
                # The 20-page ceiling is a safety valve, not a silent success.
                import logging

                logging.getLogger(__name__).warning(
                    "Feishu p2p chat search hit the 20-page ceiling after %s pages; "
                    "older conversations may be missing",
                    pages,
                )
        return list(chats.values())

    async def search_recent_p2p_chats(
        self, account: AccountContext, seconds: int = 180, page_size: int = 50
    ) -> list[dict[str, Any]]:
        """Discover p2p chats active in the last ``seconds`` (single page).

        Fast path for brand-new contacts: ``im/v1/messages/search`` starts
        returning a message ~10s after it is sent, so one short-window page per
        mirror poll finds a newly started 1:1 conversation within seconds
        without walking the whole 7-day history. The paginated 7-day search
        stays the slower backfill (it also finds chats whose last message is
        older than the window).
        """
        headers = await self._headers(account, prefer_user=True)
        now = datetime.now(UTC)
        start = int((now - timedelta(seconds=max(seconds, 30))).timestamp())
        body: dict[str, Any] = {
            "filter": {"chat_type": "p2p"},
            "time_range": {
                "start_time": str(start),
                "end_time": str(int(now.timestamp())),
            },
        }
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{BASE}/im/v1/messages/search",
                params={"page_size": min(max(page_size, 1), 50), "user_id_type": "open_id"},
                headers=headers,
                json=body,
            )
        data = self._check(resp)
        chats: dict[str, dict[str, Any]] = {}
        for item in data.get("items") or []:
            meta = item.get("meta_data") or {}
            chat_id = str(meta.get("chat_id") or item.get("chat_id") or "")
            if not chat_id:
                continue
            display = str(item.get("display_info") or "").strip()
            display_name = display.split("\n", 1)[0].strip() if display else ""
            if len(display_name) > 40:
                display_name = display_name[:40]
            chats[chat_id] = {
                "chat_id": chat_id,
                "chat_mode": "p2p",
                "name": display_name,
            }
        return list(chats.values())

    async def _resolve_open_id(
        self, account: AccountContext, field: str, value: str
    ) -> str:
        headers = await self._headers(account, prefer_user=False)
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/contact/v3/users/batch_get_id",
                params={"user_id_type": "open_id"},
                headers=headers,
                json={field: [value]},
            )
        data = self._check(resp)
        for item in data.get("user_list") or []:
            if item.get("user_id"):
                return str(item["user_id"])
        return ""

    async def list_directory_users(self, account: AccountContext) -> list[dict[str, Any]]:
        """List visible directory users via the maintained find_by_department API.

        ``/contact/v3/users`` is a legacy endpoint that only returns users
        directly attached to department 0 (and needs full-directory scope).
        Walk the department tree instead, keeping one page_token loop per
        department so large orgs are not truncated.
        """
        headers = await self._headers(account, prefer_user=False)
        users: list[dict[str, Any]] = []
        seen: set[str] = set()
        departments: list[str] = ["0"]
        visited: set[str] = set()
        async with httpx.AsyncClient(timeout=20) as client:
            while departments:
                department_id = departments.pop(0)
                if department_id in visited:
                    continue
                visited.add(department_id)
                page_token = ""
                for _ in range(10):
                    params: dict[str, Any] = {
                        "department_id": department_id,
                        "page_size": 50,
                        "user_id_type": "open_id",
                    }
                    if page_token:
                        params["page_token"] = page_token
                    resp = await client.get(
                        f"{BASE}/contact/v3/users/find_by_department",
                        headers=headers,
                        params=params,
                    )
                    data = self._check(resp)
                    for item in data.get("items") or []:
                        uid = str(item.get("open_id") or item.get("user_id") or "")
                        if uid and uid not in seen:
                            seen.add(uid)
                            users.append(item)
                    if not data.get("has_more"):
                        break
                    page_token = str(data.get("page_token") or "")
                    if not page_token:
                        break
                # Discover sub-departments with the same tenant token.
                child_resp = await client.get(
                    f"{BASE}/contact/v3/departments/{_path_id(department_id)}/children",
                    params={"department_id_type": "open_department_id", "page_size": 50},
                    headers=headers,
                )
                try:
                    child_data = self._check(child_resp)
                except PlatformError:
                    child_data = {}
                for child in child_data.get("items") or []:
                    child_id = str(child.get("department_id") or "")
                    if child_id and child_id not in visited:
                        departments.append(child_id)
        return users

    async def send_file(
        self,
        account: AccountContext,
        to_platform_id: str,
        file: OutboundFile,
        text: str | None = None,
        *,
        chat_id: str | None = None,
        as_user: bool = False,
        client_msg_id: str | None = None,
    ) -> SendResult:
        if not file.data:
            raise CapabilityError("不能发送空文件")
        if len(file.data) > MAX_FILE_BYTES:
            raise CapabilityError("飞书单文件不能超过 30MB")
        # Identity is decided by the service layer, never by an ID prefix.
        headers = await self._headers(account, prefer_user=as_user)
        receive_id, receive_type = self._receive_id_type(to_platform_id, chat_id=chat_id)
        caption: SendResult | None = None
        async with httpx.AsyncClient(timeout=120) as client:
            upload = await client.post(
                f"{BASE}/im/v1/files",
                headers={"Authorization": headers["Authorization"]},
                data={"file_type": "stream", "file_name": file.filename},
                files={"file": (file.filename, file.data, file.mime_type or "application/octet-stream")},
            )
            upload_data = self._check_file_upload(upload)
            file_key = upload_data.get("file_key")
            if not file_key:
                raise PlatformError("飞书文件上传未返回 file_key", code="feishu_file_key")
            # The file message must succeed BEFORE its caption: an orphan
            # caption with no file is worse than no caption at all.
            resp = await client.post(
                f"{BASE}/im/v1/messages",
                params={"receive_id_type": receive_type},
                headers=headers,
                json={
                    "receive_id": receive_id,
                    "msg_type": "file",
                    "content": json.dumps({"file_key": file_key}, ensure_ascii=False),
                    "uuid": _message_uuid(f"{client_msg_id or ''}:file"),
                },
            )
            data = self._check_file_upload(resp)
            raw: dict[str, Any] = dict(data) if isinstance(data, dict) else {"data": data}
            raw.setdefault("chat_id", receive_id if receive_type == "chat_id" else raw.get("chat_id"))
            if text:
                caption = await self._send_message(
                    receive_id=receive_id,
                    receive_id_type=receive_type,
                    msg_type="text",
                    content={"text": text},
                    authorization=headers["Authorization"],
                    client_msg_id=f"{client_msg_id or ''}:caption" if client_msg_id else None,
                    check=self._check_file_upload,
                    channel="feishu_user" if as_user else "feishu_app",
                )
                if caption.platform_msg_id:
                    raw["caption_message_id"] = caption.platform_msg_id
            raw["channel"] = "feishu_user" if as_user else "feishu_app"
        return SendResult(platform_msg_id=data.get("message_id", ""), raw=raw)

    async def create_task(
        self, account: AccountContext, draft: TaskDraft, assignee: AccountContext | None = None
    ) -> PlatformTaskRef:
        headers = await self._headers(account, prefer_user=True)
        members: list[dict[str, Any]] = []
        # TaskDraft (base.py) carries assignee/owner platform ids; honour both
        # instead of silently creating an unassigned task.
        assignee_id = (
            (assignee.platform_user_id if assignee else None)
            or draft.assignee_platform_id
            or draft.owner_platform_id
        )
        if assignee_id:
            members.append({"id": assignee_id, "type": "user", "role": "assignee"})
        body: dict[str, Any] = {
            "summary": draft.title[:3000],
            "description": (draft.description or "")[:3000],
            "extra": json.dumps({"relay_task_id": draft.unified_id}, ensure_ascii=False),
            "members": members,
        }
        if draft.due_at:
            due = draft.due_at
            if due.tzinfo is None:
                # A naive due_at is a UTC wall-clock value from the client, not
                # a server-local time: interpreting it with the host timezone
                # would shift the Feishu deadline by hours.
                due = due.replace(tzinfo=UTC)
            body["due"] = {"timestamp": str(int(due.timestamp() * 1000)), "is_all_day": False}
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/task/v2/tasks",
                params={"user_id_type": "open_id"},
                headers=headers,
                json=body,
            )
        data = self._check(resp)
        task = data.get("task", {})
        return PlatformTaskRef(
            platform_task_id=task.get("guid", ""),
            platform_status="done" if task.get("completed_at") not in (None, "", "0") else "open",
            meta={"raw": task},
        )

    async def update_task_status(self, account: AccountContext, link: Any, status: str, token: str) -> None:
        headers = await self._headers(account, prefer_user=True)
        task_id = _path_id(link.platform_task_id)
        if status == "done":
            # Feishu answers 1470400 when a completed task is completed again.
            # Read first and short-circuit instead of writing a second non-zero
            # completed_at.
            async with httpx.AsyncClient(timeout=20) as client:
                current = await client.get(
                    f"{BASE}/task/v2/tasks/{task_id}",
                    params={"user_id_type": "open_id"},
                    headers=headers,
                )
            state = self._check(current)
            task = state.get("task", {}) if isinstance(state, dict) else {}
            if str(task.get("completed_at") or "0") not in ("", "0"):
                return
            completed_at = str(int(datetime.now(UTC).timestamp() * 1000))
        else:
            # Reopening is only meaningful for a task that is currently done;
            # otherwise a plain "in_progress" change would silently undo a
            # completion on the Feishu side.
            async with httpx.AsyncClient(timeout=20) as client:
                current = await client.get(
                    f"{BASE}/task/v2/tasks/{task_id}",
                    params={"user_id_type": "open_id"},
                    headers=headers,
                )
            state = self._check(current)
            task = state.get("task", {}) if isinstance(state, dict) else {}
            if str(task.get("completed_at") or "0") in ("", "0"):
                return
            completed_at = "0"
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.patch(
                f"{BASE}/task/v2/tasks/{task_id}",
                params={"user_id_type": "open_id"},
                headers=headers,
                json={"task": {"completed_at": completed_at}, "update_fields": ["completed_at"]},
            )
        self._check(resp)

    async def health_check(self) -> None:
        """Raise a PlatformError when app credentials cannot mint a tenant token."""
        await self._tenant_access_token()

    async def subscribe_user_tasks(self, account: AccountContext) -> bool:
        """Ask Feishu to deliver task updates visible to this user.

        Required before ``task.task.update_user_access_v2`` events arrive. The
        subscription is idempotent; calling it again on reconnect is harmless.
        """
        if not account.access_token:
            raise PlatformError("飞书用户任务订阅需要 user_access_token", code="feishu_user_token_missing")
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/task/v2/task_v2/task_subscription",
                params={"user_id_type": "open_id"},
                headers={
                    "Authorization": f"Bearer {account.access_token}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                json={},
            )
        data = self._check(resp)
        return bool(data is not None)

    async def fetch_task(self, account: AccountContext, link: Any) -> PlatformTaskState:
        headers = await self._headers(account, prefer_user=True)
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(
                f"{BASE}/task/v2/tasks/{_path_id(link.platform_task_id)}",
                params={"user_id_type": "open_id"},
                headers=headers,
            )
        data = self._check(resp)
        task = data.get("task", {})
        status = "done" if task.get("completed_at") not in (None, "", "0") else "open"
        return PlatformTaskState(
            status=status,
            raw_status=str(task.get("completed_at", "")),
            updated_at=None,
            title=task.get("summary"),
        )

    async def download_file(self, account: AccountContext, file: Any) -> bytes:
        # Lazy re-download of a PENDING mirror attachment needs the same user
        # identity that originally received the resource.
        headers = await self._headers(account, prefer_user=True)
        message_id = file.message_id if hasattr(file, "message_id") else file.get("message_id")
        file_key = file.platform_file_key if hasattr(file, "platform_file_key") else file.get("platform_file_key")
        if not message_id or not file_key:
            raise PlatformError("飞书文件缺少 message_id 或 file_key", code="feishu_file_ref")
        limit = getattr(account, "max_file_bytes", None) or MAX_FILE_BYTES
        async with httpx.AsyncClient(timeout=60) as client:
            async with client.stream(
                "GET",
                f"{BASE}/im/v1/messages/{_path_id(message_id)}/resources/{_path_id(file_key)}",
                params={"type": "file"},
                headers={"Authorization": headers["Authorization"]},
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    self._check_download(resp, what="文件")
                content_length = resp.headers.get("content-length")
                if content_length and content_length.isdigit() and int(content_length) > limit:
                    raise PlatformError(
                        f"飞书文件超过 {limit // (1024 * 1024)}MB 上限，已拒绝下载",
                        code="feishu_file_too_large",
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise PlatformError(
                            f"飞书文件超过 {limit // (1024 * 1024)}MB 上限，已中断下载",
                            code="feishu_file_too_large",
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
