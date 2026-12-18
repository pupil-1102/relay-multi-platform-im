"""RFC3339 helpers.

The frozen contract requires timestamps with an explicit timezone offset, e.g.
``2026-11-30T13:00:00.123+08:00``. Naive datetimes are treated as UTC instead of
being serialized without an offset (which would silently break Relay's parser).
"""
from __future__ import annotations

from datetime import UTC, datetime


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_rfc3339(value: datetime | None) -> str | None:
    """Serialize to RFC3339 with milliseconds and an explicit offset."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def parse_rfc3339(value: str | None, *, require_offset: bool = False) -> datetime | None:
    """Parse an RFC3339 timestamp; returns ``None`` for empty input.

    Raises ``ValueError`` for malformed input so callers can map it to a
    contract error instead of guessing. With ``require_offset=True`` a naive
    timestamp (no timezone) is rejected, which is what the frozen contract
    demands for wire input.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        if require_offset:
            raise ValueError("timestamp 必须带时区偏移")
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


__all__ = ["now_utc", "parse_rfc3339", "to_rfc3339"]
