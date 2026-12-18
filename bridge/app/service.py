"""Contract layer: driver facts in, frozen wire models out.

Everything Relay depends on lives here and is driver-agnostic:

* stable ``sc:`` ``msg_id`` allocation (SQLite registry, offloaded to a thread),
* send-receipt consistency/idempotency keyed by ``(driver, client_msg_id, kind)``,
* pagination/limit clamping and RFC3339 formatting,
* defensive normalisation of driver values into the frozen enumerations,
* one error vocabulary (``BridgeError``) with operation-aware mapping,
* bounded driver calls (read 10s / write 30s, env-configurable),
* one shared **SQLite-busy** allowance per request for registry work (R2/F1),
* shared-charset validation of driver-returned identifiers (R1/F4),
* a pending→sent/failed/unknown/retryable send journal (R7/F2/F3),
* streamed download size enforcement with empty-chunk and total-time guards
  (R8/F7),
* safe resource filenames / MIME types and download size limits.
"""
from __future__ import annotations

import asyncio
import functools
import hmac
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import (
    Any,
    AsyncGenerator,
    Awaitable,
    Callable,
    Literal,
    Mapping,
    TypeVar,
)
from urllib.parse import quote

from .config import Settings
from .drivers.base import (
    Driver,
    DriverMessage,
    DriverResource,
    DriverResourceStream,
)
from .errors import BridgeError
from .identifiers import ID_CHARSET, ID_RE
from .models import (
    AGENT_STATES,
    CHAT_TYPES,
    CONTACT_KINDS,
    CONTACTS_MODES,
    HISTORY_BACKFILL,
    MESSAGE_TYPES,
    PROFILES,
    RESOURCE_KINDS,
    TS_PRECISIONS,
    CapabilitiesResponse,
    ContactItem,
    ContactsResponse,
    ConversationItem,
    ConversationsResponse,
    HealthResponse,
    MemberItem,
    MembersResponse,
    MessageResponse,
    MessagesResponse,
    ResourceRef,
    SelfResponse,
    SendFileResponse,
    SendRequest,
    SendResponse,
)
from .registry import (
    RECEIPT_FAILED,
    RECEIPT_PENDING,
    RECEIPT_RETENTION_DAYS,
    RECEIPT_RETRYABLE,
    RECEIPT_UNKNOWN,
    SqliteRegistry,
    is_safe_msg_id,
    registry_request_budget,
)
from .timefmt import now_utc, parse_rfc3339, to_rfc3339

logger = logging.getLogger("bridge")
T = TypeVar("T")

MAX_MESSAGES_LIMIT = 50
MAX_CONVERSATIONS_LIMIT = 50
MAX_CONTACTS_LIMIT = 200
MAX_CHAT_ID_LEN = 180
MAX_SENDER_ID_LEN = 160
MAX_RESOURCE_ID_LEN = 180
#: Extra bytes allowed for multipart boundaries/headers when pre-checking
#: ``Content-Length``. A body larger than file cap + this margin is rejected
#: with 413 before the router reads it; bodies that lie about their length are
#: still counted while read (F5).
MULTIPART_OVERHEAD_BYTES = 64 * 1024
#: Fixed phrase for every "driver may have delivered the message but the bridge
#: could not finish bookkeeping" answer (F2). Pending/failed/unknown messages
#: must tell the operator to check the client first, never to just retry.
UNKNOWN_SEND_MESSAGE = (
    "消息可能已送达，请先到客户端核对后再决定是否重发"
)
#: Frozen contract 1.3 has no dedicated driver-defect code, so identity
#: violations on the write path carry this fixed prefix in the (non-retryable,
#: 502 ``send_failed``) message. Ops/Relay can recognise it without a contract
#: change (F10).
DRIVER_CONTRACT_MARKER = "[driver_contract_violation] "
#: Consecutive empty chunks from a resource stream mean "no progress". A real
#: socket read may transiently return empty, so tolerate a few and then fail
#: instead of looping forever (F7).
RESOURCE_MAX_EMPTY_CHUNKS = 8
#: Whole-stream wall clock = per-chunk read timeout × this factor (F7). With the
#: default 10s read timeout a 20 MiB download must finish within 30s.
RESOURCE_DRAIN_TIMEOUT_MULTIPLIER = 3.0
#: How often expired receipts are swept while the sidecar is running (F9).
RECEIPT_PURGE_INTERVAL_SECONDS = 6 * 60 * 60

_MIME_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")
_UNSAFE_FILENAME_CHARS = set('";,\r\n\t\\/')

SendKind = Literal["text", "file"]


# ------------------------------------------------------- registry request budget


def _registry_read_endpoint(
    func: Callable[..., Awaitable[T]],
) -> Callable[..., Awaitable[T]]:
    """Give a read endpoint one shared registry busy-retry budget (R2)."""

    @functools.wraps(func)
    async def wrapper(self: "BridgeService", *args: Any, **kwargs: Any) -> T:
        with registry_request_budget(mode="read"):
            return await func(self, *args, **kwargs)

    return wrapper


def _registry_write_endpoint(
    func: Callable[..., Awaitable[T]],
) -> Callable[..., Awaitable[T]]:
    """Give a write endpoint one shared registry busy-retry budget (R2)."""

    @functools.wraps(func)
    async def wrapper(self: "BridgeService", *args: Any, **kwargs: Any) -> T:
        with registry_request_budget(mode="write"):
            return await func(self, *args, **kwargs)

    return wrapper


# --------------------------------------------------------------------- errors


