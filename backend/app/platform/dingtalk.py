from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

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
from .dws_cli import communicate_or_kill, dws_env

logger = logging.getLogger(__name__)

BASE = "https://api.dingtalk.com"
MAX_FILE_BYTES = 20 * 1024 * 1024

# dws reports expiry as a structured body, not as the English word "login":
#   {"reason": "...", "server_error_code": "invalidParameter.authCode.notFound"}
# A substring test for 登录/login/authenticated therefore misses a real expired
# session and tells the operator "send failed" instead of "log in again".
#
# The command is spelled out with a *placeholder* profile on purpose: the same
# message is emitted from ``classify_dws_failure`` (which only sees dws stderr
# and has no idea who the caller is) and from the adapter (which does). The
# adapter appends the real ``--profile <corpId:userId>`` through
# ``dws_login_hint``; a bare ``dws auth login`` would switch ``currentProfile``
# to the new account, which is exactly the identity bug this module prevents.
#
# ``DWS_CONFIG_DIR`` is part of the copy-pasteable command on purpose: without
# it a fresh login lands in the default directory and Relay reads a stale
# login state. Same requirement as ``platform_health._dws_login_commands``.
_DWS_NOT_LOGGED_IN = (
    "dws 未登录或登录态已失效。请在「平台配置」页用钉钉扫码重新授权"
    "（服务器管理员也可以执行 "
    '$env:DWS_CONFIG_DIR="<DINGTALK_DWS_CONFIG_DIR>"; '
    "dws auth login --profile <corpId:userId> 重新授权；"
    "不带 --profile 登录会把 currentProfile 切到新账号，"
    "不设 DWS_CONFIG_DIR 会登录到默认目录，Relay 读不到新登录态）。"
)


def dws_login_hint(profile: str | None) -> str:
    """The "log in again" sentence with this user's real profile filled in."""
    target = profile if profile else "<corpId:userId>"
    return (
        "dws 未登录或登录态已失效。请在「平台配置」页用钉钉扫码重新授权"
        "（服务器管理员也可以执行 "
        '$env:DWS_CONFIG_DIR="<DINGTALK_DWS_CONFIG_DIR>"; '
        f"dws auth login --profile {target} 重新授权；"
        "不带 --profile 登录会把 currentProfile 切到新账号，"
        "不设 DWS_CONFIG_DIR 会登录到默认目录，Relay 读不到新登录态）。"
    )


# --- dws profile resolution -------------------------------------------------
#
# ``dws profile list`` is the 8th dws spawn point and the ONLY one that
# deliberately carries no ``--profile``: it has to enumerate every locally
# logged-in account, so scoping it to one identity would defeat the purpose.
#
# The result is cached in-process for 60s because the command is a pure local
# read — ``dws profile list --help`` states it "列表本身不会刷新 Token", so a
# warm cache can never change the login state. A cache hit must NOT spawn.
#
# Staleness direction: inside the TTL a just-logged-in account can still be
# missing from the cached list, so resolution reports "not found" and the
# caller fails closed. That is the safe direction — it never resolves to
# somebody else's identity. The dws login endpoints invalidate this cache on
# success so the next resolution sees the new account immediately.

_PROFILE_LIST_TTL = 60.0
_profile_list_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def invalidate_dws_profile_cache() -> None:
    """Drop the cached ``profile list`` result (called after a dws login)."""
    _profile_list_cache.clear()


def assert_full_profile(profile: str) -> str:
    """Reject anything that is not the exact ``corpId:userId`` form.

    Called while building argv, so a caller cannot smuggle a bare corpId
    through: ``--profile <corpId>`` exits 0 and silently acts as
    ``currentProfile`` — a different account — and a bare userId is rejected by
    dws with ``local_state_unreadable``. Both were verified on this host.
    """
    value = (profile or "").strip()
    corp, sep, user = value.partition(":")
    if not sep or not corp or not user or ":" in user:
        raise PlatformError(
            f"dws profile 必须是 corpId:userId 全形式，收到 {value!r}。"
            "裸 corpId 会静默落到 currentProfile 的他人账号，裸 userId 直接不可用。",
            code="dingtalk_dws_profile_form",
        )
    return value


