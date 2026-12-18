"""Process-local guard for the Feishu OpenAPI monthly call quota.

On the free plan a tenant gets 1,000,000 counted OpenAPI calls per natural
month, shared by **all** custom apps. Once it is gone every counted call
answers HTTP 429 with code ``99991403`` ("This month's API call quota has been
exceeded"). The quota refreshes on the 1st at 00:00 UTC+8; the only way to
raise it mid-month is upgrading the Feishu edition.

Before this guard existed the personal-chat mirror kept polling every five
seconds while every call was doomed (and HTTP 429 was marked retryable, so the
resilience gate multiplied each poll by three). That turned an already
exhausted quota into thousands of useless requests per hour and log spam.

The guard records the verdict once and lets the mirror:
  * stop calling counted APIs until a cheap probe is due, and
  * expose the reset date to the health strip so the operator sees *why*
    Feishu is unusable instead of a green "running" badge.

It also counts API responses per calendar month so the mirror can stay under a
configured monthly budget instead of relying on the tenant quota as its only
brake.

State is intentionally in-process: the quota is a tenant-level fact, not a
per-owner one, and losing a pause on restart only costs one probe call.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Feishu's business timezone for "natural month" is UTC+8.
CST = timezone(timedelta(hours=8))
QUOTA_ERROR_CODE = "feishu_99991403"
QUOTA_EXHAUSTED_CODE = 99991403
QUOTA_EXHAUSTED_MESSAGE = (
    "飞书本月 API 调用额度已用尽（99991403）。"
    "免费版每月 100 万次、企业内所有自建应用共用，次月 1 日 00:00（北京时间）重置，"
    "或由管理员升级飞书版本提高额度。"
)

# Probing schedule while the quota is known to be exhausted: every 6 hours in
# the middle of the month (an upgrade could happen at any time), and shortly
# after the natural-month reset so the mirror resumes without a long wait.
PROBE_CAP_SECONDS = 6 * 3600
PROBE_NEAR_RESET_SECONDS = 2 * 3600
# A frozen clock (``now`` in the past) must not create an endless pause.
PROBE_MAX_SECONDS = 7 * 24 * 3600
PROBE_MINIMUM_SECONDS = 300


def is_quota_error(exc: Any) -> bool:
    """True for a Feishu 99991403 quota-exhausted failure (even wrapped)."""
    code = str(getattr(exc, "code", "") or "")
    if code == QUOTA_ERROR_CODE:
        return True
    message = str(getattr(exc, "message", "") or exc or "").lower()
    return "99991403" in message or "quota has been exceeded" in message


def quota_reset_at(now: datetime | None = None) -> datetime:
    """Next natural-month boundary at 00:00 UTC+8, as an aware UTC datetime.

    On the last day of a month this returns the 1st of the next month. Exactly
    at the boundary it already returns the following month: the quota has just
    refreshed, so another exhaustion belongs to the new month.
    """
    current = (now or datetime.now(UTC)).astimezone(CST)
    first = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if first <= current:
        first = (first + timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
    return first.astimezone(UTC)


def next_probe_seconds(now: datetime | None = None) -> float:
    """How long to wait before probing again after a quota failure.

    Mid-month: every PROBE_CAP_SECONDS. Close to the reset: right after it, so
    the mirror wakes up within minutes of the quota refreshing.
    """
    current = now or datetime.now(UTC)
    remaining = (quota_reset_at(current) - current).total_seconds()
    # A clock far in the past (or a frozen ``now``) must not create an
    # effectively endless pause, even if next month is years away.
    remaining = min(remaining, PROBE_MAX_SECONDS)
    if remaining <= PROBE_NEAR_RESET_SECONDS:
        return max(PROBE_MINIMUM_SECONDS, min(remaining + 60.0, PROBE_NEAR_RESET_SECONDS + 60.0))
    return float(PROBE_CAP_SECONDS)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _local(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(CST).strftime("%Y-%m-%d %H:%M")


def _month_key(now: datetime) -> str:
    return now.astimezone(CST).strftime("%Y-%m")


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class FeishuQuotaGuard:
    """Tracks "quota exhausted until <probe time>" per Feishu app id."""

    def __init__(self) -> None:
        self._apps: dict[str, dict[str, Any]] = {}
        # Optional JSON persistence. Without it every restart forgets the
        # monthly call count and the pause window, and a deploy mid-incident
        # would probe the dead API again and re-fill the counter from zero.
        self._path: Path | None = None

    def attach(self, path: Path | str) -> None:
        """Load state from ``path`` and persist every later change there.

        Attachment replaces the in-memory state: in production this runs once
        at boot on an empty guard, and in tests a new app must not inherit a
        previous app's pause window.
        """
        self._path = Path(path)
        self._apps.clear()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        apps = raw.get("apps")
        if isinstance(apps, dict):
            for app_id, entry in apps.items():
                if not isinstance(entry, dict):
                    continue
                self._apps[str(app_id)] = {
                    "observed_at": _parse_dt(entry.get("observed_at")),
                    "blocked_until": _parse_dt(entry.get("blocked_until")),
                    "detail": str(entry.get("detail") or "")[:300],
                    "last_success_at": _parse_dt(entry.get("last_success_at")),
                    "month": str(entry.get("month") or ""),
                    "month_calls": int(entry.get("month_calls") or 0),
                }

    def reset(self) -> None:
        """Clear all state (tests, and a deliberate operator reset)."""
        self._apps.clear()
        self._persist()

    def _persist(self) -> None:
        if self._path is None:
            return
        payload = {
            "apps": {
                app_id: {
                    "observed_at": _iso(entry.get("observed_at")),
                    "blocked_until": _iso(entry.get("blocked_until")),
                    "detail": entry.get("detail") or "",
                    "last_success_at": _iso(entry.get("last_success_at")),
                    "month": entry.get("month") or "",
                    "month_calls": int(entry.get("month_calls") or 0),
                }
                for app_id, entry in self._apps.items()
            }
        }
        try:
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            tmp.replace(self._path)
        except OSError:
            # A read-only data dir must not break polling; the in-memory state
            # still protects this process.
            pass

    def _entry(self, app_id: str) -> dict[str, Any]:
        key = str(app_id or "")
        entry = self._apps.get(key)
        if entry is None:
            entry = {
                "observed_at": None,
                "blocked_until": None,
                "detail": "",
                "last_success_at": None,
                "month": "",
                "month_calls": 0,
            }
            self._apps[key] = entry
        return entry

    # ---- quota-exhausted state ------------------------------------------
    def note_exhausted(
        self,
        app_id: str = "",
        *,
        probe_seconds: float | None = None,
        detail: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record a 99991403 verdict and return the refreshed status.

        A second failure inside the same block window must NOT push the probe
        further out: other code paths (e.g. a chat-name lookup on the inbox
        page) can keep failing, and extending on each one would postpone the
        probe forever.
        """
        current = now or datetime.now(UTC)
        entry = self._entry(app_id)
        entry["observed_at"] = current
        if detail:
            entry["detail"] = detail[:300]
        until = entry.get("blocked_until")
        if until is None or until <= current:
            seconds = (
                float(probe_seconds)
                if probe_seconds is not None
                else next_probe_seconds(current)
            )
            entry["blocked_until"] = current + timedelta(seconds=max(seconds, 1.0))
        self._persist()
        return self.status(app_id, now=current)

    def note_success(self, app_id: str = "", *, now: datetime | None = None) -> None:
        """A counted call succeeded again (quota refreshed or plan upgraded)."""
        current = now or datetime.now(UTC)
        entry = self._entry(app_id)
        entry["blocked_until"] = None
        entry["observed_at"] = None
        entry["last_success_at"] = current
        self._persist()

    def blocked(self, app_id: str = "", *, now: datetime | None = None) -> bool:
        return self.status(app_id, now=now)["blocked"]

    def seconds_until_probe(
        self, app_id: str = "", *, now: datetime | None = None
    ) -> float | None:
        current = now or datetime.now(UTC)
        entry = self._apps.get(str(app_id or ""))
        until = (entry or {}).get("blocked_until")
        if until is None or until <= current:
            return None
        return (until - current).total_seconds()

    # ---- monthly call counter -------------------------------------------
    def record_call(
        self, app_id: str = "", *, n: int = 1, now: datetime | None = None
    ) -> None:
        """Count n API responses against the current calendar month (UTC+8)."""
        current = now or datetime.now(UTC)
        entry = self._entry(app_id)
        key = _month_key(current)
        if entry.get("month") != key:
            entry["month"] = key
            entry["month_calls"] = 0
        entry["month_calls"] = int(entry.get("month_calls") or 0) + max(int(n), 0)
        # Writing a JSON file on every single API response would be wasteful;
        # persist every 20 calls plus on explicit flush() (mirror poll end), so
        # a restart loses at most 19 calls of accounting.
        if entry["month_calls"] % 20 == 0:
            self._persist()

    def flush(self) -> None:
        """Persist the current counters/bans (called after a mirror round)."""
        self._persist()

    def month_calls(self, app_id: str = "", *, now: datetime | None = None) -> int:
        current = now or datetime.now(UTC)
        entry = self._apps.get(str(app_id or "")) or {}
        if entry.get("month") != _month_key(current):
            return 0
        return int(entry.get("month_calls") or 0)

    # ---- snapshots -------------------------------------------------------
    def status(self, app_id: str = "", *, now: datetime | None = None) -> dict[str, Any]:
        """Snapshot for health / status payloads (never contains secrets)."""
        current = now or datetime.now(UTC)
        entry = self._apps.get(str(app_id or "")) or {}
        until = entry.get("blocked_until")
        is_blocked = until is not None and until > current
        reset = quota_reset_at(current)
        return {
            "blocked": is_blocked,
            "blocked_until": _iso(until) if is_blocked else None,
            "probe_at_local": _local(until) if is_blocked else None,
            "observed_at": _iso(entry.get("observed_at")),
            "last_success_at": _iso(entry.get("last_success_at")),
            "resets_at": _iso(reset),
            "resets_at_local": _local(reset),
            "detail": str(entry.get("detail") or ""),
            "month_calls": self.month_calls(app_id, now=current),
        }


quota_guard = FeishuQuotaGuard()

__all__ = [
    "CST",
    "FeishuQuotaGuard",
    "PROBE_CAP_SECONDS",
    "PROBE_MINIMUM_SECONDS",
    "PROBE_NEAR_RESET_SECONDS",
    "QUOTA_ERROR_CODE",
    "QUOTA_EXHAUSTED_CODE",
    "QUOTA_EXHAUSTED_MESSAGE",
    "is_quota_error",
    "next_probe_seconds",
    "quota_guard",
    "quota_reset_at",
]
