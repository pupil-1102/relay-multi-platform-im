"""Persistent ``msg_id`` registry and send-receipt journal (stdlib ``sqlite3``).

Two invariants from the frozen contract depend on durable state:

1. ``msg_id`` is globally stable and ``sc:``-prefixed. For a ``bridge``-profile
   driver the client data-layer id already is stable; drivers without one
   (``uia``) rely on this registry, which assigns an id on first observation and
   returns the same id on every later poll — including after a bridge restart.
2. ``POST /v1/send`` / ``/v1/send-file`` and the later ``GET /v1/messages`` of
   the echoed message must carry the exact same ``msg_id``. The send journal
   keeps that mapping (keyed by driver + client_msg_id + kind) and a repeated
   ``client_msg_id`` replays the first response verbatim.

Send receipts are a small state machine (R7/F2/F3): ``pending`` is written
*before* the driver is called, ``sent`` once the response identity is durable,
``failed`` when the driver call itself failed in a non-retryable way, and
``unknown`` when the driver already returned but the bridge could not finish
bookkeeping (the message may have been delivered). Driver-reported retryable
errors (``rate_limited`` / ``ui_not_found``) are stored as ``retryable`` so the
next attempt with the same ``client_msg_id`` may genuinely retry. A crash
between "driver returned success" and "marked sent" therefore leaves
``pending``, which blocks a duplicate send instead of losing the receipt.

Concurrency: every operation opens a short-lived connection (immune to SQLite's
thread-affinity rules), writes use ``BEGIN IMMEDIATE``, ``busy_timeout`` plus a
small bounded retry absorb concurrent writers, and WAL keeps reads non-blocking.
A single HTTP request shares one busy-retry budget (R2, see
:func:`registry_request_budget`) so a locked database cannot hold a request for
five full SQLite timeouts; exhausting it maps to the read/write error vocabulary
(``client_not_running`` / ``send_failed``) instead of one generic 500.
The sidecar is still designed for **one process, one worker**: multiple bridge
instances must not share ``BRIDGE_DB_PATH``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, TypeVar

from .errors import BridgeError
from .identifiers import SAFE_MSG_ID_RE, is_safe_msg_id

logger = logging.getLogger("bridge")
T = TypeVar("T")

MSG_ID_PREFIX = "sc:"
#: taskboard 1.2 hard constraint: msg_id <= 180 chars.
MAX_MSG_ID_LEN = 180
#: Native ids are embedded in ``msg_id`` only when they match this whitelist.
#: Anything else (slashes, spaces, newlines, NUL, ...) falls back to a
#: deterministic digest so an id can never smuggle a path separator or a header
#: byte into a URL. Driver-visible ids (chat_id/resource_id) use the wider
#: shared set in :mod:`bridge.app.identifiers` (``@``/``$`` allowed).
SAFE_MSG_STEM = re.compile(r"[A-Za-z0-9_.:-]{1,176}")
#: Full public id shape (``sc:`` + safe stem). Re-exported from the shared
#: identifier module so the probe/inbound/outbound validators cannot drift.
SAFE_MSG_ID = SAFE_MSG_ID_RE
#: How often a locked/busy SQLite operation is retried before a clear BridgeError.
MAX_BUSY_RETRIES = 5
BUSY_SLEEP_SECONDS = 0.02
#: How much **SQLite busy waiting** one HTTP request may accumulate (R2/F1).
#: Only time spent in a busy retry (the failed attempt plus the backoff sleep)
#: is deducted; driver calls and slow-but-unlocked queries do not consume it.
REGISTRY_REQUEST_BUDGET_SECONDS = 3.0
#: Per-attempt SQLite busy wait. Deliberately smaller than the request budget so
#: one blocked connection cannot consume the whole budget before the retry loop
#: gets a chance to check the remaining amount.
REGISTRY_SQLITE_BUSY_TIMEOUT_SECONDS = 0.5
#: Start-up/migration is not a request: it may legitimately wait longer.
REGISTRY_INIT_BUSY_TIMEOUT_SECONDS = 10.0
#: Receipts only matter for idempotency around a send, so 7 days is plenty.
RECEIPT_RETENTION_DAYS = 7

RECEIPT_PENDING = "pending"
RECEIPT_SENT = "sent"
RECEIPT_FAILED = "failed"
#: The driver may already have delivered the message but the bridge could not
#: finish bookkeeping (identity check, id allocation, caption binding). Never
#: safe to resend automatically; replayed as a non-retryable 502.
RECEIPT_UNKNOWN = "unknown"
#: The send failed with a driver-reported retryable error (e.g. ``rate_limited``
#: 429 / ``ui_not_found`` 500). Safe to try again with the *same*
#: ``client_msg_id``: the next attempt reopens this receipt as ``pending``.
RECEIPT_RETRYABLE = "retryable"
RECEIPT_STATUSES = (
    RECEIPT_PENDING,
    RECEIPT_SENT,
    RECEIPT_FAILED,
    RECEIPT_UNKNOWN,
    RECEIPT_RETRYABLE,
)

_RECEIPTS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS send_receipts (
    driver TEXT NOT NULL,
    client_msg_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    msg_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'sent',
    error_payload TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (driver, client_msg_id, kind)
)
"""

_RECEIPTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_send_receipts_created_at
    ON send_receipts(created_at)
"""

_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS msg_ids (
    logical_key TEXT PRIMARY KEY,
    msg_id TEXT NOT NULL UNIQUE,
    driver TEXT NOT NULL,
    native_id TEXT,
    allocated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_ids_driver_msg ON msg_ids(driver, msg_id);
CREATE INDEX IF NOT EXISTS idx_msg_ids_allocated_at ON msg_ids(allocated_at);
"""
    + _RECEIPTS_TABLE_DDL
    + ";"
    + _RECEIPTS_INDEX_DDL
    + """;
CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _cutoff_iso(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="milliseconds")


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def strip_msg_prefix(value: str) -> str:
    """Drop any number of leading ``sc:`` prefixes so it is added exactly once."""
    text = value
    while text.startswith(MSG_ID_PREFIX):
        text = text[len(MSG_ID_PREFIX) :]
    return text


def safe_msg_id_for(driver: str, native_id: str | None, logical_key: str) -> str:
    """Pure helper mirroring the deterministic branches of ``_candidate``.

    Kept public for tests/documentation: which form a native id takes can be
    reasoned about without touching the database.
    """
    native = (native_id or "").strip() or None
    key = (
        f"native:{driver}:{native}"
        if native is not None
        else f"logical:{driver}:{logical_key}"
    )
    if native is not None:
        stem = strip_msg_prefix(native).strip()
        if SAFE_MSG_STEM.fullmatch(stem):
            return MSG_ID_PREFIX + stem
    digest = hashlib.sha1(f"{key}#0".encode("utf-8")).hexdigest()[:32]
    return MSG_ID_PREFIX + digest


def _iter_legacy_receipts(connection: sqlite3.Connection) -> Iterator[sqlite3.Row]:
    """Rows of the pre-``kind`` journal, read inside the migration transaction.

    Module-level on purpose: tests inject an interruption here to prove the
    migration is atomic (R5).
    """
    yield from connection.execute(
        "SELECT driver, client_msg_id, msg_id, payload, created_at "
        "FROM send_receipts_legacy"
    )


# --------------------------------------------------------------- busy budget


@dataclass(slots=True)
class _RegistryBudget:
    """Remaining **SQLite busy waiting** allowance for one request + error mode.

    Mutable on purpose: the object is shared through a ``ContextVar`` (and thus
    through ``asyncio.to_thread``) by every registry operation of one request,
    and only the busy-retry path deducts from it. Driver time and slow-but-
    unlocked SQLite work never touch this number (F1), so a 3s driver call or a
    page built from many 40ms connections cannot exhaust a "lock budget".
    """

    remaining: float
    mode: Literal["read", "write"]


_ACTIVE_BUDGET: ContextVar[_RegistryBudget | None] = ContextVar(
    "bridge_registry_budget", default=None
)


@contextmanager
def registry_request_budget(
    *,
    mode: Literal["read", "write"],
    seconds: float = REGISTRY_REQUEST_BUDGET_SECONDS,
) -> Iterator[None]:
    """Share one busy-wait allowance across all registry work in a request.

    ``mode`` picks the failure vocabulary when the allowance is exhausted: a
    read request answers ``503 client_not_running`` (retryable) and a write
    request answers ``502 send_failed`` (not retried, the client may already
    have acted).
    """
    token = _ACTIVE_BUDGET.set(_RegistryBudget(remaining=seconds, mode=mode))
    try:
        yield
    finally:
        _ACTIVE_BUDGET.reset(token)


def _budget_for(mode: Literal["read", "write"]) -> _RegistryBudget:
    active = _ACTIVE_BUDGET.get()
    if active is not None:
        return active
    # A direct (non-HTTP) registry call still gets a bound, just scoped to the
    # single operation.
    return _RegistryBudget(remaining=REGISTRY_REQUEST_BUDGET_SECONDS, mode=mode)


def _consume_busy(budget: _RegistryBudget, seconds: float) -> None:
    """Deduct one failed busy attempt (or a backoff sleep) from the allowance."""
    budget.remaining = max(0.0, budget.remaining - max(0.0, seconds))


def _budget_error(
    budget: _RegistryBudget,
    action: str,
    *,
    cause: Literal["exhausted", "retries"],
) -> BridgeError:
    if cause == "exhausted":
        message = (
            f"msg_id 注册表{action}失败：SQLite busy 等待累计超过 "
            f"{REGISTRY_REQUEST_BUDGET_SECONDS:g}s 请求预算（详情见通道机日志）"
        )
    else:
        message = (
            f"msg_id 注册表{action}失败：SQLite locked/busy 重试 "
            f"{MAX_BUSY_RETRIES} 次仍未成功（详情见通道机日志）"
        )
    if budget.mode == "write":
        return BridgeError.send_failed(message)
    return BridgeError.client_not_running(message)


def _retry_sleep(attempt: int, budget: _RegistryBudget) -> float:
    return min(BUSY_SLEEP_SECONDS * attempt, max(budget.remaining, 0.0))


class SqliteRegistry:
    """Durable id allocation + idempotent send receipts."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._closed = False
        self._initialize()

    # --------------------------------------------------------------- plumbing
    def _connect(
        self, *, busy_timeout: float = REGISTRY_SQLITE_BUSY_TIMEOUT_SECONDS
    ) -> sqlite3.Connection:
        timeout = max(float(busy_timeout), 0.01)
        connection = sqlite3.connect(
            self.path, timeout=timeout, isolation_level=None  # explicit BEGIN/COMMIT
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    def _initialize(self) -> None:
        with closing(
            self._connect(busy_timeout=REGISTRY_INIT_BUSY_TIMEOUT_SECONDS)
        ) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            self._migrate_receipts(connection)
            connection.executescript(_SCHEMA)

    # ------------------------------------------------------------- migrations
    def _migrate_receipts(self, connection: sqlite3.Connection) -> None:
        """Upgrade the send-receipt journal in place, atomically.

        * v1 (no ``kind``) → v3 (``kind`` + ``status`` + ``error_payload``) in a
          **single transaction** (R5): an interrupted migration rolls back to
          the untouched legacy table, and a restart simply migrates again.
        * v2 (``kind``, no ``status``) → v3 by adding the two state columns in a
          single transaction; existing rows become ``status='sent'`` because
          they only exist for completed sends.
        """
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'send_receipts'"
        ).fetchone()
        if row is None:
            return
        columns = {
            str(item["name"])
            for item in connection.execute("PRAGMA table_info(send_receipts)")
        }
        if "kind" not in columns:
            self._migrate_v1_receipts(connection)
            return
        if "status" not in columns:
            self._add_receipt_state_columns(connection)

    def _migrate_v1_receipts(self, connection: sqlite3.Connection) -> None:
        """Rebuild the pre-``kind`` journal inside one transaction (R5).

        Everything (rename, new table, index, row copy, drop) happens between
        ``BEGIN IMMEDIATE`` and ``COMMIT``. If any step raises — including an
        injected interruption during the row copy — the whole migration rolls
        back and the old table is still readable, so a restart retries cleanly
        instead of leaving a half-migrated journal.
        """
        migrated = 0
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "ALTER TABLE send_receipts RENAME TO send_receipts_legacy"
            )
            # The old index followed the rename; drop it so the fresh table can
            # own the canonical index name after the transaction.
            connection.execute("DROP INDEX IF EXISTS idx_send_receipts_created_at")
            connection.execute(_RECEIPTS_TABLE_DDL)
            connection.execute(_RECEIPTS_INDEX_DDL)
            for legacy in _iter_legacy_receipts(connection):
                try:
                    response = json.loads(str(legacy["payload"]))
                except ValueError:
                    continue
                if not isinstance(response, dict):
                    continue
                kind = "file" if "caption_msg_id" in response else "text"
                envelope = json.dumps(
                    {"kind": kind, "response": response},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                connection.execute(
                    "INSERT OR IGNORE INTO send_receipts "
                    "(driver, client_msg_id, kind, msg_id, payload, status, "
                    "error_payload, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                    (
                        str(legacy["driver"]),
                        str(legacy["client_msg_id"]),
                        kind,
                        str(legacy["msg_id"]),
                        envelope,
                        RECEIPT_SENT,
                        str(legacy["created_at"]),
                    ),
                )
                migrated += 1
            connection.execute("DROP TABLE send_receipts_legacy")
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        logger.info(
            "migrated %s legacy send receipt(s) to kind/status-aware schema", migrated
        )

    def _add_receipt_state_columns(self, connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "ALTER TABLE send_receipts ADD COLUMN status TEXT NOT NULL "
                "DEFAULT 'sent'"
            )
            connection.execute(
                "ALTER TABLE send_receipts ADD COLUMN error_payload TEXT"
            )
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    # ----------------------------------------------------------- busy retries
    def _busy_timeout(self, budget: _RegistryBudget) -> float:
        return min(
            REGISTRY_SQLITE_BUSY_TIMEOUT_SECONDS,
            max(budget.remaining, 0.01),
        )

    def _read(self, action: Callable[[sqlite3.Connection], T]) -> T:
        budget = _budget_for("read")
        for attempt in range(1, MAX_BUSY_RETRIES + 1):
            started = time.monotonic()
            try:
                with closing(
                    self._connect(busy_timeout=self._busy_timeout(budget))
                ) as connection:
                    return action(connection)
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc):
                    raise BridgeError.internal_error(
                        "msg_id 注册表读取失败：SQLite 错误（详情见通道机日志）"
                    ) from exc
                _consume_busy(budget, time.monotonic() - started)
                if budget.remaining <= 0:
                    raise _budget_error(budget, "读取", cause="exhausted") from exc
                if attempt >= MAX_BUSY_RETRIES:
                    raise _budget_error(budget, "读取", cause="retries") from exc
                slept = _retry_sleep(attempt, budget)
                time.sleep(slept)
                _consume_busy(budget, slept)
        raise _budget_error(budget, "读取", cause="retries")  # pragma: no cover

    def _write(self, action: Callable[[sqlite3.Connection], T]) -> T:
        budget = _budget_for("write")
        for attempt in range(1, MAX_BUSY_RETRIES + 1):
            started = time.monotonic()
            try:
                with closing(
                    self._connect(busy_timeout=self._busy_timeout(budget))
                ) as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        result = action(connection)
                    except BaseException:
                        try:
                            connection.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                    connection.execute("COMMIT")
                    return result
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc):
                    raise BridgeError.internal_error(
                        "msg_id 注册表写入失败：SQLite 错误（详情见通道机日志）"
                    ) from exc
                _consume_busy(budget, time.monotonic() - started)
                if budget.remaining <= 0:
                    raise _budget_error(budget, "写入", cause="exhausted") from exc
                if attempt >= MAX_BUSY_RETRIES:
                    raise _budget_error(budget, "写入", cause="retries") from exc
                slept = _retry_sleep(attempt, budget)
                time.sleep(slept)
                _consume_busy(budget, slept)
        raise _budget_error(budget, "写入", cause="retries")  # pragma: no cover

    def close(self) -> None:
        """No persistent connection is kept; kept for symmetry with drivers."""
        self._closed = True

    # ----------------------------------------------------------------- msg id
    def resolve(self, *, driver: str, native_id: str | None, logical_key: str) -> str:
        """Return the stable ``sc:`` msg id for one logical message."""
        native = (native_id or "").strip() or None
        key = (
            f"native:{driver}:{native}"
            if native is not None
            else f"logical:{driver}:{logical_key}"
        )
        with self._lock:
            existing = self._read(lambda connection: self._select_msg_id(connection, key))
            if existing is not None:
                return existing
            for attempt in range(6):
                try:
                    return self._write(
                        lambda connection: self._resolve_txn(
                            connection,
                            key=key,
                            driver=driver,
                            native=native,
                            attempt=attempt,
                        )
                    )
                except sqlite3.IntegrityError:
                    # Another writer won the race, or this candidate collides
                    # with an id already used by a different message.
                    existing = self._read(
                        lambda connection: self._select_msg_id(connection, key)
                    )
                    if existing is not None:
                        return existing
                    continue
        raise BridgeError.internal_error(f"无法为消息分配稳定 msg_id: {key}")

    def _select_msg_id(
        self, connection: sqlite3.Connection, key: str
    ) -> str | None:
        row = connection.execute(
            "SELECT msg_id FROM msg_ids WHERE logical_key = ?", (key,)
        ).fetchone()
        return str(row["msg_id"]) if row is not None else None

    def _resolve_txn(
        self,
        connection: sqlite3.Connection,
        *,
        key: str,
        driver: str,
        native: str | None,
        attempt: int,
    ) -> str:
        row = connection.execute(
            "SELECT msg_id FROM msg_ids WHERE logical_key = ?", (key,)
        ).fetchone()
        if row is not None:
            return str(row["msg_id"])
        candidate = self._candidate(
            connection, native=native, key=key, attempt=attempt
        )
        connection.execute(
            "INSERT INTO msg_ids "
            "(logical_key, msg_id, driver, native_id, allocated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (key, candidate, driver, native, _now_iso()),
        )
        return candidate

    def _candidate(
        self,
        connection: sqlite3.Connection,
        *,
        native: str | None,
        key: str,
        attempt: int,
    ) -> str:
        if attempt == 0 and native is not None:
            stem = strip_msg_prefix(native).strip()
            # The regex bounds both the charset and the length: 3 + 176 = 179.
            if SAFE_MSG_STEM.fullmatch(stem):
                return MSG_ID_PREFIX + stem
        if attempt == 0 and native is None:
            return MSG_ID_PREFIX + f"m{self._next_counter(connection)}"
        digest = hashlib.sha1(f"{key}#{attempt}".encode("utf-8")).hexdigest()[:32]
        return MSG_ID_PREFIX + digest

    def _next_counter(self, connection: sqlite3.Connection) -> int:
        row = connection.execute(
            "SELECT value FROM counters WHERE name = 'msg_seq'"
        ).fetchone()
        value = int(row["value"]) if row is not None else 0
        value += 1
        connection.execute(
            "INSERT INTO counters(name, value) VALUES('msg_seq', ?) "
            "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (value,),
        )
        return value

    def lookup_native(self, *, driver: str, msg_id: str) -> str | None:
        """Reverse lookup used by the resource download route."""

        def action(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                "SELECT native_id FROM msg_ids WHERE driver = ? AND msg_id = ?",
                (driver, msg_id),
            ).fetchone()
            if row is None:
                return None
            native = row["native_id"]
            return str(native) if native is not None else None

        return self._read(action)

    def lookup_target(self, *, driver: str, msg_id: str) -> tuple[bool, str | None]:
        """Existence + native id for a ``reply_to_msg_id`` (R4).

        Returns ``(found, native_id)``. ``found`` is what distinguishes "never
        allocated here" (400) from "allocated, but this driver has no native
        identity for it" (quote degrades to ``quote_applied=false``).
        """

        def action(connection: sqlite3.Connection) -> tuple[bool, str | None]:
            row = connection.execute(
                "SELECT native_id FROM msg_ids WHERE driver = ? AND msg_id = ?",
                (driver, msg_id),
            ).fetchone()
            if row is None:
                return (False, None)
            native = row["native_id"]
            return (True, str(native) if native is not None else None)

        return self._read(action)

    # --------------------------------------------------------------- receipts
    def get_receipt(
        self, *, driver: str, client_msg_id: str
    ) -> dict[str, Any] | None:
        """Return ``{"kind", "status", "response", "error"}`` for one key.

        The lookup is intentionally **not** filtered by kind: the service must
        see that the id belongs to a different endpoint and answer 409 instead
        of silently sending a second message.
        """
        if not client_msg_id:
            return None

        def action(connection: sqlite3.Connection) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT kind, status, payload, error_payload FROM send_receipts "
                "WHERE driver = ? AND client_msg_id = ? "
                "ORDER BY created_at ASC LIMIT 1",
                (driver, client_msg_id),
            ).fetchone()
            if row is None:
                return None
            try:
                envelope = json.loads(str(row["payload"]))
            except ValueError:
                envelope = None
            if not isinstance(envelope, dict):
                envelope = {}
            stored_kind = envelope.get("kind")
            kind = str(stored_kind or row["kind"])
            if kind != str(row["kind"]):
                logger.warning(
                    "send receipt kind mismatch in payload/column for %s",
                    client_msg_id,
                )
                kind = str(row["kind"])
            response = envelope.get("response")
            error: dict[str, Any] | None = None
            raw_error = row["error_payload"]
            if raw_error:
                try:
                    parsed = json.loads(str(raw_error))
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    error = parsed
            status = str(row["status"] or RECEIPT_SENT)
            if status not in RECEIPT_STATUSES:
                logger.warning(
                    "unknown send receipt status %r for %s, treating as sent",
                    status,
                    client_msg_id,
                )
                status = RECEIPT_SENT
            return {
                "kind": kind,
                "status": status,
                "response": response if isinstance(response, dict) else None,
                "error": error,
            }

        return self._read(action)

    def begin_receipt(
        self, *, driver: str, client_msg_id: str, kind: str
    ) -> bool:
        """Journal ``pending`` before the driver is asked to send (R7/R8).

        Returns ``True`` when the caller may call the driver: either a fresh
        ``pending`` row was inserted, or an existing ``retryable`` row (a
        driver-reported retryable error) was reopened. Returns ``False`` when a
        receipt already exists in a state that must not send again
        (``pending``/``sent``/``failed``/``unknown``) — the caller then re-reads
        it and answers from that state, so two workers racing on the same
        ``client_msg_id`` still call the driver at most once (F8).
        """
        if not client_msg_id:
            return False
        envelope = json.dumps(
            {"kind": kind, "response": None}, ensure_ascii=False, sort_keys=True
        )
        now = _now_iso()

        def action(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                "INSERT INTO send_receipts "
                "(driver, client_msg_id, kind, msg_id, payload, status, "
                "error_payload, created_at) "
                "VALUES (?, ?, ?, '', ?, ?, NULL, ?) "
                "ON CONFLICT(driver, client_msg_id, kind) DO NOTHING",
                (driver, client_msg_id, kind, envelope, RECEIPT_PENDING, now),
            )
            if cursor.rowcount > 0:
                return True
            row = connection.execute(
                "SELECT status FROM send_receipts "
                "WHERE driver = ? AND client_msg_id = ? AND kind = ?",
                (driver, client_msg_id, kind),
            ).fetchone()
            if row is None:  # pragma: no cover - conflict guarantees a row
                return False
            if str(row["status"]) != RECEIPT_RETRYABLE:
                return False
            reopened = connection.execute(
                "UPDATE send_receipts SET status = ?, error_payload = NULL, "
                "payload = ?, msg_id = '', created_at = ? "
                "WHERE driver = ? AND client_msg_id = ? AND kind = ? "
                "AND status = ?",
                (
                    RECEIPT_PENDING,
                    envelope,
                    now,
                    driver,
                    client_msg_id,
                    kind,
                    RECEIPT_RETRYABLE,
                ),
            )
            return reopened.rowcount > 0

        with self._lock:
            return self._write(action)

    def mark_receipt_sent(
        self,
        *,
        driver: str,
        client_msg_id: str,
        kind: str,
        msg_id: str,
        response: dict[str, Any],
    ) -> None:
        if not client_msg_id:
            return
        envelope = json.dumps(
            {"kind": kind, "response": response},
            ensure_ascii=False,
            sort_keys=True,
        )

        def action(connection: sqlite3.Connection) -> None:
            cursor = connection.execute(
                "UPDATE send_receipts SET msg_id = ?, payload = ?, status = ?, "
                "error_payload = NULL "
                "WHERE driver = ? AND client_msg_id = ? AND kind = ?",
                (
                    msg_id,
                    envelope,
                    RECEIPT_SENT,
                    driver,
                    client_msg_id,
                    kind,
                ),
            )
            if cursor.rowcount == 0:
                logger.warning(
                    "send receipt for %s disappeared before it could be marked sent",
                    client_msg_id,
                )

        with self._lock:
            self._write(action)

    def mark_receipt_failed(
        self,
        *,
        driver: str,
        client_msg_id: str,
        kind: str,
        error: dict[str, Any],
    ) -> None:
        if not client_msg_id:
            return
        error_payload = json.dumps(error, ensure_ascii=False, sort_keys=True)

        def action(connection: sqlite3.Connection) -> None:
            cursor = connection.execute(
                "UPDATE send_receipts SET status = ?, error_payload = ? "
                "WHERE driver = ? AND client_msg_id = ? AND kind = ?",
                (
                    RECEIPT_FAILED,
                    error_payload,
                    driver,
                    client_msg_id,
                    kind,
                ),
            )
            if cursor.rowcount == 0:
                logger.warning(
                    "send receipt for %s disappeared before it could be marked failed",
                    client_msg_id,
                )

        with self._lock:
            self._write(action)

    def mark_receipt_unknown(
        self,
        *,
        driver: str,
        client_msg_id: str,
        kind: str,
        error: dict[str, Any],
        msg_id: str | None = None,
    ) -> None:
        """Record "driver may have delivered, bookkeeping failed" (F2).

        ``msg_id`` is stored when the id had already been allocated before the
        post-send failure (e.g. the caption binding failed), so an operator can
        reconcile the bubble in the client with the bridge journal.
        """
        if not client_msg_id:
            return
        error_payload = json.dumps(error, ensure_ascii=False, sort_keys=True)

        def action(connection: sqlite3.Connection) -> None:
            if msg_id:
                cursor = connection.execute(
                    "UPDATE send_receipts SET status = ?, error_payload = ?, "
                    "msg_id = ? "
                    "WHERE driver = ? AND client_msg_id = ? AND kind = ?",
                    (
                        RECEIPT_UNKNOWN,
                        error_payload,
                        msg_id,
                        driver,
                        client_msg_id,
                        kind,
                    ),
                )
            else:
                cursor = connection.execute(
                    "UPDATE send_receipts SET status = ?, error_payload = ? "
                    "WHERE driver = ? AND client_msg_id = ? AND kind = ?",
                    (
                        RECEIPT_UNKNOWN,
                        error_payload,
                        driver,
                        client_msg_id,
                        kind,
                    ),
                )
            if cursor.rowcount == 0:
                logger.warning(
                    "send receipt for %s disappeared before it could be marked unknown",
                    client_msg_id,
                )

        with self._lock:
            self._write(action)

    def mark_receipt_retryable(
        self,
        *,
        driver: str,
        client_msg_id: str,
        kind: str,
        error: dict[str, Any],
    ) -> None:
        """Record a driver-reported **retryable** send error (F3).

        The message was not sent (``rate_limited`` / ``ui_not_found`` are the
        contract's retryable vocabulary), so the next attempt with the same
        ``client_msg_id`` may call the driver again instead of replaying a
        permanent failure. ``begin_receipt`` reopens these rows as ``pending``.
        """
        if not client_msg_id:
            return
        error_payload = json.dumps(error, ensure_ascii=False, sort_keys=True)

        def action(connection: sqlite3.Connection) -> None:
            cursor = connection.execute(
                "UPDATE send_receipts SET status = ?, error_payload = ? "
                "WHERE driver = ? AND client_msg_id = ? AND kind = ?",
                (
                    RECEIPT_RETRYABLE,
                    error_payload,
                    driver,
                    client_msg_id,
                    kind,
                ),
            )
            if cursor.rowcount == 0:
                logger.warning(
                    "send receipt for %s disappeared before it could be marked retryable",
                    client_msg_id,
                )

        with self._lock:
            self._write(action)

    def put_receipt(
        self,
        *,
        driver: str,
        client_msg_id: str,
        kind: str,
        msg_id: str,
        response: dict[str, Any],
    ) -> None:
        """Write a completed (``sent``) receipt directly.

        Kept for tests/utilities and for replaying an already-known response;
        the send path uses :meth:`begin_receipt` + :meth:`mark_receipt_sent` so
        a crash cannot lose the journal entry (R7).
        """
        if not client_msg_id:
            return
        envelope = json.dumps(
            {"kind": kind, "response": response},
            ensure_ascii=False,
            sort_keys=True,
        )

        def action(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT OR IGNORE INTO send_receipts "
                "(driver, client_msg_id, kind, msg_id, payload, status, "
                "error_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    driver,
                    client_msg_id,
                    kind,
                    msg_id,
                    envelope,
                    RECEIPT_SENT,
                    _now_iso(),
                ),
            )

        with self._lock:
            self._write(action)

    # ------------------------------------------------------------- housekeeping
    def purge(
        self,
        *,
        msg_retention_days: int,
        receipt_retention_days: int = RECEIPT_RETENTION_DAYS,
    ) -> tuple[int, int]:
        """Delete old id mappings and receipts; returns ``(msg_ids, receipts)``.

        Only run when retention is explicitly enabled. Deleting a ``msg_ids`` row
        breaks the stability guarantee for that (old) message: a later poll can
        allocate a new public id and Relay may ingest a duplicate. That is the
        documented trade-off of enabling ``BRIDGE_RETENTION_DAYS``.
        """
        msg_cutoff = _cutoff_iso(msg_retention_days) if msg_retention_days > 0 else None
        receipt_cutoff = (
            _cutoff_iso(receipt_retention_days) if receipt_retention_days > 0 else None
        )

        def action(connection: sqlite3.Connection) -> tuple[int, int]:
            removed_messages = 0
            removed_receipts = 0
            if msg_cutoff is not None:
                removed_messages = connection.execute(
                    "DELETE FROM msg_ids WHERE allocated_at < ?", (msg_cutoff,)
                ).rowcount
            if receipt_cutoff is not None:
                removed_receipts = connection.execute(
                    "DELETE FROM send_receipts WHERE created_at < ?", (receipt_cutoff,)
                ).rowcount
            return max(int(removed_messages), 0), max(int(removed_receipts), 0)

        with self._lock:
            return self._write(action)


def driver_from_key(key: str) -> str:
    """Recover the driver segment from a registry key (``native:<driver>:...``).

    Kept for diagnostics/tests; the write path passes the driver explicitly.
    """
    parts = key.split(":", 2)
    return parts[1] if len(parts) >= 2 else "unknown"


__all__ = [
    "MAX_MSG_ID_LEN",
    "MSG_ID_PREFIX",
    "RECEIPT_FAILED",
    "RECEIPT_PENDING",
    "RECEIPT_RETENTION_DAYS",
    "RECEIPT_RETRYABLE",
    "RECEIPT_SENT",
    "RECEIPT_UNKNOWN",
    "REGISTRY_REQUEST_BUDGET_SECONDS",
    "SAFE_MSG_ID",
    "SAFE_MSG_STEM",
    "SqliteRegistry",
    "driver_from_key",
    "is_safe_msg_id",
    "registry_request_budget",
    "safe_msg_id_for",
    "strip_msg_prefix",
]