async def _run_profile_list(settings: Settings) -> list[dict[str, Any]]:
    """Run ``dws profile list`` (no ``--profile``) and return ``profiles``."""
    command = settings.dingtalk_dws_command
    if not command:
        raise PlatformError(
            "钉钉本人身份操作需要配置 DINGTALK_DWS_COMMAND（dws CLI 路径）",
            code="dingtalk_dws_missing",
        )
    env = dws_env(settings)
    try:
        proc = await asyncio.create_subprocess_exec(
            command,
            "profile",
            "list",
            "--format",
            "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await communicate_or_kill(proc, timeout=30)
    except FileNotFoundError as exc:
        raise PlatformError(
            f"找不到 dws 命令：{command}", code="dingtalk_dws_missing"
        ) from exc
    except asyncio.TimeoutError as exc:
        raise PlatformError(
            "dws profile list 超时", code="dingtalk_dws_timeout", retryable=True
        ) from exc
    if proc.returncode != 0:
        detail = (
            stderr.decode("utf-8", "ignore").strip()
            or stdout.decode("utf-8", "ignore").strip()
        )
        raise PlatformError(
            f"dws profile list 失败: {detail[:400]}", code="dingtalk_dws_profile_list"
        )
    payload = _loads_or_none(stdout.decode("utf-8", "ignore"))
    if not isinstance(payload, dict):
        raise PlatformError("dws profile list 返回非 JSON", code="dingtalk_dws_bad_json")
    rows = payload.get("profiles")
    if not isinstance(rows, list):
        raise PlatformError(
            "dws profile list 返回体缺少 profiles 数组", code="dingtalk_dws_bad_json"
        )
    return [row for row in rows if isinstance(row, dict)]


async def resolve_dws_profile(settings: Settings, user_id: str) -> str:
    """Map a Relay DingTalk ``userId`` to the full ``corpId:userId`` profile.

    Module-level and side-effect free apart from the TTL cache so tests can
    monkeypatch it instead of stubbing ``create_subprocess_exec`` to answer
    both ``profile list`` and ``auth status``.

    Failure points (kept separate from the ``auth status`` second gate — they
    happen in different stages and must not share a message):

    * not in ``profile list``  -> reject, and the caller must NOT spawn
      ``auth status`` afterwards (falling back to ``currentProfile`` there
      would answer with somebody else's login state);
    * same userId under two corps -> reject, never guess.
    """
    wanted = str(user_id or "").strip()
    if not wanted:
        raise PlatformError(
            "缺少当前用户的钉钉 userId，无法解析 dws profile",
            code="dingtalk_dws_profile_missing_user",
        )
    key = settings.dingtalk_dws_config_dir or ""
    now = time.monotonic()
    cached = _profile_list_cache.get(key)
    if cached is not None and (now - cached[0]) < _PROFILE_LIST_TTL:
        rows = cached[1]
    else:
        rows = await _run_profile_list(settings)
        _profile_list_cache[key] = (now, rows)

    # NOTE: ``status`` is deliberately NOT consulted. Both local profiles are
    # currently ``expired``; rejecting on ``status != active`` would refuse
    # every user and turn into a second source of false failures. Login state
    # is decided solely by the ``auth status`` second gate.
    matches = [row for row in rows if str(row.get("userId") or "") == wanted]
    if not matches:
        raise PlatformError(
            f"该 userId 未在 dws profile list 中（userId={wanted}）。"
            "请到「平台配置」页用钉钉扫码授权该账号（服务器管理员也可以执行 "
            "dws auth login --profile <corpId:userId> 登录），"
            "或确认钉钉账号绑定的是正确的 userId。",
            code="dingtalk_dws_profile_not_found",
        )
    corp_ids = {str(row.get("corpId") or "") for row in matches}
    if len(corp_ids) > 1:
        raise PlatformError(
            f"userId={wanted} 在 dws profile list 中对应多个企业（{sorted(corp_ids)}），"
            "无法确定 corpId:userId，拒绝猜测。",
            code="dingtalk_dws_profile_ambiguous",
        )
    row = matches[0]
    corp_id = str(row.get("corpId") or "")
    resolved = str(row.get("profile") or "")
    # Take the ``profile`` field (already ``corpId:userId``) instead of
    # assembling one, then verify it really is the full form for THIS pair.
    if not corp_id or resolved != f"{corp_id}:{wanted}":
        raise PlatformError(
            f"dws profile list 返回的 profile 形式不可用（profile={resolved!r}）。",
            code="dingtalk_dws_profile_form",
        )
    return assert_full_profile(resolved)


# --- direct-chat target type judgement --------------------------------------
#
# ``messages.sender_platform_id`` holds two different ID kinds, decided by who
# wrote the row:
#   * mirror (``dingtalk_mirror.py``)  -> dws ``senderId``, assumed to already be
#     an openDingTalkId (shape-verified on real rows, NOT documented — see the
#     contract's V-2);
#   * bot stream (``runners.py``)      -> ``sender_staff_id``, a userId.
# Guessing by shape is forbidden: a real local userId ``000000000001-700000001``
# contains ``-`` and used to be misread as an openDingTalkId.

TARGET_OPEN_DINGTALK_ID = "open_dingtalk_id"
TARGET_NEEDS_RESOLVE = "needs_resolve"
TARGET_REJECT = "reject"


def resolve_direct_target(value: str, source_raw: dict[str, Any] | None) -> str:
    """Classify a 1:1 target into the three states callers act on.

    One function for both ``chat +messages-send`` and ``+messages-reply`` so the
    judgement cannot drift between them.
    """
    target = str(value or "").strip()
    if not target:
        return TARGET_REJECT
    if not isinstance(source_raw, dict) or not source_raw:
        # ``ingest.py`` stores ``raw_json=None`` for an empty payload and
        # ``send.py`` falls back to ``{}`` when the JSON does not parse.
        return TARGET_REJECT
    if source_raw.get("mirror") is True:
        # Already an openDingTalkId: re-resolving it through ``--query`` would
        # search for an opaque token, find nothing and break a correct target.
        return TARGET_OPEN_DINGTALK_ID
    if source_raw.get("message_id") is not None or source_raw.get("message_type") is not None:
        # Bot stream. ``runners.py``'s ``sender_staff_id or sender_id`` fallback
        # leaves no trace in raw, so the field cannot be told apart and is
        # always treated as a userId; resolution failure rejects.
        return TARGET_NEEDS_RESOLVE
    # Includes old mirror rows that carry senderId/conversationId but lost the
    # ``mirror`` key: senderId is deliberately NOT accepted as a mirror marker.
    return TARGET_REJECT


def pick_resolve_keyword(*candidates: str | None) -> str:
    """First usable ``contact user search`` keyword, or raise.

    Only ``messages.sender_name`` and ``platform_accounts.display_name`` are
    ever passed in. ``users.display_name`` is banned upstream: two local Relay
    users are both named 测试甲 and each binds a different, real dws profile.

    A masked name (``137******02``) is worse than an empty one — ``*`` is not a
    search wildcard, so it looks like a plausible name and returns zero rows.
    """
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value and "*" not in value:
            return value
    raise PlatformError(
        "缺少可用于解析的关键词（显示名为脱敏串或为空），无法把 userId 解析为 openDingTalkId。",
        code="dingtalk_open_id_no_keyword",
    )


def classify_dws_failure(detail: str) -> tuple[str, str, bool]:
    """Map a dws failure to ``(code, user_message, retryable)``.

    ``detail`` is whatever dws wrote to stderr (or stdout on a silent stderr).
    dws emits structured JSON for real failures, so classification reads
    ``reason`` / ``server_error_code`` / ``retryable`` first and only then
    falls back to the historical substring heuristic. Kept module-level and
    public so ``dingtalk_mirror`` can reuse it instead of re-implementing.

    A leading UTF-8 BOM is stripped before parsing: dws output captured and
    re-fed through Windows shells/PowerShell redirection carries one, and a BOM
    makes ``json.loads`` fail. That is not a cosmetic detail — falling through
    to the substring heuristic on a *healthy* body means the literal
    ``"authenticated"`` matches, and a live session gets reported as dead.
    """
    text = (detail or "").lstrip("\ufeff").strip()
    payload: Any = None
    if text:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    if isinstance(payload, dict):
        # ``dws auth status`` self-reports a dead session as
        # ``authenticated: false`` / ``token_valid: false``. That verdict is
        # authoritative whatever the accompanying ``reason`` says, so it is
        # checked before any reason/code dispatch below.
        if payload.get("authenticated") is False or payload.get("token_valid") is False:
            return (
                "dingtalk_dws_not_logged_in",
                f"钉钉本人身份发送失败：{_DWS_NOT_LOGGED_IN}（{text[:200]}）",
                False,
            )
        err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
        reason = str(err.get("reason") or "").strip().lower()
        server_code = str(err.get("server_error_code") or "")
        lowered_code = server_code.lower()
        # Match the dws login failure precisely. A bare ``"auth" in code`` also
        # caught ``InvalidAuthentication`` — that is the *bot* token error of
        # the HTTP API, so reporting it as "dws is not logged in, run
        # dws auth login" sends the operator to re-authorise a healthy session.
        is_login_failure = (
            reason in {"auth_error", "unauthorized"}
            or "authcode" in lowered_code
            or (
                lowered_code.startswith("auth")
                and "invalidauthentication" not in lowered_code
            )
        )
        if is_login_failure:
            return (
                "dingtalk_dws_not_logged_in",
                f"钉钉本人身份发送失败：{_DWS_NOT_LOGGED_IN}（{text[:200]}）",
                False,
            )
        if err.get("retryable") is True:
            return ("dingtalk_dws_send", f"dws 本人身份发送失败: {text[:400]}", True)
        if server_code or reason:
            return ("dingtalk_dws_send", f"dws 本人身份发送失败: {text[:400]}", False)
        # The payload parsed as an object and reported neither a dead login nor
        # an error code: that is a SUCCESS doc (``auth status`` with
        # authenticated=true, or any receipt carrying its own messageId), so it
        # must NOT fall through to the substring heuristic below. That
        # heuristic keys on the word "authenticated", which every healthy
        # auth-status body contains — falling through reported a live session
        # as "not logged in".
        return ("dingtalk_dws_send", f"dws 本人身份发送失败: {text[:400]}", False)
    # Fallback: plain-text dws versions and errors we could not parse.
    lowered = text.lower()
    if "登录" in text or "login" in lowered or "authenticated" in lowered:
        return (
            "dingtalk_dws_not_logged_in",
            f"钉钉本人身份发送失败：{_DWS_NOT_LOGGED_IN}（{text[:200]}）",
            False,
        )
    return ("dingtalk_dws_send", f"dws 本人身份发送失败: {text[:400]}", False)


def _loads_or_none(raw_text: str) -> Any:
    """Parse JSON, tolerating a leading UTF-8 BOM; None when it cannot parse.

    Kept BOM-tolerant for the same reason as ``classify_dws_failure``: dws
    output relayed through a shell can carry one, and a BOM would otherwise
    turn a parseable body into "unparseable" and change the caller's verdict.
    """
    text = (raw_text or "").lstrip("\ufeff").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def parse_dws_receipt(raw_text: str) -> tuple[str, dict[str, Any]]:
    """Parse a dws JSON receipt into ``(platform_msg_id, raw_payload)``.

    dws pretty-prints its receipts, so ``splitlines()[-1]`` yields ``}`` and
    silently loses the id. Parse the whole blob first and fall back to
    scanning lines backwards. Both the send and the reply paths share this so
    the two cannot drift (the reply path used to lose pretty-printed ids).
    """
    text = (raw_text or "").strip()
    if not text:
        return "", {"raw": ""}
    payload: Any = None
    try:
        payload = json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                payload = candidate
                break
    if not isinstance(payload, dict):
        return "", {"raw": text}
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    inner = result.get("result") if isinstance(result.get("result"), dict) else {}
    receipt = payload.get("sendReceipt") if isinstance(payload.get("sendReceipt"), dict) else {}
    # A real send can hand back a delivery task id (openTaskId) instead of a
    # message id; both identify the send, so record whichever exists. The
    # reply path historically also read openMessageId, which is kept (the
    # union of both chains, so one function serves both callers).
    platform_id = str(
        payload.get("messageId")
        or payload.get("openMessageId")
        or result.get("messageId")
        or result.get("openMessageId")
        or inner.get("messageId")
        or receipt.get("openTaskId")
        or inner.get("openTaskId")
        or ""
    )
    return platform_id, payload


class DingTalkAdapter(PlatformAdapter):
    platform = "dingtalk"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._token = ""
        self._expires = 0.0
        self._legacy_token = ""
        self._legacy_expires = 0.0
        # dws login pre-check cache, keyed by profile: the adapter is a
        # per-platform singleton (registry.py), so a single ``_dws_auth_ok``
        # let one user's dead session poison another's healthy one. A failed
        # pre-check is never cached as "ok" (see _ensure_dws_auth).
        self._dws_auth_ok: dict[str, bool] = {}
        self._dws_auth_checked_at: dict[str, float] = {}
        # Wall-clock twin of ``_dws_auth_checked_at``. ``time.monotonic()`` is
        # the right clock for the 60s decision but is meaningless to a caller
        # (it has no epoch), so the health endpoint reports this one instead.
        # Kept in sync inside ``_ensure_dws_auth``; never used for the cache
        # decision itself.
        self._dws_auth_wall_at: dict[str, datetime] = {}
        # (profile, userId) -> openDingTalkId. The key must include the
        # profile: openDingTalkId is a paired encoding that is only valid from
        # the querying account's point of view and cannot be shared across
        # users.
        self._open_id_cache: dict[tuple[str, str], str] = {}

    def _auth_state(self, profile: str) -> tuple[bool, float, datetime | None]:
        return (
            self._dws_auth_ok.get(profile, False),
            self._dws_auth_checked_at.get(profile, 0.0),
            self._dws_auth_wall_at.get(profile),
        )

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._expires:
            return self._token
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/v1.0/oauth2/accessToken",
                json={"appKey": self.settings.dingtalk_client_id, "appSecret": self.settings.dingtalk_client_secret},
            )
        data = self._json(resp)
        if "accessToken" not in data:
            raise PlatformError(f"钉钉 token 获取失败: {data}", code="dingtalk_token")
        self._token = data["accessToken"]
        self._expires = time.monotonic() + max(int(data.get("expireIn", 7200)) - 300, 60)
        return self._token

    async def _headers(self) -> dict[str, str]:
        return {
            "x-acs-dingtalk-access-token": await self._access_token(),
            "Content-Type": "application/json",
        }

    async def _legacy_access_token(self) -> str:
        """Old media/upload endpoint still uses the oapi access_token."""
        if self._legacy_token and time.monotonic() < self._legacy_expires:
            return self._legacy_token
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(
                "https://oapi.dingtalk.com/gettoken",
                params={
                    "appkey": self.settings.dingtalk_client_id,
                    "appsecret": self.settings.dingtalk_client_secret,
                },
            )
        data = self._json(resp)
        if not data.get("access_token"):
            raise PlatformError(f"钉钉 legacy token 获取失败: {data.get('errmsg')}", code="dingtalk_legacy_token")
        self._legacy_token = data["access_token"]
        self._legacy_expires = time.monotonic() + max(int(data.get("expires_in", 7200)) - 300, 60)
        return self._legacy_token

    @staticmethod
    def _json(resp: httpx.Response) -> dict[str, Any]:
        try:
            return resp.json()
        except ValueError as exc:
            raise PlatformError(f"钉钉返回非 JSON ({resp.status_code})", code="dingtalk_bad_response") from exc

    def _check(self, resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code >= 400:
            detail = resp.text[:300]
            raise PlatformError(
                f"钉钉接口失败 HTTP {resp.status_code}: {detail}",
                code=f"dingtalk_{resp.status_code}",
                retryable=resp.status_code >= 500,
            )
        return self._json(resp)

    @property
    def _robot_code(self) -> str:
        return self.settings.dingtalk_robot_code or self.settings.dingtalk_client_id

    async def send_text(
        self,
        account: AccountContext,
        to_platform_id: str,
        text: str,
        mentions: list[dict[str, str]] | None = None,
    ) -> SendResult:
        headers = await self._headers()
        if (
            mentions
            and (to_platform_id.startswith("cid") or to_platform_id.startswith("$"))
            and self.settings.dingtalk_dws_command
        ):
            # @-mentions need structured argv; the dws user path builds it.
            return await self.send_text_as_user(
                account, to_platform_id, text, mentions=mentions
            )
        if to_platform_id.startswith("cid") or to_platform_id.startswith("$"):
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(
                    f"{BASE}/v1.0/robot/groupMessages/send",
                    headers=headers,
                    json={
                        "robotCode": self._robot_code,
                        "openConversationId": to_platform_id,
                        "msgKey": "sampleText",
                        "msgParam": json.dumps({"content": text}, ensure_ascii=False),
                    },
                )
            data = self._check(resp)
            return SendResult(platform_msg_id=data.get("processQueryKey", ""), raw={**data, "channel": "dingtalk_bot"})
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/v1.0/robot/oToMessages/batchSend",
                headers=headers,
                json={
                    "robotCode": self._robot_code,
                    "userIds": [to_platform_id],
                    "msgKey": "sampleText",
                    "msgParam": json.dumps({"content": text}, ensure_ascii=False),
                },
            )
        data = self._check(resp)
        return SendResult(platform_msg_id=data.get("processQueryKey", ""), raw={**data, "channel": "dingtalk_bot"})

    async def _ensure_dws_auth(self, user_id: str) -> str:
        """Fail fast with an actionable message when the dws login is dead.

        Returns the resolved full profile so the caller builds its own argv
        with the very same value.

        Constraints (deliberate, see the hardening contract):
        * the result is cached for 60s per profile — a live session must not
          pay one extra subprocess per send;
        * this check is **best effort** for a check that cannot reach a verdict
          (missing binary, timeout, non-JSON, payload not an object): those are
          logged and the send proceeds, so a broken pre-check never becomes a
          new way for sends to fail.

        A non-zero exit is *not* automatically "the check is broken": dws exits
        non-zero when its profile is damaged, and ``_dws_send`` classifies that
        same stderr, so a real dead login can arrive that way. The ``raise``
        deliberately lives OUTSIDE the try block — an ``except Exception`` here
        would otherwise swallow our own PlatformError and let the send through.

        ``auth status`` writes its structured verdict to **stdout**; stderr is
        where unrelated noise lands (update notices, warnings). Reading only
        stderr first meant any stderr output masked a dead login that stdout
        had already reported, so both channels are now classified.
        """
        # Stage 1 — profile resolution. A userId that is not in ``profile list``
        # rejects here and must NOT fall through to ``auth status``: probing
        # without a profile would answer for ``currentProfile``, i.e. somebody
        # else. The error text is deliberately different from the second gate's.
        profile = await resolve_dws_profile(self.settings, user_id)
        ok, checked_at, _wall = self._auth_state(profile)
        now = time.monotonic()
        if ok and (now - checked_at) < 60:
            return profile
        command = self.settings.dingtalk_dws_command
        if not command:
            return profile
        env = dws_env(self.settings)
        payload: Any = None
        returncode = 0
        out_text = ""
        stderr_text = ""
        try:
            proc = await asyncio.create_subprocess_exec(
                command,
                "auth",
                "status",
                "--profile",
                profile,
                "--format",
                "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await communicate_or_kill(proc, timeout=10)
            returncode = proc.returncode
            out_text = stdout.decode("utf-8", "ignore").strip()
            stderr_text = stderr.decode("utf-8", "ignore").strip()
            payload = _loads_or_none(out_text)
        except Exception as exc:  # noqa: BLE001
            # The check itself could not run. Never fail the send for this.
            logger.warning("dws auth status pre-check failed (%s); proceeding", exc)
            return profile
        # One decision point, one source of truth: ``classify_dws_failure``
        # already treats the document's own ``authenticated``/``token_valid``
        # flags as authoritative, so judging here again with a second copy of
        # that logic would only create a redundant branch no test can
        # distinguish. Both channels are fed to it because ``auth status``
        # writes its verdict to stdout while stderr is where unrelated noise
        # lands; reading only one of them let stderr noise mask a dead login
        # that stdout had already reported. Either channel reporting a dead
        # login is decisive.
        dead = (
            classify_dws_failure(out_text)[0] == "dingtalk_dws_not_logged_in"
            or classify_dws_failure(stderr_text)[0] == "dingtalk_dws_not_logged_in"
        )
        if dead:
            # Cache the negative verdict for 60s: a dead session stays dead for
            # a while, and re-probing on every send would add latency to
            # exactly the failure path the operator is retrying.
            self._dws_auth_ok[profile] = False
            self._dws_auth_checked_at[profile] = time.monotonic()
            self._dws_auth_wall_at[profile] = datetime.now(UTC)
            raise PlatformError(
                f"钉钉本人身份发送失败：{dws_login_hint(profile)}",
                code="dingtalk_dws_not_logged_in",
            )
        if not isinstance(payload, dict):
            # Unparseable body with a clean exit: no verdict, and do NOT cache
            # it as healthy — the next send should probe again.
            logger.warning("dws auth status returned a non-object; proceeding")
            return profile
        # Stage 2 — the second gate. A bare ``--profile <corpId>`` exits 0 and
        # reports another account's login state, so an exit code proves nothing:
        # the body must name the very user we resolved a profile for. A missing
        # corp_id/user_id fails closed. ``token_valid`` is deliberately NOT
        # required — this response carries ``refresh_token_valid`` only.
        reported_corp = str(payload.get("corp_id") or "")
        reported_user = str(payload.get("user_id") or "")
        expected_corp = profile.split(":", 1)[0]
        if reported_corp != expected_corp or reported_user != str(user_id):
            logger.warning(
                "dws auth status identity mismatch (profile=%s expected_user=%s "
                "reported_corp=%s reported_user=%s); refusing",
                profile,
                user_id,
                reported_corp,
                reported_user,
            )
            raise PlatformError(
                "auth status 返回的 user_id 与预期不符："
                f"预期 {expected_corp}:{user_id}，返回 "
                f"{reported_corp or '<缺失>'}:{reported_user or '<缺失>'}。"
                "该 profile 可能指向其他账号，已拒绝以本人身份发送。",
                code="dingtalk_dws_identity_mismatch",
            )
        if returncode != 0:
            # dws exited non-zero for a reason unrelated to the login; the send
            # path reports it with its own code, so pass through here.
            logger.warning(
                "dws auth status exited %s (no login verdict); proceeding",
                returncode,
            )
            return profile
        self._dws_auth_ok[profile] = True
        self._dws_auth_checked_at[profile] = time.monotonic()
        self._dws_auth_wall_at[profile] = datetime.now(UTC)
        return profile


    async def dws_auth_state(self, expected_user_id: str | None = None) -> dict[str, Any]:
        """Read-only view of the dws login verdict, for the health endpoint.

        Reuses ``_ensure_dws_auth`` so the 60s cache semantics are shared with
        the send path: a warm cache costs zero subprocesses, and this method
        never starts one of its own.  Because ``_ensure_dws_auth`` is written
        to be best-effort for sends, the mapping here is:

        * cache still valid      -> report the cached verdict, ``cached=True``
        * cache expired, logged in -> ``ok``
        * cache expired, dead login -> ``not_logged_in`` (``PlatformError`` code)
        * anything else            -> ``unknown`` / ``error``, never an exception

        ``expected_user_id`` is the current user's DingTalk userId, passed down
        by the health endpoint. It is what makes the second gate runnable here:
        without it there is nothing to resolve a profile from, and probing
        without a profile would report ``currentProfile`` — somebody else's
        state. That case answers ``unknown`` with the reason and writes NO
        cache: it depends on neither dws output nor time, and caching it would
        shadow a later real probe once the account is bound.

        Returns ``{"state", "detail", "checked_at", "cached", "age_seconds"}``.
        ``checked_at`` is a wall-clock ISO timestamp and stays fixed while the
        cache is warm, which is what makes the returned age meaningful.
        """
        now = time.monotonic()
        wall_now = datetime.now(UTC)

        def _payload(
            state: str,
            detail: str,
            *,
            cached: bool,
            profile: str | None = None,
        ) -> dict[str, Any]:
            checked = self._dws_auth_wall_at.get(profile) if profile else None
            # ``_ensure_dws_auth`` stamps the wall clock *after* this method
            # captured ``wall_now``, so the difference would come out as -1 for
            # a probe that just ran. Clamp: "0 seconds ago" is the truth, and a
            # negative age would look like a clock bug in the health strip.
            age = max(int((wall_now - checked).total_seconds()), 0) if checked else None
            return {
                "state": state,
                "detail": detail,
                "checked_at": checked.isoformat().replace("+00:00", "Z") if checked else None,
                "cached": cached,
                "age_seconds": age,
            }

        if not self.settings.dingtalk_dws_command:
            return _payload(
                "unknown", "未配置 DINGTALK_DWS_COMMAND，无法检查 dws 登录态。", cached=False
            )

        if not str(expected_user_id or "").strip():
            # No bound DingTalk account: there is no identity to check. Answer
            # honestly instead of failing the strip forever, and never cache.
            return _payload(
                "unknown",
                "当前账号未绑定钉钉身份，无法判断 dws 登录态。",
                cached=False,
            )

        try:
            profile = await resolve_dws_profile(self.settings, str(expected_user_id))
        except PlatformError as exc:
            return _payload("unknown", exc.message, cached=False)

        ok, checked_at, _wall = self._auth_state(profile)
        if ok and (now - checked_at) < 60:
            return _payload("ok", "dws 登录态正常（命中 60 秒缓存）", cached=True, profile=profile)

        state_was_known = bool(checked_at)
        if state_was_known and not ok and (now - checked_at) < 60:
            return _payload(
                "not_logged_in", dws_login_hint(profile), cached=True, profile=profile
            )

        try:
            await self._ensure_dws_auth(str(expected_user_id))
        except PlatformError as exc:
            if exc.code == "dingtalk_dws_not_logged_in":
                return _payload("not_logged_in", exc.message, cached=False, profile=profile)
            return _payload("error", exc.message, cached=False, profile=profile)
        except Exception as exc:  # noqa: BLE001 - a probe must never break the caller
            return _payload("unknown", f"dws 登录态探测失败：{exc}"[:200], cached=False)

        if self._dws_auth_ok.get(profile, False):
            return _payload("ok", "dws 登录态正常", cached=False, profile=profile)
        # ``_ensure_dws_auth`` deliberately returns quietly when the check could
        # not reach a verdict (missing binary, timeout, non-JSON, non-zero exit
        # without a login conclusion). We cannot claim "ok" here.
        return _payload(
            "unknown",
            "dws 登录态未知：预检未能得出结论（CLI 缺失、超时或输出无法解析）。",
            cached=False,
        )


    async def _dws_send(
        self,
        extra_args: list[str],
        *,
        user_id: str,
        cwd: str | None = None,
        timeout: float = 45,
    ) -> SendResult:
        """Run ``dws chat +messages-send --identity user`` and parse the receipt.

        One implementation for every user-identity send (group text, direct
        text, file, @-mention) so error handling and receipt parsing cannot
        drift between them. ``cwd`` is needed for file sends: dws only accepts
        a workspace-relative path in ``--file``. ``timeout`` is per-call:
        dws itself reserves a 5-minute floor for direct file uploads, so a
        45s kill would report a failure for a send that already succeeded.

        ``--ai-tag=false`` is mandatory: dws defaults it to true, which puts a
        "通过AI发送" badge on the recipient's side. Relay sends as the signed-in
        operator, so that badge would misreport who the message came from.
        Verified by dry-run: without the flag the payload carries
        ``clawType: "openClaw"``; with it the field is absent.
        """
        command = self.settings.dingtalk_dws_command
        if not command:
            raise CapabilityError(
                "钉钉本人身份发送需要配置 DINGTALK_DWS_COMMAND（dws CLI 路径）"
            )
        profile = await self._ensure_dws_auth(user_id)
        args = [
            command,
            "chat",
            "+messages-send",
            "--profile",
            profile,
            *extra_args,
            "--ai-tag=false",
            "--format",
            "json",
            "--yes",
        ]
        env = dws_env(self.settings)
        proc_kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": env,
        }
        if cwd:
            proc_kwargs["cwd"] = cwd
        try:
            proc = await asyncio.create_subprocess_exec(*args, **proc_kwargs)
            stdout, stderr = await communicate_or_kill(proc, timeout=timeout)
        except FileNotFoundError as exc:
            raise CapabilityError(f"找不到 dws 命令：{command}") from exc
        except asyncio.TimeoutError as exc:
            raise PlatformError(
                f"钉钉本人身份发送超时（{timeout:g}s）",
                code="dingtalk_dws_timeout",
                retryable=True,
            ) from exc
        if proc.returncode != 0:
            detail = (
                stderr.decode("utf-8", "ignore").strip()
                or stdout.decode("utf-8", "ignore").strip()
            )
            code, message, retryable = classify_dws_failure(detail)
            if code == "dingtalk_dws_not_logged_in":
                message = f"钉钉本人身份发送失败：{dws_login_hint(profile)}（{detail[:200]}）"
            raise PlatformError(message, code=code, retryable=retryable)
        raw_text = stdout.decode("utf-8", "ignore").strip()
        # dws prints pretty-printed JSON (multi-line); parsing only the last
        # line yields "}" and silently loses the receipt. parse_dws_receipt
        # parses the whole blob and is shared with the reply path.
        platform_id, payload = parse_dws_receipt(raw_text)
        # ``identity=user``: the message was sent as the signed-in operator via
        # the dws CLI. Tagged here so the UI can show 「本人身份」.
        payload["channel"] = "dingtalk_user"
        return SendResult(platform_msg_id=platform_id, raw=payload)

    @staticmethod
    def _user_target_args(to_platform_id: str) -> list[str]:
        """Map a conversation handle to the dws user-identity target flags."""
        target = str(to_platform_id or "")
        if target.startswith(("cid", "$")):
            return ["--group", target]
        return ["--open-dingtalk-id", target]

    async def _resolve_open_dingtalk_id(
        self,
        *,
        user_id: str,
        profile: str,
        keyword: str,
    ) -> str:
        """Resolve one userId to openDingTalkId through ``contact user search``.

        ``--query`` is the only flag the machine contract guarantees (schema
        lists ``query`` as the sole required parameter); ``--keyword`` /
        ``--name`` work today but are not promised. Rows are filtered by an
        exact ``userId`` match: taking the first row instead would send to
        whoever happens to share the keyword.
        """
        cache_key = (profile, user_id)
        cached = self._open_id_cache.get(cache_key)
        if cached:
            return cached
        payload = await self._dws_json(
            ["contact", "user", "search", "--query", keyword],
            profile=profile,
        )
        for row in payload.get("result") or []:
            if str(row.get("userId") or "") == user_id and row.get("openDingTalkId"):
                resolved = str(row["openDingTalkId"])
                self._open_id_cache[cache_key] = resolved
                return resolved
        raise PlatformError(
            f"通讯录搜索结果中没有精确匹配的 userId（userId={user_id}，关键词={keyword!r}），"
            "无法解析 openDingTalkId，拒绝按其他结果发送。",
            code="dingtalk_open_id_not_found",
        )

    async def _resolve_mention_open_ids(
        self,
        mentions: list[dict[str, str]],
        *,
        profile: str,
    ) -> tuple[list[str], dict[str, str]]:
        """Turn @-mentions into openDingTalkIds.

        ``mention["id"]`` is always a DingTalk userId — the only producer is
        ``conversation_members`` (api/conversations.py), which hands out
        ``platform_accounts.platform_user_id``. There is no source to judge, so
        the old ``not candidate.isdigit()`` shape guess is gone: a real local
        userId ``000000000001-700000001`` contains ``-`` and used to be passed
        straight into ``--at-open-dingtalk-ids`` as if it were an openId.

        ``mention["keyword"]`` is injected by ``send.py`` from
        ``platform_accounts.display_name``. ``mention["name"]`` is the
        front-end's label (``users.display_name``) and is used ONLY to rewrite
        the body text — it must never reach ``--query``, because two local
        users are both named 测试甲 and each binds a different real profile.

        A failure raises: silently dropping a mention would send a message the
        user believes notified somebody.
        """
        open_ids: list[str] = []
        mention_names: dict[str, str] = {}
        for item in mentions:
            candidate = str(item.get("id") or "").strip()
            name = str(item.get("name") or "").strip()
            if not candidate:
                raise PlatformError(
                    "提及缺少 userId，无法解析 openDingTalkId。",
                    code="dingtalk_mention_no_id",
                )
            keyword = pick_resolve_keyword(str(item.get("keyword") or ""))
            resolved = await self._resolve_open_dingtalk_id(
                user_id=candidate, profile=profile, keyword=keyword
            )
            open_ids.append(resolved)
            if name:
                mention_names[name] = resolved
        return open_ids, mention_names

    async def _direct_target_args(
        self,
        *,
        to_platform_id: str,
        source_raw: dict[str, Any] | None,
        profile: str,
        keyword: str | None,
    ) -> list[str]:
        """Build the target flags for a 1:1 send, resolving when required.

        The keyword is only consulted in the ``TARGET_NEEDS_RESOLVE`` branch.
        A mirror-sourced target already is an openDingTalkId and must be used
        as-is (contract I-3), so requiring a keyword there would reject a
        perfectly good send.
        """
        state = resolve_direct_target(to_platform_id, source_raw)
        if state == TARGET_REJECT:
            raise PlatformError(
                "无法确认钉钉私聊目标的 ID 类型（来源未知或缺失），拒绝发送以免冒充他人。"
                f"target={to_platform_id!r}",
                code="dingtalk_direct_target_unknown",
            )
        if state == TARGET_OPEN_DINGTALK_ID:
            return ["--open-dingtalk-id", str(to_platform_id)]
        resolved = await self._resolve_open_dingtalk_id(
            user_id=str(to_platform_id),
            profile=profile,
            keyword=pick_resolve_keyword(keyword),
        )
        return ["--open-dingtalk-id", resolved]


    async def send_text_as_user(
        self,
        account: AccountContext,
        to_platform_id: str,
        text: str,
        *,
        mentions: list[dict[str, str]] | None = None,
        idempotency_key: str | None = None,
        source_raw: dict[str, Any] | None = None,
        keyword: str | None = None,
    ) -> SendResult:
        """Send a group or 1:1 message as the signed-in DingTalk user.

        ``source_raw`` is the originating message's raw payload, used to tell
        which ID kind a 1:1 target carries. ``keyword`` is the search keyword
        for resolving a userId target; it must come from
        ``messages.sender_name`` or ``platform_accounts.display_name`` (never
        ``users.display_name``).
        """
        if not to_platform_id:
            raise CapabilityError("钉钉本人身份发送需要目标会话或用户 ID")
        user_id = str(account.platform_user_id or "").strip()
        if not user_id:
            raise CapabilityError("钉钉本人身份发送需要当前用户的钉钉 userId")
        profile = await self._ensure_dws_auth(user_id)
        wire_text = text
        at_ids: list[str] = []
        if mentions:
            at_ids, names = await self._resolve_mention_open_ids(mentions, profile=profile)
            # The front-end label only rewrites the visible body text; it is
            # never used as a search keyword.
            for name, open_id in names.items():
                wire_text = wire_text.replace(f"@{name}", f"<@{open_id}>")
        if str(to_platform_id).startswith(("cid", "$")):
            target_args = ["--group", str(to_platform_id)]
        else:
            target_args = await self._direct_target_args(
                to_platform_id=str(to_platform_id),
                source_raw=source_raw,
                profile=profile,
                keyword=keyword,
            )
        extra = ["--identity", "user", *target_args]
        extra += ["--text", wire_text]
        if at_ids:
            extra += ["--at-open-dingtalk-ids", ",".join(at_ids)]
        if idempotency_key:
            extra += ["--idempotency-key", idempotency_key]
        return await self._dws_send(extra, user_id=user_id)

    async def _dws_json(self, args: list[str], *, profile: str) -> dict[str, Any]:
        """Run a read-only dws query under one profile."""
        command = self.settings.dingtalk_dws_command
        env = dws_env(self.settings)
        proc = await asyncio.create_subprocess_exec(
            command,
            *args,
            "--profile",
            profile,
            "--format",
            "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await communicate_or_kill(proc, timeout=30)
        if proc.returncode != 0:
            raise PlatformError(
                f"DWS 查询失败: {stderr.decode('utf-8', 'ignore')[:300]}",
                code="dingtalk_dws_query",
            )
        try:
            return json.loads(stdout.decode("utf-8", "ignore").strip() or "{}")
        except ValueError as exc:
            raise PlatformError("DWS 返回非 JSON", code="dingtalk_dws_bad_json") from exc

    async def reply_text(
        self,
        account: AccountContext,
        message: MessageRef,
        text: str,
        *,
        keyword: str | None = None,
    ) -> SendResult:
        if message.chat_type == "group" and message.chat_id and message.sender_platform_id:
            return await self._reply_group_quote(message, text)
        return await self._reply_one_to_one(account, message, text, keyword=keyword)

    async def _reply_group_quote(self, message: MessageRef, text: str) -> SendResult:
        """Native DingTalk quote reply: group chats + Markdown only."""
        headers = await self._headers()
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/v1.0/robot/groupMessages/send",
                headers=headers,
                json={
                    "robotCode": self._robot_code,
                    "openConversationId": message.chat_id,
                    "msgKey": "sampleMarkdown",
                    "msgParam": json.dumps(
                        {"title": "任务回复", "text": text},
                        ensure_ascii=False,
                    ),
                    "referenceOpenMessageId": message.platform_msg_id,
                    "srcMsgSendOpenDingTalkId": message.sender_platform_id,
                },
            )
        data = self._check(resp)
        # Robot (app) identity groups the bot's own messages; tagged so the UI
        # never presents them as the operator's own words.
        return SendResult(platform_msg_id=data.get("processQueryKey", ""), raw={**data, "channel": "dingtalk_bot"})

    async def _reply_one_to_one(
        self,
        account: AccountContext,
        message: MessageRef,
        text: str,
        *,
        keyword: str | None = None,
    ) -> SendResult:
        """DingTalk bots have no native 1:1 quote parameter.

        The agreed product behaviour is to reply as the signed-in user through
        the official ``dws`` user CLI. When ``DINGTALK_USER_REPLY_ENABLED`` is
        off the quote *link* is dropped and the text still goes out under the
        operator's identity (``send_text_as_user``), with ``quote_fallback``
        recorded on the result and a warning logged, so the degradation is
        observable rather than silent. Sending must never fail merely because
        the optional quote feature is switched off.
        """
        if not self.settings.dingtalk_user_reply_enabled:
            target = message.sender_platform_id or message.chat_id
            if not target:
                raise PlatformError(
                    "钉钉单聊引用回复缺少源消息发送者 ID",
                    code="dingtalk_reply_peer_missing",
                )
            logger.warning(
                "DingTalk quote reply degraded to plain user send "
                "(DINGTALK_USER_REPLY_ENABLED=false), source message %s",
                message.platform_msg_id,
            )
            result = await self.send_text_as_user(
                account,
                target,
                text,
                source_raw=message.source_raw,
                keyword=keyword,
            )
            raw = dict(result.raw) if isinstance(result.raw, dict) else {}
            raw["quote_fallback"] = True
            raw.setdefault("chat_id", message.chat_id)
            return SendResult(platform_msg_id=result.platform_msg_id, raw=raw)
        command = self.settings.dingtalk_dws_command
        user_id = str(account.platform_user_id or "").strip()
        if not user_id:
            raise CapabilityError("钉钉本人身份回复需要当前用户的钉钉 userId")
        profile = await self._ensure_dws_auth(user_id)
        # ``--group`` is a group openConversationId; a 1:1 reply must address
        # the peer with ``--open-dingtalk-id`` and omit ``--group``. dws
        # rejects a mismatched explicit conversation ("显式会话必须匹配源消息").
        chat_handle = str(message.chat_id or "")
        target_args: list[str]
        if chat_handle.startswith(("cid", "$")):
            target_args = ["--group", chat_handle]
        else:
            peer = str(message.sender_platform_id or "")
            if not peer:
                raise PlatformError(
                    "钉钉单聊引用回复缺少源消息发送者 ID",
                    code="dingtalk_reply_peer_missing",
                )
            # This ``--open-dingtalk-id`` accepts openDingTalkId only, so it
            # follows the same source-based judgement as the send path. The
            # ``--ref-sender`` below is a DIFFERENT flag: its schema accepts
            # openDingTalkId **or** userId and is deliberately left untouched.
            target_args = await self._direct_target_args(
                to_platform_id=peer,
                source_raw=message.source_raw,
                profile=profile,
                keyword=keyword,
            )
        args = [
            command,
            "chat",
            "+messages-reply",
            "--profile",
            profile,
            *target_args,
            "--message-id",
            message.platform_msg_id,
            "--content",
            text,
            "--ref-sender",
            message.sender_platform_id or "",
            # Same reason as ``_dws_send``: dws defaults --ai-tag to true, which
            # would badge a reply as AI-sent even though it is the operator's.
            "--ai-tag=false",
            "--format",
            "json",
            "--yes",
        ]
        env = dws_env(self.settings)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await communicate_or_kill(proc, timeout=30)
        except FileNotFoundError as exc:
            raise CapabilityError(f"找不到 dws 命令：{command}") from exc
        except asyncio.TimeoutError as exc:
            raise PlatformError("dws 用户态回复超时", code="dingtalk_dws_timeout", retryable=True) from exc
        if proc.returncode != 0:
            detail = (
                stderr.decode("utf-8", "ignore").strip()
                or stdout.decode("utf-8", "ignore").strip()
            )
            # ``message`` is the MessageRef parameter of this method; unpacking
            # the classification into a local of the same name shadowed it.
            code, user_message, retryable = classify_dws_failure(detail)
            # A dead login stays "not logged in" so the UI can tell the
            # operator to re-auth; everything else keeps the reply-specific
            # code and wording.
            if code == "dingtalk_dws_not_logged_in":
                raise PlatformError(
                    f"钉钉本人身份回复失败：{dws_login_hint(profile)}（{detail[:200]}）",
                    code=code,
                    retryable=retryable,
                )
            raise PlatformError(
                user_message.replace("发送", "回复"),
                code="dingtalk_dws_reply",
                retryable=retryable,
            )
        raw_text = stdout.decode("utf-8", "ignore").strip()
        platform_id, payload = parse_dws_receipt(raw_text)
        payload["channel"] = "dingtalk_user"
        return SendResult(platform_msg_id=platform_id, raw=payload)

    async def _send_file_as_user(
        self,
        account: AccountContext,
        to_platform_id: str,
        file: OutboundFile,
        *,
        text: str | None = None,
        chat_id: str | None = None,
        source_raw: dict[str, Any] | None = None,
        keyword: str | None = None,
    ) -> SendResult:
        """Send a file under the operator's identity through dws.

        dws only accepts a workspace-relative ``--file`` path, so the payload is
        staged in a throwaway working directory and referenced by basename.
        """
        import tempfile

        user_id = str(account.platform_user_id or "").strip()
        if not user_id:
            raise CapabilityError("钉钉本人身份发送需要当前用户的钉钉 userId")
        target = chat_id if (chat_id and chat_id.startswith(("cid", "$"))) else to_platform_id
        if str(target).startswith(("cid", "$")):
            target_args = ["--group", str(target)]
        else:
            profile = await self._ensure_dws_auth(user_id)
            target_args = await self._direct_target_args(
                to_platform_id=str(target),
                source_raw=source_raw,
                profile=profile,
                keyword=keyword,
            )
        with tempfile.TemporaryDirectory(prefix="relay-dws-file-") as workdir:
            safe_name = os.path.basename(file.filename or "relay-file")
            staged = os.path.join(workdir, safe_name)
            with open(staged, "wb") as handle:
                handle.write(file.data)
            extra = ["--identity", "user", *target_args]
            extra += ["--file", safe_name, "--msg-type", "file"]
            # dws reserves a 5-minute floor for direct file uploads; killing the
            # CLI at 45s would report a failure for a send that already landed.
            result = await self._dws_send(extra, user_id=user_id, cwd=workdir, timeout=360)
        if text:
            # A caption rides as a separate user-identity text message, matching
            # how the Feishu path sends its caption.
            caption = await self.send_text_as_user(
                account, target, text, source_raw=source_raw, keyword=keyword
            )
            raw = dict(result.raw) if isinstance(result.raw, dict) else {}
            if caption.platform_msg_id:
                raw["caption_message_id"] = caption.platform_msg_id
                result = SendResult(platform_msg_id=result.platform_msg_id, raw=raw)
        return result

    async def send_file(
        self,
        account: AccountContext,
        to_platform_id: str,
        file: OutboundFile,
        text: str | None = None,
        *,
        chat_id: str | None = None,
        as_user: bool = False,
        source_raw: dict[str, Any] | None = None,
        keyword: str | None = None,
    ) -> SendResult:
        if not file.data:
            raise CapabilityError("不能发送空文件")
        if len(file.data) > MAX_FILE_BYTES:
            raise CapabilityError("钉钉单文件不能超过 20MB")
        if as_user:
            return await self._send_file_as_user(
                account,
                to_platform_id,
                file,
                text=text,
                chat_id=chat_id,
                source_raw=source_raw,
                keyword=keyword,
            )
        # The caption is a separate message; its id must travel back so the
        # mirror can tell Relay's own text from a new inbound message.
        # NOTE: the caption is still sent BEFORE the file here (order change is
        # the separate, deliberately out-of-scope item D-2).
        caption_id = ""
        if text:
            caption = await self.send_text(account, to_platform_id, text)
            caption_id = caption.platform_msg_id or ""
        token = await self._legacy_access_token()
        async with httpx.AsyncClient(timeout=120) as client:
            upload = await client.post(
                "https://oapi.dingtalk.com/media/upload",
                params={"access_token": token, "type": "file"},
                files={"media": (file.filename, file.data, file.mime_type or "application/octet-stream")},
            )
            upload_data = self._json(upload)
            media_id = upload_data.get("media_id")
            if upload.status_code >= 400 or not media_id:
                raise PlatformError(
                    f"钉钉文件上传失败: {upload_data.get('errmsg') or upload.status_code}",
                    code="dingtalk_file_upload",
                )
            headers = await self._headers()
            if to_platform_id.startswith("cid") or to_platform_id.startswith("$"):
                resp = await client.post(
                    f"{BASE}/v1.0/robot/groupMessages/send",
                    headers=headers,
                    json={
                        "robotCode": self._robot_code,
                        "openConversationId": to_platform_id,
                        "msgKey": "sampleFile",
                        "msgParam": json.dumps(
                            {
                                "mediaId": media_id,
                                "fileName": file.filename,
                                "fileType": file.mime_type,
                            },
                            ensure_ascii=False,
                        ),
                    },
                )
            else:
                resp = await client.post(
                    f"{BASE}/v1.0/robot/oToMessages/batchSend",
                    headers=headers,
                    json={
                        "robotCode": self._robot_code,
                        "userIds": [to_platform_id],
                        "msgKey": "sampleFile",
                        "msgParam": json.dumps(
                            {
                                "mediaId": media_id,
                                "fileName": file.filename,
                                "fileType": file.mime_type,
                            },
                            ensure_ascii=False,
                        ),
                    },
                )
        data = self._check(resp)
        raw: dict[str, Any] = dict(data) if isinstance(data, dict) else {"data": data}
        raw["channel"] = "dingtalk_bot"
        if caption_id:
            raw["caption_message_id"] = caption_id
        return SendResult(platform_msg_id=data.get("processQueryKey", ""), raw=raw)

    async def create_task(
        self, account: AccountContext, draft: TaskDraft, assignee: AccountContext | None = None
    ) -> PlatformTaskRef:
        if not account.union_id:
            raise PlatformError("钉钉待办需要 unionId，请先完成钉钉登录或补充人员映射", code="dingtalk_union_missing")
        headers = await self._headers()
        executor = assignee.union_id if assignee and assignee.union_id else account.union_id
        body: dict[str, Any] = {
            "subject": draft.title[:1024],
            "description": (draft.description or "")[:4096],
            "executorIds": [executor],
            "sourceId": draft.unified_id,
            "bizTag": "relay",
        }
        if draft.due_at:
            body["dueTime"] = int(draft.due_at.timestamp() * 1000)
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{BASE}/v1.0/todo/users/{account.union_id}/tasks",
                headers=headers,
                json=body,
            )
        data = self._check(resp)
        task_id = str(data.get("id") or data.get("taskId") or "")
        if not task_id:
            raise PlatformError(f"钉钉待办创建未返回 ID: {data}", code="dingtalk_todo_no_id")
        return PlatformTaskRef(platform_task_id=task_id, platform_status="open", meta={"raw": data})

    async def update_task_status(self, account: AccountContext, link: Any, status: str, token: str) -> None:
        if not account.union_id:
            raise PlatformError("钉钉待办需要 unionId", code="dingtalk_union_missing")
        headers = await self._headers()
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.put(
                f"{BASE}/v1.0/todo/users/{account.union_id}/tasks/{link.platform_task_id}",
                params={"operatorId": account.union_id},
                headers=headers,
                json={"done": status == "done"},
            )
        self._check(resp)

    async def fetch_task(self, account: AccountContext, link: Any) -> PlatformTaskState:
        if not account.union_id:
            raise PlatformError("钉钉待办需要 unionId", code="dingtalk_union_missing")
        headers = await self._headers()
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(
                f"{BASE}/v1.0/todo/users/{account.union_id}/tasks/{link.platform_task_id}",
                headers=headers,
            )
        data = self._check(resp)
        done = bool(data.get("done"))
        stage = data.get("statusStage")
        status = "done" if done else ("in_progress" if stage in (1, "1") else "open")
        return PlatformTaskState(
            status=status,
            raw_status=str(stage if stage is not None else done),
            updated_at=None,
            title=data.get("subject"),
        )

    async def download_file(self, account: AccountContext, file: Any) -> bytes:
        download_code = file.platform_file_key if hasattr(file, "platform_file_key") else file.get("platform_file_key")
        if not download_code:
            raise PlatformError("钉钉文件缺少 downloadCode", code="dingtalk_file_ref")
        data, _ = await self.download_media(account, download_code)
        return data

    async def list_directory_users(self, account: AccountContext) -> list[dict[str, Any]]:
        """List the full DingTalk directory (requires department scopes)."""
        token = await self._legacy_access_token()
        users: dict[str, dict[str, Any]] = {}
        async with httpx.AsyncClient(timeout=30) as client:
            async def list_departments(dept_id: int) -> list[int]:
                resp = await client.post(
                    "https://oapi.dingtalk.com/topapi/v2/department/listsub",
                    params={"access_token": token},
                    json={"dept_id": dept_id, "language": "zh_CN"},
                )
                data = self._json(resp)
                if data.get("errcode", 0) != 0:
                    raise PlatformError(
                        f"钉钉部门查询失败: {data.get('errmsg') or data.get('sub_msg')}",
                        code="dingtalk_department_scope",
                    )
                return [
                    int(item.get("dept_id"))
                    for item in data.get("result") or []
                    if item.get("dept_id") is not None
                ]

            async def collect(dept_id: int) -> None:
                cursor = 0
                while True:
                    resp = await client.post(
                        "https://oapi.dingtalk.com/topapi/v2/user/list",
                        params={"access_token": token},
                        json={
                            "dept_id": dept_id,
                            "cursor": cursor,
                            "size": 100,
                            "language": "zh_CN",
                        },
                    )
                    data = self._json(resp)
                    if data.get("errcode", 0) != 0:
                        raise PlatformError(
                            f"钉钉成员查询失败: {data.get('errmsg') or data.get('sub_msg')}",
                            code="dingtalk_member_scope",
                        )
                    result = data.get("result") or {}
                    for item in result.get("list") or []:
                        user_id = str(item.get("userid") or item.get("user_id") or "")
                        if user_id:
                            users[user_id] = {
                                "open_id": user_id,
                                "name": item.get("name") or "钉钉联系人",
                                "union_id": item.get("unionid"),
                                "email": item.get("email") or item.get("org_email"),
                                "title": item.get("title") or "",
                            }
                    if not result.get("has_more"):
                        break
                    cursor = int(result.get("next_cursor") or 0)

            root_id = 1
            await collect(root_id)
            for child in await list_departments(root_id):
                await collect(child)
                for grandchild in await list_departments(child):
                    await collect(grandchild)

            # Enrich email/title/position. This field permission is separate in
            # some tenants; keep the basic list usable when it is not granted.
            for user_id, item in list(users.items())[:200]:
                try:
                    resp = await client.post(
                        "https://oapi.dingtalk.com/topapi/v2/user/get",
                        params={"access_token": token},
                        json={"userid": user_id, "language": "zh_CN"},
                    )
                    data = self._json(resp)
                    detail = data.get("result") or {}
                    if data.get("errcode", 0) != 0 or not isinstance(detail, dict):
                        continue
                    email = detail.get("email") or detail.get("org_email")
                    if email:
                        item["email"] = email
                    title = detail.get("title") or detail.get("position")
                    if title:
                        item["title"] = title
                except Exception:  # noqa: BLE001
                    continue
        return list(users.values())

    async def download_media(
        self, account: AccountContext, download_code: str
    ) -> tuple[bytes, str]:
        headers = await self._headers()
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{BASE}/v1.0/robot/messageFiles/download",
                headers=headers,
                json={"downloadCode": download_code, "robotCode": self._robot_code},
            )
            data = self._check(resp)
            url = data.get("downloadUrl")
            if not url:
                raise PlatformError("钉钉文件下载未返回 downloadUrl", code="dingtalk_file_url")
            file_resp = await client.get(url, timeout=60)
        if file_resp.status_code >= 400:
            raise PlatformError(f"钉钉文件下载 HTTP {file_resp.status_code}", code="dingtalk_file_download")
        mime = (file_resp.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
        content = file_resp.content
        if mime in {"application/octet-stream", "binary/octet-stream"}:
            if content.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif content.startswith((b"GIF87a", b"GIF89a")):
                mime = "image/gif"
            elif content.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
                mime = "image/webp"
        return content, mime