async def call_driver(
    operation: str,
    func: Callable[[], Awaitable[T]],
    *,
    timeout: float | None = None,
    mode: Literal["read", "write"] = "read",
) -> T:
    """Await one driver call and map every outcome into the contract envelope.

    Mapping is operation-aware:

    * reads keep the transport semantics (``connection``/timeout →
      ``client_not_running`` 503 retryable, unexpected → ``internal_error`` 500);
    * writes map timeout/``OSError``/unexpected failures to ``send_failed``
      (502, non-retryable) so Relay marks the message failed instead of
      retrying an operation that may already have reached the client;
    * a ``BridgeError`` raised by the driver is always passed through untouched
      (drivers may report ``rate_limited`` with ``Retry-After``).
    """
    try:
        coroutine = func()
        if timeout is not None:
            return await asyncio.wait_for(coroutine, timeout=timeout)
        return await coroutine
    except BridgeError:
        raise
    except asyncio.CancelledError:
        raise
    except (TimeoutError, asyncio.TimeoutError) as exc:
        if mode == "write":
            raise BridgeError.send_failed(
                f"driver 写入超时（{operation}）"
            ) from exc
        raise BridgeError.client_not_running(
            f"driver 读超时（{operation}）"
        ) from exc
    except NotImplementedError as exc:
        logger.warning("driver does not implement %s", operation)
        raise BridgeError.capability_unsupported(
            f"当前 driver 不支持 {operation}"
        ) from exc
    except (ConnectionError, OSError) as exc:
        if mode == "write":
            raise BridgeError.send_failed(
                f"driver 发送失败（{operation}）"
            ) from exc
        logger.warning("driver unavailable during %s: %r", operation, exc)
        raise BridgeError.client_not_running(
            f"driver 不可达（{operation}）"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - the envelope is the boundary
        if mode == "write":
            logger.error("driver write failed during %s", operation, exc_info=exc)
            raise BridgeError.send_failed(
                f"driver 发送失败（{operation}，详情见通道机日志）"
            ) from exc
        logger.error("driver failed during %s", operation, exc_info=exc)
        raise BridgeError.internal_error(
            f"driver 处理 {operation} 失败（详情见通道机日志）"
        ) from exc


# ------------------------------------------------------------------ sanitisers


def sanitize_filename(value: str | None) -> str:
    """Reduce a driver-provided name to a safe basename for Content-Disposition.

    Never lets a path separator, quote, CR/LF or control byte reach the header.
    """
    raw = (value or "").strip().replace("\\", "/")
    base = raw.rsplit("/", 1)[-1]
    cleaned = "".join(
        ch for ch in base if ch.isprintable() and ch not in _UNSAFE_FILENAME_CHARS
    ).strip()
    cleaned = cleaned.strip(".")
    if not cleaned:
        return "download.bin"
    return cleaned[:MAX_CHAT_ID_LEN]


def content_disposition(filename: str) -> str:
    """``attachment`` header with an RFC5987 ``filename*`` value plus ASCII fallback."""
    safe = sanitize_filename(filename)
    encoded = quote(safe, safe="")
    fallback = "".join(
        ch if ch.isascii() and ch.isprintable() and ch not in '";,\\' else "_"
        for ch in safe
    ).strip()
    fallback = fallback or "download.bin"
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{encoded}'


def sanitize_mime(value: str | None) -> str:
    candidate = (value or "").split(";")[0].strip()
    return candidate if _MIME_RE.match(candidate) else "application/octet-stream"


def validate_path_component(value: str, *, field_name: str) -> str:
    """Validate an **incoming** identifier against the shared charset (F4).

    ``chat_id`` / ``userid`` / ``msg_id`` / ``resource_id`` are opaque client
    keys. The accepted character set comes from :mod:`bridge.app.identifiers`
    and is the same set the outbound driver validator and the probe use, so an
    id can no longer be "accepted inbound but rejected outbound". ``/``, ``\\``,
    whitespace, control bytes, NUL and ``..`` remain rejected.
    """
    text = str(value or "")
    if not text:
        raise BridgeError.bad_request(f"{field_name} 不能为空")
    if len(text) > MAX_CHAT_ID_LEN:
        raise BridgeError.bad_request(f"{field_name} 超长（>{MAX_CHAT_ID_LEN}）")
    if ".." in text:
        raise BridgeError.bad_request(f"{field_name} 含非法路径片段")
    if ID_RE.fullmatch(text) is None:
        raise BridgeError.bad_request(
            f"{field_name} 含非法字符（仅允许 [{ID_CHARSET}]，不允许空白/"
            "控制字符/路径分隔符）"
        )
    return text


def driver_id_problem(value: Any, *, max_length: int) -> str | None:
    """Why a driver-returned id cannot be addressed by Relay, or ``None``.

    Driver output is handled by *skipping the single bad row/resource* with a
    warning (F4): after the charset expansion only genuinely hostile ids (path
    separators, NUL, whitespace, control bytes) are rejected, and one bad id
    must not fail an entire 50-item poll page. A skipped id is never registered,
    so it can never leave behind a download URL that 404s forever.
    """
    text = str(value or "")
    if not text:
        return "为空"
    if len(text) > max_length:
        return f"超长（{len(text)}>{max_length}）"
    if ".." in text:
        return "含 `..` 路径片段"
    if ID_RE.fullmatch(text) is None:
        return f"含 [{ID_CHARSET}] 之外的字符（路径分隔符/空白/控制字符等）"
    return None


def receipt_error_payload(error: BridgeError) -> dict[str, Any]:
    """Serialise a send error for the receipt journal so it can be replayed (R7)."""
    payload: dict[str, Any] = {
        "code": error.code,
        "message": error.message,
        "status_code": error.status_code,
        "retryable": bool(error.retryable),
    }
    if error.retry_after is not None:
        payload["retry_after"] = int(error.retry_after)
    return payload


def bridge_error_from_receipt(
    error: Mapping[str, Any],
    *,
    message: str | None = None,
    retryable: bool | None = None,
) -> BridgeError:
    """Rebuild an error stored in a receipt, optionally relabelling it.

    A replayed receipt is always terminal from the caller's point of view, so
    ``retryable`` is normally forced to ``False`` (F3) — letting Relay follow a
    stale ``Retry-After`` would livelock on the same ``client_msg_id``.
    """
    code = str(error.get("code") or "send_failed")
    resolved_message = message or str(
        error.get("message") or "上一次发送失败（回执 failed）"
    )
    try:
        status_code = int(error.get("status_code") or 502)
    except (TypeError, ValueError):
        status_code = 502
    retry_after = error.get("retry_after")
    try:
        parsed_retry_after = int(retry_after) if retry_after is not None else None
    except (TypeError, ValueError):
        parsed_retry_after = None
    effective_retryable = (
        bool(error.get("retryable")) if retryable is None else retryable
    )
    return BridgeError(
        code,
        resolved_message,
        status_code,
        effective_retryable,
        retry_after=parsed_retry_after if effective_retryable else None,
    )


def upload_content_length_limit(settings: Settings) -> int:
    return settings.max_file_bytes + MULTIPART_OVERHEAD_BYTES


def _normalize_choice(value: Any, allowed: tuple[str, ...], fallback: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else fallback


def _as_bool(value: Any) -> bool:
    return bool(value)


def _as_int(value: Any, *, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True, slots=True)
class ResourcePayload:
    data: bytes
    mime: str
    filename: str


# -------------------------------------------------------------------- service


class BridgeService:
    """Driver-agnostic implementation of the ten frozen endpoints."""

    def __init__(
        self,
        *,
        settings: Settings,
        driver: Driver,
        registry: SqliteRegistry,
    ) -> None:
        self._settings = settings
        self._driver = driver
        self._registry = registry
        self._send_lock = asyncio.Lock()
        self._housekeeping_task: asyncio.Task[None] | None = None

    @property
    def driver(self) -> Driver:
        return self._driver

    @property
    def driver_name(self) -> str:
        name = str(getattr(self._driver, "name", "") or "").strip()
        return name or type(self._driver).__name__.lower()

    # ------------------------------------------------------------------ setup
    async def startup(self) -> None:
        """Start-up purge + periodic receipt housekeeping (F9/G3)."""
        await self._purge_registry()
        task = self._housekeeping_task
        if task is None or task.done():
            if task is not None:
                logger.warning(
                    "receipt housekeeping task had stopped; restarting it"
                )
            self._housekeeping_task = asyncio.create_task(
                self._housekeeping_loop(), name="bridge-receipt-housekeeping"
            )

    async def _housekeeping_loop(self) -> None:
        while True:
            await asyncio.sleep(RECEIPT_PURGE_INTERVAL_SECONDS)
            try:
                await self._purge_registry()
            except Exception:  # noqa: BLE001 - one bad sweep must not stop the loop
                logger.exception(
                    "receipt housekeeping sweep failed; the loop keeps running"
                )

    async def _purge_registry(self) -> None:
        """Delete expired receipts/ids off the event loop; never fatal."""
        try:
            removed_messages, removed_receipts = await asyncio.to_thread(
                self._registry.purge,
                msg_retention_days=self._settings.retention_days,
                receipt_retention_days=RECEIPT_RETENTION_DAYS,
            )
        except BridgeError as exc:
            logger.warning("registry housekeeping skipped: %s", exc.message)
            return
        if removed_messages or removed_receipts:
            logger.info(
                "registry retention: removed %s msg_ids, %s send receipts",
                removed_messages,
                removed_receipts,
            )

    # ---------------------------------------------------------- registry glue
    async def _registry_resolve(
        self, *, native_id: str | None, logical_key: str
    ) -> str:
        return await asyncio.to_thread(
            self._registry.resolve,
            driver=self.driver_name,
            native_id=native_id,
            logical_key=logical_key,
        )

    async def _registry_lookup_native(self, msg_id: str) -> str | None:
        return await asyncio.to_thread(
            self._registry.lookup_native,
            driver=self.driver_name,
            msg_id=msg_id,
        )

    async def _registry_lookup_target(self, msg_id: str) -> tuple[bool, str | None]:
        return await asyncio.to_thread(
            self._registry.lookup_target,
            driver=self.driver_name,
            msg_id=msg_id,
        )

    async def _registry_get_receipt(
        self, client_msg_id: str
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(
            self._registry.get_receipt,
            driver=self.driver_name,
            client_msg_id=client_msg_id,
        )

    async def _registry_begin_receipt(
        self, client_msg_id: str, *, kind: SendKind
    ) -> bool:
        return await asyncio.to_thread(
            self._registry.begin_receipt,
            driver=self.driver_name,
            client_msg_id=client_msg_id,
            kind=kind,
        )

    async def _registry_mark_receipt_sent(
        self,
        client_msg_id: str,
        *,
        kind: SendKind,
        msg_id: str,
        response: dict[str, Any],
    ) -> None:
        await asyncio.to_thread(
            self._registry.mark_receipt_sent,
            driver=self.driver_name,
            client_msg_id=client_msg_id,
            kind=kind,
            msg_id=msg_id,
            response=response,
        )

    async def _mark_receipt_failed(
        self, client_msg_id: str | None, *, kind: SendKind, error: BridgeError
    ) -> None:
        """Best effort: journal a **definitive** failure, never mask the error."""
        if not client_msg_id:
            return
        try:
            await asyncio.to_thread(
                self._registry.mark_receipt_failed,
                driver=self.driver_name,
                client_msg_id=client_msg_id,
                kind=kind,
                error=receipt_error_payload(error),
            )
        except Exception as exc:  # noqa: BLE001 - original failure wins
            logger.warning(
                "failed to journal send failure for %s: %r", client_msg_id, exc
            )

    async def _mark_receipt_unknown(
        self,
        client_msg_id: str | None,
        *,
        kind: SendKind,
        error: BridgeError,
        msg_id: str | None = None,
    ) -> None:
        """Best effort: journal "delivered, bookkeeping failed" (F2)."""
        if not client_msg_id:
            return
        try:
            await asyncio.to_thread(
                self._registry.mark_receipt_unknown,
                driver=self.driver_name,
                client_msg_id=client_msg_id,
                kind=kind,
                error=receipt_error_payload(error),
                msg_id=msg_id,
            )
        except Exception as exc:  # noqa: BLE001 - original failure wins
            logger.warning(
                "failed to journal unknown send outcome for %s: %r",
                client_msg_id,
                exc,
            )

    @staticmethod
    def _is_reopenable_send_error(error: BridgeError) -> bool:
        """Only ``429 rate_limited`` unambiguously means "rejected before receipt".

        ``ui_not_found`` / ``client_not_running`` (and any other retryable code)
        can be raised *after* the client accepted the message, so a write path
        must not make the key reopenable for them (G1). A driver that raises a
        retryable error for an already-delivered message violates the identity
        contract documented in ``drivers/base.py``.
        """
        return error.code == "rate_limited" and bool(error.retryable)

    async def _journal_send_call_failure(
        self,
        client_msg_id: str | None,
        *,
        kind: SendKind,
        error: BridgeError,
    ) -> None:
        """Record a failed **driver call** with the right receipt state (G1)."""
        if not client_msg_id:
            return
        if self._is_reopenable_send_error(error):
            await self._mark_receipt_retryable(
                client_msg_id, kind=kind, error=error
            )
        elif error.retryable:
            # Ambiguous outcome: the message may have been delivered before the
            # retryable error surfaced. Never reopen this key automatically.
            await self._mark_receipt_unknown(
                client_msg_id, kind=kind, error=error
            )
        else:
            await self._mark_receipt_failed(
                client_msg_id, kind=kind, error=error
            )

    async def _mark_receipt_retryable(
        self, client_msg_id: str | None, *, kind: SendKind, error: BridgeError
    ) -> None:
        """Best effort: journal a driver-reported retryable failure (F3)."""
        if not client_msg_id:
            return
        try:
            await asyncio.to_thread(
                self._registry.mark_receipt_retryable,
                driver=self.driver_name,
                client_msg_id=client_msg_id,
                kind=kind,
                error=receipt_error_payload(error),
            )
        except Exception as exc:  # noqa: BLE001 - original failure wins
            logger.warning(
                "failed to journal retryable send failure for %s: %r",
                client_msg_id,
                exc,
            )

    # ----------------------------------------------------------------- health
    async def health(self) -> HealthResponse:
        health = await call_driver(
            "health",
            self._driver.health,
            timeout=self._settings.read_timeout,
            mode="read",
        )
        state = _normalize_choice(health.state, AGENT_STATES, "error")
        logged_in = _as_bool(health.logged_in)
        return HealthResponse(
            ok=state == "running" and logged_in,
            state=state,  # type: ignore[arg-type]
            logged_in=logged_in,
            version=str(health.version or self._settings.version),
            last_event_at=to_rfc3339(health.last_event_at),
            queue_depth=max(_as_int(health.queue_depth), 0),
        )

    async def _require_login(self) -> None:
        health = await call_driver(
            "health",
            self._driver.health,
            timeout=self._settings.read_timeout,
            mode="read",
        )
        if not _as_bool(health.logged_in):
            raise BridgeError.logged_out()

    # ------------------------------------------------------------------- self
    async def self_info(self) -> SelfResponse:
        await self._require_login()
        info = await call_driver(
            "self",
            self._driver.self_info,
            timeout=self._settings.read_timeout,
            mode="read",
        )
        return SelfResponse(
            userid=str(info.userid or ""),
            name=str(info.name or ""),
            avatar_url=str(info.avatar_url or ""),
            corp_id=str(info.corp_id or ""),
            corp_name=str(info.corp_name or ""),
        )

    # ----------------------------------------------------------- capabilities
    async def capabilities(self) -> CapabilitiesResponse:
        caps = await call_driver(
            "capabilities",
            self._driver.capabilities,
            timeout=self._settings.read_timeout,
            mode="read",
        )
        return CapabilitiesResponse(
            profile=_normalize_choice(caps.profile, PROFILES, "uia"),  # type: ignore[arg-type]
            stable_ids=_as_bool(caps.stable_ids),
            per_message_ts=_as_bool(caps.per_message_ts),
            history_backfill=_normalize_choice(  # type: ignore[arg-type]
                caps.history_backfill, HISTORY_BACKFILL, "none"
            ),
            file_original=_as_bool(caps.file_original),
            send_receipt=_as_bool(caps.send_receipt),
            quote_reply=_as_bool(caps.quote_reply),
            mentions=_as_bool(caps.mentions),
            contacts=_normalize_choice(caps.contacts, CONTACTS_MODES, "none"),  # type: ignore[arg-type]
            group_members=_as_bool(caps.group_members),
        )

    # ---------------------------------------------------------- conversations
    @_registry_read_endpoint
    async def conversations(
        self, *, since_raw: str | None, limit: int
    ) -> ConversationsResponse:
        await self._require_login()
        since = self._parse_since(since_raw)
        bounded = _clamp_limit(limit, maximum=MAX_CONVERSATIONS_LIMIT)
        rows = await call_driver(
            "list_conversations",
            lambda: self._driver.list_conversations(since=since, limit=bounded),
            timeout=self._settings.read_timeout,
            mode="read",
        )
        items: list[ConversationItem] = []
        for row in rows:
            chat_id = str(row.chat_id or "")
            problem = driver_id_problem(chat_id, max_length=MAX_CHAT_ID_LEN)
            if problem is not None:
                # F4: one bad id must not fail the whole poll page. The row is
                # skipped with a warning and never registered anywhere, so no
                # unaddressable conversation can reach Relay.
                logger.warning(
                    "skipping conversation with unusable driver chat_id "
                    "(%s chars, %s)",
                    len(chat_id),
                    problem,
                )
                continue
            items.append(
                ConversationItem(
                    chat_id=chat_id,
                    chat_type=_normalize_choice(row.chat_type, CHAT_TYPES, "direct"),  # type: ignore[arg-type]
                    title=str(row.title or ""),
                    last_msg_at=to_rfc3339(row.last_msg_at),
                    unread=max(_as_int(row.unread), 0),
                )
            )
        return ConversationsResponse(items=items, next_cursor=None)

    # --------------------------------------------------------------- messages
    @_registry_read_endpoint
    async def messages(
        self,
        *,
        chat_id: str,
        since_raw: str | None,
        limit: int,
        cursor: str | None,
    ) -> MessagesResponse:
        await self._require_login()
        chat_id = validate_path_component(chat_id, field_name="chat_id")
        since = self._parse_since(since_raw)
        bounded = _clamp_limit(limit, maximum=MAX_MESSAGES_LIMIT)
        page = await call_driver(
            "list_messages",
            lambda: self._driver.list_messages(
                chat_id=chat_id,
                since=since,
                limit=bounded,
                cursor=cursor or None,
            ),
            timeout=self._settings.read_timeout,
            mode="read",
        )
        items: list[MessageResponse] = []
        for index, message in enumerate(page.items):
            model = await self._to_message_model(message, index)
            if model is not None:
                items.append(model)
        next_cursor = page.next_cursor
        return MessagesResponse(
            items=items,
            next_cursor=str(next_cursor) if next_cursor else None,
        )

    async def _to_message_model(
        self, message: DriverMessage, index: int
    ) -> MessageResponse | None:
        """Map one driver message, or ``None`` when its ids are unusable.

        Over-long or hostile driver ids are **skipped**, never truncated and
        never allowed to fail the whole page (F4): a truncated
        ``chat_id``/``sender_id`` would no longer address the same conversation
        or sender, and one bad row in a 50-item poll must not take down the
        entire read. A skipped message is never registered, so no unaddressable
        ``msg_id``/resource download can reach Relay (R1).
        """
        chat_id = str(message.chat_id or "")
        sender_id = str(message.sender_id or "")
        if len(sender_id) > MAX_SENDER_ID_LEN:
            logger.warning(
                "skipping message with over-long sender_id (%s chars)",
                len(sender_id),
            )
            return None
        problem = driver_id_problem(chat_id, max_length=MAX_CHAT_ID_LEN)
        if problem is not None:
            logger.warning(
                "skipping message with unusable driver chat_id (%s chars, %s)",
                len(chat_id),
                problem,
            )
            return None
        # Validate every resource id *before* allocating a msg_id, so a skipped
        # resource can never leave behind a registered message whose attachment
        # would 404 forever. Only the bad resource is dropped, not the message.
        usable_resources: list[DriverResource] = []
        for resource in message.resources:
            resource_id = str(resource.resource_id or "")
            problem = driver_id_problem(
                resource_id, max_length=MAX_RESOURCE_ID_LEN
            )
            if problem is not None:
                logger.warning(
                    "skipping resource with unusable driver resource_id "
                    "(%s chars, %s)",
                    len(resource_id),
                    problem,
                )
                continue
            usable_resources.append(resource)
        logical_key = message.logical_key or (
            f"{chat_id}|{sender_id}|{to_rfc3339(message.ts) or ''}|{index}"
        )
        msg_id = await self._registry_resolve(
            native_id=message.native_id, logical_key=logical_key
        )
        resources = [
            self._to_resource_ref(resource) for resource in usable_resources
        ]
        return MessageResponse(
            msg_id=msg_id,
            chat_id=chat_id,
            chat_type=_normalize_choice(message.chat_type, CHAT_TYPES, "direct"),  # type: ignore[arg-type]
            sender_id=sender_id,
            sender_name=str(message.sender_name or ""),
            is_self=_as_bool(message.is_self),
            type=_normalize_choice(message.type, MESSAGE_TYPES, "other"),  # type: ignore[arg-type]
            text=str(message.text or ""),
            ts=to_rfc3339(message.ts) or to_rfc3339(now_utc()) or "",
            ts_precision=_normalize_choice(  # type: ignore[arg-type]
                message.ts_precision, TS_PRECISIONS, "batch"
            ),
            resources=resources,
            raw=message.raw if isinstance(message.raw, dict) else {},
        )

    def _to_resource_ref(self, resource: DriverResource) -> ResourceRef:
        return ResourceRef(
            resource_id=str(resource.resource_id or ""),
            kind=_normalize_choice(resource.kind, RESOURCE_KINDS, "file"),  # type: ignore[arg-type]
            filename=sanitize_filename(resource.filename),
            size=max(_as_int(resource.size), 0),
            mime=sanitize_mime(resource.mime),
        )

    # --------------------------------------------------------------- resource
    @_registry_read_endpoint
    async def download_resource(
        self, *, msg_id: str, resource_id: str
    ) -> ResourcePayload:
        await self._require_login()
        clean_msg_id = validate_path_component(msg_id, field_name="msg_id")
        clean_resource_id = validate_path_component(resource_id, field_name="resource_id")
        native = await self._registry_lookup_native(clean_msg_id)
        if native is None:
            # No fallback to "strip the sc: prefix": an unallocated id must be a
            # 404 without reaching the driver (the driver may expose resources
            # for arbitrary guessed keys).
            raise BridgeError.resource_missing()
        payload = await call_driver(
            "read_resource",
            lambda: self._driver.read_resource(
                native_msg_id=native, resource_id=clean_resource_id
            ),
            timeout=self._settings.read_timeout,
            mode="read",
        )
        data = await self._read_resource_bytes(payload)
        return ResourcePayload(
            data=data,
            mime=sanitize_mime(payload.mime),
            filename=sanitize_filename(payload.filename),
        )

    async def _read_resource_bytes(self, payload: Any) -> bytes:
        """Materialise a driver resource without ever exceeding the cap (R8).

        A streaming driver's chunks are counted as they arrive: the generator is
        closed the moment the running total crosses
        ``BRIDGE_MAX_DOWNLOAD_BYTES``, so an oversized resource is rejected
        while it is still being read instead of after the whole thing has been
        buffered. The whole-bytes form is kept for small in-memory resources and
        is capped too, but by then the driver already paid the memory cost.
        """
        cap = self._settings.max_download_bytes
        if isinstance(payload, DriverResourceStream):
            return await self._drain_resource_stream(payload.chunks, cap)
        data = bytes(payload.data)
        if len(data) > cap:
            raise BridgeError.file_too_large(
                f"下载资源超过 {cap} 字节上限"
            )
        return data

    async def _drain_resource_stream(
        self, chunks: AsyncGenerator[bytes, None], cap: int
    ) -> bytes:
        """Consume a streamed resource with size, progress and total-time guards.

        F7 additions on top of R8:

        * an empty chunk is "no progress"; after
          ``RESOURCE_MAX_EMPTY_CHUNKS`` consecutive empties the drain fails with
          ``internal_error`` instead of spinning forever;
        * the whole drain is bounded by ``read_timeout ×
          RESOURCE_DRAIN_TIMEOUT_MULTIPLIER`` wall clock; exceeding it maps to
          ``503 client_not_running`` so Relay can retry instead of waiting on a
          trickle that never ends.
        """
        collected = bytearray()
        iterator = aiter(chunks)
        empty_streak = 0
        drain_timeout = (
            self._settings.read_timeout * RESOURCE_DRAIN_TIMEOUT_MULTIPLIER
        )
        try:
            async with asyncio.timeout(drain_timeout):
                while True:
                    try:
                        chunk = await asyncio.wait_for(
                            iterator.__anext__(),
                            timeout=self._settings.read_timeout,
                        )
                    except StopAsyncIteration:
                        break
                    except (TimeoutError, asyncio.TimeoutError) as exc:
                        raise BridgeError.client_not_running(
                            "driver 流式读取资源超时"
                        ) from exc
                    if not chunk:
                        empty_streak += 1
                        if empty_streak >= RESOURCE_MAX_EMPTY_CHUNKS:
                            raise BridgeError.internal_error(
                                "driver 资源流连续返回空 chunk（无进展）"
                            )
                        continue
                    empty_streak = 0
                    collected.extend(chunk)
                    if len(collected) > cap:
                        raise BridgeError.file_too_large(
                            f"下载资源超过 {cap} 字节上限（流式读取已中断）"
                        )
        except BridgeError:
            raise
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise BridgeError.client_not_running(
                "driver 流式读取资源总时长超时"
            ) from exc
        except (ConnectionError, OSError) as exc:
            logger.warning("driver resource stream unavailable: %r", exc)
            raise BridgeError.client_not_running(
                "driver 流式读取资源失败"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - the envelope is the boundary
            logger.error("driver resource stream failed", exc_info=exc)
            raise BridgeError.internal_error(
                "driver 流式读取资源失败（详情见通道机日志）"
            ) from exc
        finally:
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001 - closing must not mask
                    pass
        return bytes(collected)

    # ------------------------------------------------------------------- send
    @_registry_write_endpoint
    async def send_text(self, request: SendRequest) -> SendResponse:
        await self._require_login()
        bounded_chat_id = validate_path_component(
            request.chat_id, field_name="chat_id"
        )
        mentions: list[dict[str, str]] = []
        for index, mention in enumerate(request.mentions):
            userid = validate_path_component(
                mention.userid, field_name=f"mentions[{index}].userid"
            )
            mentions.append({"userid": userid, "name": str(mention.name or "")})
        client_msg_id = request.client_msg_id
        async with self._send_lock:
            if client_msg_id:
                cached = await self._cached_send(client_msg_id, kind="text")
                if cached is not None:
                    return cached
            reply_native: str | None = None
            quote_unavailable = False
            if request.reply_to_msg_id:
                # F6: only a malformed id is a 400 (caller bug). A well-formed
                # id this bridge no longer knows (retention/DB switch) degrades
                # to a plain send with quote_applied=false.
                reply_native = await self._resolve_reply_target(
                    request.reply_to_msg_id
                )
                quote_unavailable = reply_native is None
            # R7/F8: journal ``pending`` before the driver may have sent
            # anything; a ``False`` answer means another worker owns the key.
            if client_msg_id and not await self._registry_begin_receipt(
                client_msg_id, kind="text"
            ):
                return await self._replay_existing_receipt(
                    client_msg_id, kind="text"
                )
            try:
                result = await call_driver(
                    "send_text",
                    lambda: self._driver.send_text(
                        chat_id=bounded_chat_id,
                        chat_type=request.chat_type,
                        text=request.text,
                        reply_to_native_id=reply_native,
                        mentions=mentions,
                        client_msg_id=client_msg_id,
                    ),
                    timeout=self._settings.write_timeout,
                    mode="write",
                )
            except BridgeError as exc:
                # G1: only 429 ``rate_limited`` may reopen the key. Other
                # retryable codes can surface after delivery, so they are
                # recorded as ``unknown`` and answered with 502 + verify-first.
                await self._journal_send_call_failure(
                    client_msg_id, kind="text", error=exc
                )
                if exc.retryable and not self._is_reopenable_send_error(exc):
                    logger.error(
                        "driver send_text raised retryable %s after the call; "
                        "outcome unknown (client_msg_id=%s)",
                        exc.code,
                        client_msg_id,
                    )
                    raise self._unknown_send_error(exc) from exc
                raise
            except asyncio.CancelledError:
                # Outcome unknown; the pending receipt stays and blocks a blind
                # automatic resend. Nothing to journal while being cancelled.
                raise
            # F2: from here on the message may already be with the client.
            # Any failure is "unknown", never ``failed``.
            msg_id: str | None = None
            try:
                # R3: no ``send:...`` fallback key. A driver that returns
                # neither identity would produce a msg_id that later polls
                # disagree with, silently breaking Relay's sent-id dedupe.
                native_id, logical_key = self._require_send_identity(
                    result.native_id, result.logical_key, operation="send_text"
                )
                ts = to_rfc3339(result.ts) or to_rfc3339(now_utc()) or ""
                msg_id = await self._registry_resolve(
                    native_id=native_id, logical_key=logical_key or ""
                )
                response = SendResponse(
                    msg_id=msg_id,
                    ts=ts,
                    quote_applied=(
                        _as_bool(result.quote_applied) and not quote_unavailable
                    ),
                )
            except BridgeError as exc:
                await self._mark_receipt_unknown(
                    client_msg_id,
                    kind="text",
                    error=exc,
                    msg_id=msg_id,
                )
                logger.error(
                    "send_text reached the driver but post-send bookkeeping "
                    "failed (client_msg_id=%s msg_id=%s): %s",
                    client_msg_id,
                    msg_id,
                    exc.message,
                )
                raise self._unknown_send_error(exc) from exc
            if client_msg_id:
                try:
                    await self._registry_mark_receipt_sent(
                        client_msg_id,
                        kind="text",
                        msg_id=msg_id,
                        response=response.model_dump(),
                    )
                except BridgeError as exc:
                    # The bubble exists in the client; the receipt stays
                    # ``pending``. Log the computed msg_id for reconciliation.
                    logger.error(
                        "send_text succeeded but the receipt was not marked "
                        "sent (client_msg_id=%s msg_id=%s): %s",
                        client_msg_id,
                        msg_id,
                        exc.message,
                    )
                    raise BridgeError.send_failed(
                        f"{UNKNOWN_SEND_MESSAGE}（回执落盘失败，详情见通道机日志）"
                    ) from exc
            return response

    # -------------------------------------------------------------- send-file
    @_registry_write_endpoint
    async def send_file(
        self,
        *,
        chat_id: str,
        chat_type: str,
        text: str | None,
        data: bytes,
        filename: str,
        mime: str,
        client_msg_id: str | None,
    ) -> SendFileResponse:
        await self._require_login()
        if len(data) > self._settings.max_file_bytes:
            raise BridgeError.file_too_large(
                f"文件超过 {self._settings.max_file_bytes} 字节上限"
            )
        clean_filename = sanitize_filename(filename)
        clean_mime = sanitize_mime(mime)
        bounded_chat_id = validate_path_component(chat_id, field_name="chat_id")
        if chat_type not in CHAT_TYPES:
            raise BridgeError.bad_request("chat_type 只能是 direct 或 group")
        async with self._send_lock:
            if client_msg_id:
                cached = await self._cached_send(client_msg_id, kind="file")
                if cached is not None:
                    return cached
            # R7/F8: journal ``pending`` before the driver may have sent
            # anything; a ``False`` answer means another worker owns the key.
            if client_msg_id and not await self._registry_begin_receipt(
                client_msg_id, kind="file"
            ):
                return await self._replay_existing_receipt(
                    client_msg_id, kind="file"
                )
            try:
                result = await call_driver(
                    "send_file",
                    lambda: self._driver.send_file(
                        chat_id=bounded_chat_id,
                        chat_type=chat_type,
                        data=data,
                        filename=clean_filename,
                        mime=clean_mime,
                        text=text,
                        client_msg_id=client_msg_id,
                    ),
                    timeout=self._settings.write_timeout,
                    mode="write",
                )
            except BridgeError as exc:
                # G1: same rule as ``send_text`` — only 429 rate_limited may
                # reopen the key; other retryable errors are ambiguous.
                await self._journal_send_call_failure(
                    client_msg_id, kind="file", error=exc
                )
                if exc.retryable and not self._is_reopenable_send_error(exc):
                    logger.error(
                        "driver send_file raised retryable %s after the call; "
                        "outcome unknown (client_msg_id=%s)",
                        exc.code,
                        client_msg_id,
                    )
                    raise self._unknown_send_error(exc) from exc
                raise
            except asyncio.CancelledError:
                raise
            msg_id: str | None = None
            try:
                # R3: same identity requirement as ``/v1/send``.
                native_id, logical_key = self._require_send_identity(
                    result.native_id, result.logical_key, operation="send_file"
                )
                ts = to_rfc3339(result.ts) or to_rfc3339(now_utc()) or ""
                msg_id = await self._registry_resolve(
                    native_id=native_id, logical_key=logical_key or ""
                )
                caption_msg_id: str | None = None
                if result.caption_native_id:
                    # F11: only a driver-reported native caption id is bound.
                    # There is no fabricated ``caption:{msg_id}`` fallback.
                    caption_msg_id = await self._registry_resolve(
                        native_id=result.caption_native_id,
                        logical_key="",
                    )
                response = SendFileResponse(
                    msg_id=msg_id, ts=ts, caption_msg_id=caption_msg_id
                )
            except BridgeError as exc:
                await self._mark_receipt_unknown(
                    client_msg_id,
                    kind="file",
                    error=exc,
                    msg_id=msg_id,
                )
                logger.error(
                    "send_file reached the driver but post-send bookkeeping "
                    "failed (client_msg_id=%s msg_id=%s): %s",
                    client_msg_id,
                    msg_id,
                    exc.message,
                )
                raise self._unknown_send_error(exc) from exc
            if client_msg_id:
                try:
                    await self._registry_mark_receipt_sent(
                        client_msg_id,
                        kind="file",
                        msg_id=msg_id,
                        response=response.model_dump(),
                    )
                except BridgeError as exc:
                    logger.error(
                        "send_file succeeded but the receipt was not marked "
                        "sent (client_msg_id=%s msg_id=%s): %s",
                        client_msg_id,
                        msg_id,
                        exc.message,
                    )
                    raise BridgeError.send_failed(
                        f"{UNKNOWN_SEND_MESSAGE}（回执落盘失败，详情见通道机日志）"
                    ) from exc
            return response

    # --------------------------------------------------------------- contacts
    @_registry_read_endpoint
    async def contacts(self, *, query: str | None, limit: int) -> ContactsResponse:
        await self._require_login()
        bounded = _clamp_limit(limit, maximum=MAX_CONTACTS_LIMIT)
        rows = await call_driver(
            "list_contacts",
            lambda: self._driver.list_contacts(query=query or "", limit=bounded),
            timeout=self._settings.read_timeout,
            mode="read",
        )
        items: list[ContactItem] = []
        for row in rows:
            userid = str(row.userid or "")
            if len(userid) > MAX_SENDER_ID_LEN:
                logger.warning(
                    "skipping contact with over-long userid (%s chars)", len(userid)
                )
                continue
            items.append(
                ContactItem(
                    userid=userid,
                    name=str(row.name or ""),
                    kind=_normalize_choice(  # type: ignore[arg-type]
                        row.kind, CONTACT_KINDS, "external"
                    ),
                    avatar_url=str(row.avatar_url or ""),
                )
            )
        return ContactsResponse(items=items)

    # ---------------------------------------------------------------- members
    @_registry_read_endpoint
    async def members(self, *, chat_id: str) -> MembersResponse:
        await self._require_login()
        clean_chat_id = validate_path_component(chat_id, field_name="chat_id")
        rows = await call_driver(
            "list_members",
            lambda: self._driver.list_members(chat_id=clean_chat_id),
            timeout=self._settings.read_timeout,
            mode="read",
        )
        items: list[MemberItem] = []
        for row in rows:
            userid = str(row.userid or "")
            if len(userid) > MAX_SENDER_ID_LEN:
                logger.warning(
                    "skipping member with over-long userid (%s chars)", len(userid)
                )
                continue
            items.append(MemberItem(userid=userid, name=str(row.name or "")))
        return MembersResponse(items=items)

    # ----------------------------------------------------------------- teardown
    async def close(self) -> None:
        task = self._housekeeping_task
        self._housekeeping_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - shutdown must not raise
                logger.warning("receipt housekeeping task failed: %r", exc)
        try:
            await call_driver(
                "close", self._driver.close, timeout=self._settings.read_timeout
            )
        except BridgeError as exc:
            logger.warning("driver close failed: %s", exc.message)
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            logger.warning("driver close failed: %r", exc)
        finally:
            self._registry.close()

    # ----------------------------------------------------------------- helpers
    def _parse_since(self, raw: str | None) -> datetime | None:
        try:
            return parse_rfc3339(raw, require_offset=True)
        except ValueError as exc:
            raise BridgeError.bad_request(
                "since 必须是带时区偏移的 RFC3339 时间"
            ) from exc

    async def _resolve_reply_target(self, msg_id: str) -> str | None:
        """Validate a quote target and return the driver-native id (R4/F6).

        Only the **format** is a hard error: a malformed ``reply_to_msg_id`` is
        a caller bug, so it stays a ``400 bad_request``. A well-formed id this
        bridge does not know (typo, cleared by ``BRIDGE_RETENTION_DAYS``, or a
        different ``BRIDGE_DB_PATH``) degrades to a plain send with
        ``quote_applied=false`` — contract 1.2 explicitly allows "quote 未生效"
        rather than failing the whole send. A target that exists but has no
        native identity (``uia``-style driver) also returns ``None``.
        """
        if not is_safe_msg_id(msg_id):
            raise BridgeError.bad_request(
                "reply_to_msg_id 格式非法（必须是 sc:<安全字符>{1,176}）"
            )
        found, native = await self._registry_lookup_target(msg_id)
        if not found:
            logger.info(
                "reply target %s is not in this registry (retention/DB switch?); "
                "sending without quote",
                msg_id,
            )
            return None
        return native

    @staticmethod
    def _unknown_send_error(cause: BridgeError) -> BridgeError:
        """Build the 502 for a post-send failure (F2/F10).

        The driver was already called, so the honest answer is "unknown", never
        "failed": the message may be in the client. Identity violations carry a
        fixed prefix because contract 1.3 has no dedicated driver-defect code.
        """
        marker = (
            DRIVER_CONTRACT_MARKER
            if cause.code == "capability_unsupported"
            else ""
        )
        return BridgeError.send_failed(
            f"{marker}{UNKNOWN_SEND_MESSAGE}"
            f"（driver 已被调用，回执收尾失败：{cause.code}；详情见通道机日志）"
        )

    async def _replay_existing_receipt(
        self, client_msg_id: str, *, kind: SendKind
    ) -> SendResponse | SendFileResponse:
        """F8: another worker own this key; replay its state, never call driver."""
        cached = await self._cached_send(client_msg_id, kind=kind)
        if cached is not None:
            return cached
        raise BridgeError.send_failed(
            f"{UNKNOWN_SEND_MESSAGE}"
            "（该 client_msg_id 的回执正由另一个 worker 处理，bridge 未重复调用 driver）"
        )

    @staticmethod
    def _require_send_identity(
        native_id: str | None,
        logical_key: str | None,
        *,
        operation: str,
    ) -> tuple[str | None, str | None]:
        """Enforce the driver identity contract on the send path (R3).

        The old fallback keys (``send:<chat>:...`` / ``file:<chat>:...``) looked
        harmless but guaranteed that the id returned by ``POST /v1/send`` would
        differ from the id of the echoed message on the next poll, silently
        breaking Relay's ``sent:<msg_id>`` dedupe. A non-conforming driver is now
        rejected loudly; it must return ``native_id`` or the same
        ``logical_key`` the poll will expose.
        """
        native = (native_id or "").strip() or None
        logical = (logical_key or "").strip() or None
        if native is None and logical is None:
            raise BridgeError.capability_unsupported(
                f"driver 在 {operation} 后既未返回 native_id 也未返回 logical_key："
                "回执无法与后续读取绑定，bridge 拒绝生成会静默错配的兜底 key"
                "（driver 必须遵守回执身份契约）"
            )
        return native, logical

    async def _cached_send(
        self, client_msg_id: str, *, kind: SendKind
    ) -> SendResponse | SendFileResponse | None:
        """Replay an existing receipt, or ``None`` when the driver may be called.

        ``retryable`` receipts (driver reported ``rate_limited`` /
        ``ui_not_found``) return ``None`` so the same ``client_msg_id`` can
        genuinely retry; ``begin_receipt`` then reopens the row as ``pending``.
        ``pending`` / ``unknown`` / ``failed`` are terminal for this key and are
        answered without touching the driver. Replayed failures are always
        non-retryable and never invite a blind resend (F2/F3).
        """
        receipt = await self._registry_get_receipt(client_msg_id)
        if receipt is None:
            return None
        receipt_kind = str(receipt.get("kind") or "")
        if receipt_kind != kind:
            # Same idempotency key on the other endpoint: refuse loudly instead
            # of silently sending a second, differently-typed message.
            raise BridgeError.conflict(
                f"client_msg_id 已用于 {receipt_kind or '未知'} 端点，不能复用于 {kind} 端点"
            )
        status = str(receipt.get("status") or "sent")
        if status == RECEIPT_RETRYABLE:
            error = receipt.get("error")
            error_code = (
                str(error.get("code") or "") if isinstance(error, dict) else ""
            )
            if error_code == "rate_limited":
                # The one unambiguous "rejected before delivery" signal: the
                # next attempt with this client_msg_id may call the driver.
                return None
            # Defensive for legacy/foreign journals: any other retryable error
            # can be raised after delivery, so it is terminal + verify-first.
            raise BridgeError.send_failed(
                f"{UNKNOWN_SEND_MESSAGE}"
                f"（回执处于 retryable 但来源不是 429 rate_limited："
                f"{error_code or '未知'}；已拒绝自动重发）"
            )
        if status == RECEIPT_PENDING:
            # The previous attempt reached the driver but its outcome was never
            # recorded. Sending again could duplicate the message.
            raise BridgeError.send_failed(
                f"{UNKNOWN_SEND_MESSAGE}"
                "（回执处于 pending：上一次发送可能仍在进行或结果未记录）"
            )
        if status == RECEIPT_UNKNOWN:
            raise BridgeError.send_failed(
                f"{UNKNOWN_SEND_MESSAGE}（回执处于 unknown：上一次发送已到达 driver）"
            )
        if status == RECEIPT_FAILED:
            error = receipt.get("error")
            original_message = (
                str(error.get("message") or "") if isinstance(error, dict) else ""
            )
            if isinstance(error, dict) and bool(error.get("retryable")):
                # Legacy row from before retryable errors were kept
                # reopenable: never replay a 429/Retry-After livelock (F3).
                message = (
                    "该 client_msg_id 已终结，请用新 id"
                    f"（重发前先到客户端核对：{UNKNOWN_SEND_MESSAGE}）"
                )
                if original_message:
                    message += f"（原失败：{original_message}）"
                raise BridgeError.send_failed(message)
            message = (
                "该 client_msg_id 的处理已终结，不会再次调用 driver；"
                f"{UNKNOWN_SEND_MESSAGE}"
            )
            if original_message:
                message += f"（原失败：{original_message}）"
            if isinstance(error, dict):
                raise bridge_error_from_receipt(
                    error, message=message, retryable=False
                )
            raise BridgeError.send_failed(message)
        response = receipt.get("response")
        if not isinstance(response, dict):
            logger.warning("unreadable send receipt for %s", client_msg_id)
            raise BridgeError.internal_error(
                "发送回执损坏（sent 但无可回放响应），已拒绝重复发送"
            )
        try:
            if kind == "text":
                return SendResponse(**response)
            return SendFileResponse(**response)
        except Exception:  # noqa: BLE001 - a corrupted cache is not fatal to safety
            logger.warning("unreadable send receipt for %s", client_msg_id)
            raise BridgeError.internal_error(
                "发送回执损坏（无法还原首次响应），已拒绝重复发送"
            ) from None


def _clamp_limit(value: int, *, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return maximum
    if parsed < 1:
        raise BridgeError.bad_request("limit 必须 >= 1")
    return min(parsed, maximum)


def constant_time_token_matches(provided: str, expected: str) -> bool:
    """Constant-time ``X-Relay-Token`` comparison (``hmac.compare_digest``)."""
    return hmac.compare_digest(
        str(provided).encode("utf-8"), str(expected).encode("utf-8")
    )


__all__ = [
    "DRIVER_CONTRACT_MARKER",
    "BridgeService",
    "MULTIPART_OVERHEAD_BYTES",
    "RECEIPT_PURGE_INTERVAL_SECONDS",
    "RESOURCE_DRAIN_TIMEOUT_MULTIPLIER",
    "RESOURCE_MAX_EMPTY_CHUNKS",
    "ResourcePayload",
    "UNKNOWN_SEND_MESSAGE",
    "bridge_error_from_receipt",
    "call_driver",
    "constant_time_token_matches",
    "content_disposition",
    "driver_id_problem",
    "receipt_error_payload",
    "sanitize_filename",
    "sanitize_mime",
    "upload_content_length_limit",
    "validate_path_component",
]
