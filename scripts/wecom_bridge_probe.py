#!/usr/bin/env python3
"""P1 spike probe for the wecom-bridge HTTP contract.

The bridge (sidecar) lives on a separate channel machine and owns the WeCom
desktop client's login state.  This probe is the first thing to run there: it
walks the documented ``/v1`` endpoints, validates every required field against
``docs/wecom-p0-taskboard.md`` section 1.2, records latency / id shapes /
id stability, and (only when asked) performs exactly one real send to measure
receipt consistency.

Design rules
------------
* Standard library plus ``httpx`` (already a Relay dependency).
* The relay token is never printed: the report carries at most a 4-char hint.
* Exit codes: ``0`` all checks passed, ``1`` a contract check failed or a
  precondition prevented probing, ``2`` the bridge is unreachable.
* Console output stays ASCII-only for Windows terminals; ``--json`` is the
  machine-readable form (non-ASCII escaped, one JSON document on stdout).

Usage
-----
    python scripts/wecom_bridge_probe.py --base-url http://127.0.0.1:8790 --token <token>
    BRIDGE_TOKEN=<token> python scripts/wecom_bridge_probe.py --base-url http://127.0.0.1:8790 --json
    python scripts/wecom_bridge_probe.py --base-url http://127.0.0.1:8790 --token <token> \\
        --send --chat-id zhangsan --text "p1-spike-4"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

import httpx

# The probe must accept exactly the ids the bridge accepts. Import the shared
# charset from the (dependency-free) bridge module instead of keeping a second
# regex that can drift from the contract layer.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from bridge.app.identifiers import ID_CHARSET, MAX_ID_LEN  # noqa: E402

PROBE_VERSION = "1.0.0"

# Contract constants (docs/wecom-p0-taskboard.md section 1.2).
MAX_ITEMS = 50
READ_LIMIT = 50
MAX_FALLBACK_CONVERSATIONS = 5
MAX_ID_CHARS = 180
MAX_SENDER_CHARS = 160

HEALTH_STATES = ("running", "starting", "login_required", "client_not_running", "error")
HISTORY_BACKFILL = ("full", "window", "none")
CONTACTS_MODES = ("directory", "conversation_derived", "none")
CHAT_TYPES = ("direct", "group")
MESSAGE_TYPES = ("text", "image", "file", "voice", "video", "link", "system", "other")
TS_PRECISIONS = ("ms", "s", "batch")
RESOURCE_KINDS = ("image", "file", "voice", "video")
CONTACT_KINDS = ("internal", "external", "group_member")
ERROR_CODES = (
    "logged_out",
    "client_not_running",
    "ui_not_found",
    "send_failed",
    "capability_unsupported",
    "rate_limited",
)

TS_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})\Z")
# Same charset and length bound as bridge/app/identifiers.py; the probe uses it
# only for its "does this look like an opaque stable id" heuristic.
ID_RE = re.compile(rf"\A[{ID_CHARSET}]{{1,{MAX_ID_LEN}}}\Z")
CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


# --------------------------------------------------------------------------- #
# checks / steps
# --------------------------------------------------------------------------- #


def _ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000.0


def _describe(value: Any) -> str:
    """Short, console-safe rendering of a JSON value for a check line."""
    if isinstance(value, str):
        text = value if len(value) <= 80 else value[:77] + "..."
        return "str " + repr(text)
    if isinstance(value, bool):
        return "bool " + ("true" if value else "false")
    if isinstance(value, int):
        return "int " + str(value)
    if isinstance(value, float):
        return "float " + repr(value)
    if value is None:
        return "null"
    if isinstance(value, list):
        return "array[%d]" % len(value)
    if isinstance(value, dict):
        keys = ", ".join(str(key) for key in list(value)[:6])
        return "object{%s}" % keys
    return type(value).__name__


@dataclass
class Check:
    field: str
    expected: str
    actual: str
    ok: bool
    hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "expected": self.expected,
            "actual": self.actual,
            "ok": self.ok,
            "hint": self.hint,
        }


@dataclass
class Step:
    step_id: str
    method: str
    path: str
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    status: int | None = None
    latency_ms: float | None = None
    error: str | None = None
    skip_kind: str | None = None  # "precondition" | "no-data"

    @property
    def ok(self) -> bool:
        if self.skip_kind is not None or self.error is not None:
            return False
        return all(check.ok for check in self.checks)

    @property
    def skipped(self) -> bool:
        return self.skip_kind is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.step_id,
            "method": self.method,
            "path": self.path,
            "status": self.status,
            "latency_ms": round(self.latency_ms, 3) if self.latency_ms is not None else None,
            "ok": self.ok,
            "skipped": self.skipped,
            "skip_kind": self.skip_kind,
            "error": self.error,
            "checks": [check.as_dict() for check in self.checks],
            "notes": list(self.notes),
        }


@dataclass
class FetchResult:
    status: int | None = None
    latency_ms: float = 0.0
    payload: Any = None
    json_error: str | None = None
    transport_error: str | None = None
    unreachable: bool = False


class Unreachable(Exception):
    """Raised when the bridge cannot be connected to at all (exit code 2)."""


# --------------------------------------------------------------------------- #
# field validation helpers
# --------------------------------------------------------------------------- #

KIND_LABEL = {
    "string": "string",
    "boolean": "boolean",
    "integer": "integer",
    "array": "array",
    "object": "object",
    "null": "null",
}
KIND_PREDICATES: dict[str, Callable[[Any], bool]] = {
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
    "null": lambda value: value is None,
}


def _expected_label(
    kind: str,
    *,
    nullable: bool = False,
    enum: tuple[str, ...] | None = None,
    max_len: int | None = None,
    non_empty: bool = False,
    ts: bool = False,
) -> str:
    label = KIND_LABEL[kind]
    if nullable:
        label += " | null"
    extras: list[str] = []
    if ts:
        extras.append("RFC3339 with offset")
    if enum:
        extras.append("one of " + "|".join(enum))
    if max_len is not None:
        extras.append("<=%d chars" % max_len)
    if non_empty:
        extras.append("non-empty")
    if extras:
        label += " (" + ", ".join(extras) + ")"
    return label


def check_field(
    checks: list[Check],
    path: str,
    data: Any,
    key: str,
    kind: str,
    *,
    nullable: bool = False,
    enum: tuple[str, ...] | None = None,
    max_len: int | None = None,
    non_empty: bool = False,
    ts: bool = False,
    hint: str = "",
) -> Any:
    """Validate one required field; returns its value when the type matched."""
    name = "%s.%s" % (path, key) if path else key
    expected = _expected_label(
        kind, nullable=nullable, enum=enum, max_len=max_len, non_empty=non_empty, ts=ts
    )
    if not isinstance(data, dict):
        checks.append(Check(name, expected, "parent is not an object", False, hint))
        return None
    if key not in data:
        checks.append(Check(name, expected, "missing", False, hint or "required field is absent"))
        return None
    value = data[key]
    if value is None:
        checks.append(Check(name, expected, "null", nullable, hint))
        return None
    if not KIND_PREDICATES[kind](value):
        checks.append(Check(name, expected, _describe(value), False, hint))
        return None
    problem = ""
    if max_len is not None and isinstance(value, str) and len(value) > max_len:
        problem = "value has %d chars (>%d)" % (len(value), max_len)
    elif non_empty and isinstance(value, str) and not value:
        problem = "empty string"
    elif enum is not None and value not in enum:
        problem = "value not in %s" % (enum,)
    elif ts and isinstance(value, str) and not TS_RE.match(value):
        problem = "not RFC3339 with a timezone offset"
    if problem:
        checks.append(Check(name, expected, _describe(value), False, problem + ("; " + hint if hint else "")))
        return value
    checks.append(Check(name, expected, _describe(value), True))
    return value


def check_optional_field(
    checks: list[Check], path: str, data: Any, key: str, kind: str, **kwargs: Any
) -> None:
    """Validate a field only when it is present (advisory in the frozen contract)."""
    if isinstance(data, dict) and key in data:
        check_field(checks, path, data, key, kind, **kwargs)


def check_non_negative(checks: list[Check], path: str, data: Any, key: str) -> None:
    if not isinstance(data, dict):
        return
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return
    name = "%s.%s" % (path, key) if path else key
    checks.append(Check(name, "integer >= 0", _describe(value), value >= 0))


def need_object(step: Step, payload: Any, path: str = "") -> dict[str, Any] | None:
    if isinstance(payload, dict):
        return payload
    step.checks.append(
        Check(
            path or "body",
            "JSON object",
            _describe(payload),
            False,
            "the response root must be a JSON object",
        )
    )
    return None


def verify_error_envelope(step: Step, payload: Any) -> None:
    """Contract 1.1: {"error":{"code":"...","message":"...","retryable":true|false}}."""
    if not isinstance(payload, dict):
        step.checks.append(
            Check(
                "error",
                "JSON object with error envelope",
                _describe(payload),
                False,
                "on failure the bridge must return {error:{code,message,retryable}}",
            )
        )
        return
    error = payload.get("error")
    if not isinstance(error, dict):
        step.checks.append(
            Check("error", "object {code,message,retryable}", _describe(error), False)
        )
        return
    code = check_field(step.checks, "error", error, "code", "string", non_empty=True)
    check_field(step.checks, "error", error, "message", "string")
    check_field(step.checks, "error", error, "retryable", "boolean")
    if isinstance(code, str) and code not in ERROR_CODES:
        step.notes.append(
            "error.code=%r is not in contract 1.3; Relay only maps the documented codes" % code
        )


# --------------------------------------------------------------------------- #
# per-endpoint verifiers
# --------------------------------------------------------------------------- #


def verify_health(step: Step, payload: Any) -> dict[str, Any]:
    root = need_object(step, payload)
    if root is None:
        return {}
    checks = step.checks
    check_field(checks, "", root, "ok", "boolean")
    check_field(checks, "", root, "state", "string", enum=HEALTH_STATES)
    check_field(checks, "", root, "logged_in", "boolean")
    check_field(checks, "", root, "version", "string", non_empty=True)
    check_field(checks, "", root, "last_event_at", "string", nullable=True, ts=True)
    check_field(checks, "", root, "queue_depth", "integer")
    check_non_negative(checks, "", root, "queue_depth")

    ok = root.get("ok")
    state = root.get("state")
    logged_in = root.get("logged_in")
    if isinstance(ok, bool) and isinstance(logged_in, bool) and isinstance(state, str):
        expected_ok = state == "running" and logged_in
        if ok != expected_ok:
            step.notes.append(
                "consistency: ok=%s but state=%r and logged_in=%s (expected ok=%s)"
                % (ok, state, logged_in, expected_ok)
            )
    return root


def verify_self(step: Step, payload: Any) -> dict[str, Any]:
    root = need_object(step, payload)
    if root is None:
        return {}
    checks = step.checks
    check_field(checks, "", root, "userid", "string", non_empty=True)
    check_field(checks, "", root, "name", "string")
    check_field(checks, "", root, "avatar_url", "string")
    check_field(checks, "", root, "corp_id", "string")
    check_field(checks, "", root, "corp_name", "string")
    return root


def verify_capabilities(step: Step, payload: Any) -> dict[str, Any]:
    root = need_object(step, payload)
    if root is None:
        return {}
    checks = step.checks
    profile = check_field(checks, "", root, "profile", "string", non_empty=True)
    check_field(checks, "", root, "stable_ids", "boolean")
    check_field(checks, "", root, "per_message_ts", "boolean")
    check_field(checks, "", root, "history_backfill", "string", enum=HISTORY_BACKFILL)
    check_field(
        checks,
        "",
        root,
        "file_original",
        "boolean",
        hint="contract 1.2 freezes this as bool; a 'maybe' answer means the contract needs a value-set change (spike 3)",
    )
    check_field(checks, "", root, "send_receipt", "boolean")
    check_field(checks, "", root, "quote_reply", "boolean")
    check_field(checks, "", root, "mentions", "boolean")
    check_field(checks, "", root, "contacts", "string", enum=CONTACTS_MODES)
    check_field(checks, "", root, "group_members", "boolean")

    if isinstance(profile, str) and profile not in ("bridge", "uia"):
        step.notes.append(
            "profile=%r is neither 'bridge' nor 'uia' (design 4.5 examples); confirm the executor profile with spike 5"
            % profile
        )
    if root.get("stable_ids") is False:
        step.notes.append(
            "stable_ids=false: Relay must refuse start-by-id and may only derive chat ids from conversation data"
        )
    if root.get("send_receipt") is False:
        step.notes.append(
            "send_receipt=false: Relay falls back to content-window dedupe; the send probe below treats id mismatch as expected"
        )
    if root.get("per_message_ts") is False:
        step.notes.append(
            "per_message_ts=false: Relay ignores ts for ordering and uses ingest time (spike 2)"
        )
    if root.get("file_original") is False:
        step.notes.append(
            "file_original=false: Relay should keep attachments lazy but mark downloads as degraded (spike 3)"
        )
    return root


def verify_conversation_item(step: Step, item: Any, path: str) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        step.checks.append(Check(path, "object", _describe(item), False, "conversation item must be an object"))
        return None
    checks = step.checks
    check_field(checks, path, item, "chat_id", "string", non_empty=True, max_len=MAX_ID_CHARS)
    check_field(checks, path, item, "chat_type", "string", enum=CHAT_TYPES)
    check_field(checks, path, item, "title", "string")
    check_field(checks, path, item, "last_msg_at", "string", nullable=True, ts=True)
    check_field(checks, path, item, "unread", "integer")
    check_non_negative(checks, path, item, "unread")
    return item


def verify_conversations(step: Step, payload: Any) -> list[dict[str, Any]]:
    root = need_object(step, payload)
    if root is None:
        return []
    checks = step.checks
    items = check_field(checks, "", root, "items", "array")
    check_field(checks, "", root, "next_cursor", "string", nullable=True)
    rows: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    if len(items) > MAX_ITEMS:
        step.notes.append(
            "items has %d entries; only the first %d were field-checked" % (len(items), MAX_ITEMS)
        )
    for index, item in enumerate(items[:MAX_ITEMS]):
        checked = verify_conversation_item(step, item, "items[%d]" % index)
        if checked is not None:
            rows.append(checked)
    chat_ids = [row["chat_id"] for row in rows if isinstance(row.get("chat_id"), str)]
    duplicates = sorted({chat_id for chat_id in chat_ids if chat_ids.count(chat_id) > 1})
    checks.append(
        Check(
            "items[].chat_id",
            "unique chat_id per conversation",
            "%d duplicate(s)" % len(duplicates) if duplicates else "all unique",
            not duplicates,
            "duplicate chat_id would create duplicate Relay sessions",
        )
    )
    return rows


def verify_resource(step: Step, resource: Any, path: str) -> dict[str, Any] | None:
    if not isinstance(resource, dict):
        step.checks.append(Check(path, "object", _describe(resource), False, "resource item must be an object"))
        return None
    checks = step.checks
    check_field(checks, path, resource, "resource_id", "string", non_empty=True, max_len=MAX_ID_CHARS)
    check_field(checks, path, resource, "kind", "string", enum=RESOURCE_KINDS)
    check_field(checks, path, resource, "filename", "string")
    check_field(checks, path, resource, "size", "integer")
    check_field(checks, path, resource, "mime", "string")
    return resource


def verify_message(step: Step, item: Any, path: str) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        step.checks.append(Check(path, "object", _describe(item), False, "message item must be an object"))
        return None
    checks = step.checks
    msg_id = check_field(
        checks, path, item, "msg_id", "string", non_empty=True, max_len=MAX_ID_CHARS
    )
    check_field(checks, path, item, "chat_id", "string", non_empty=True, max_len=MAX_ID_CHARS)
    check_field(checks, path, item, "chat_type", "string", enum=CHAT_TYPES)
    check_field(
        checks, path, item, "sender_id", "string", non_empty=True, max_len=MAX_SENDER_CHARS
    )
    check_field(checks, path, item, "sender_name", "string")
    check_field(checks, path, item, "is_self", "boolean")
    check_field(checks, path, item, "type", "string", enum=MESSAGE_TYPES)
    check_field(checks, path, item, "text", "string", nullable=True)
    check_field(checks, path, item, "ts", "string", non_empty=True, ts=True)
    check_field(checks, path, item, "ts_precision", "string", enum=TS_PRECISIONS)
    resources = check_field(checks, path, item, "resources", "array")
    check_field(checks, path, item, "raw", "object")
    if isinstance(msg_id, str) and not msg_id.startswith("sc:"):
        checks.append(
            Check(
                "%s.msg_id" % path,
                "msg_id starts with sc:",
                _describe(msg_id),
                False,
                "hard constraint 1.2 / trap 3: aibot uses bare msgid, a shared key causes duplicate messages",
            )
        )
    if isinstance(resources, list):
        for index, resource in enumerate(resources[:MAX_ITEMS]):
            verify_resource(step, resource, "%s.resources[%d]" % (path, index))
    return item


def verify_messages_page(
    step: Step, payload: Any, requested_chat_id: str
) -> list[dict[str, Any]]:
    root = need_object(step, payload)
    if root is None:
        return []
    checks = step.checks
    items = check_field(checks, "", root, "items", "array")
    check_field(checks, "", root, "next_cursor", "string", nullable=True)
    rows: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    if len(items) > MAX_ITEMS:
        step.notes.append(
            "items has %d entries; only the first %d were field-checked" % (len(items), MAX_ITEMS)
        )
    for index, item in enumerate(items[:MAX_ITEMS]):
        checked = verify_message(step, item, "items[%d]" % index)
        if checked is not None:
            rows.append(checked)
    if rows:
        mismatched = [row for row in rows if row.get("chat_id") != requested_chat_id]
        checks.append(
            Check(
                "items[].chat_id",
                "all messages belong to the requested chat_id",
                "%d/%d mismatch" % (len(mismatched), len(rows)),
                not mismatched,
            )
        )
    ids = [row["msg_id"] for row in rows if isinstance(row.get("msg_id"), str)]
    duplicates = sorted({msg_id for msg_id in ids if ids.count(msg_id) > 1})
    checks.append(
        Check(
            "items[].msg_id",
            "unique msg_id within one page",
            "%d duplicate(s)" % len(duplicates) if duplicates else "all unique",
            not duplicates,
            "duplicate ids would collapse distinct messages under the Relay unique constraint",
        )
    )
    return rows


def verify_contacts(step: Step, payload: Any) -> list[dict[str, Any]]:
    root = need_object(step, payload)
    if root is None:
        return []
    checks = step.checks
    items = check_field(checks, "", root, "items", "array")
    check_optional_field(checks, "", root, "next_cursor", "string", nullable=True)
    if "next_cursor" not in root:
        step.notes.append(
            "contacts response has no next_cursor (contract 1.1 pagination says paged responses carry it; 1.2 example omits it)"
        )
    rows: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    for index, item in enumerate(items[:MAX_ITEMS]):
        path = "items[%d]" % index
        if not isinstance(item, dict):
            step.checks.append(Check(path, "object", _describe(item), False, "contact item must be an object"))
            continue
        check_field(step.checks, path, item, "userid", "string", non_empty=True, max_len=MAX_SENDER_CHARS)
        check_field(step.checks, path, item, "name", "string")
        check_field(step.checks, path, item, "kind", "string", enum=CONTACT_KINDS)
        check_field(step.checks, path, item, "avatar_url", "string")
        rows.append(item)
    if not rows and root.get("items") == []:
        step.notes.append("contacts list is empty; this is valid when capabilities.contacts is 'none' or derived")
    return rows


def verify_members(step: Step, payload: Any, chat_type: str | None) -> list[dict[str, Any]]:
    root = need_object(step, payload)
    if root is None:
        return []
    checks = step.checks
    items = check_field(checks, "", root, "items", "array")
    rows: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    for index, item in enumerate(items[:MAX_ITEMS]):
        path = "items[%d]" % index
        if not isinstance(item, dict):
            step.checks.append(Check(path, "object", _describe(item), False, "member item must be an object"))
            continue
        check_field(step.checks, path, item, "userid", "string", non_empty=True, max_len=MAX_SENDER_CHARS)
        check_field(step.checks, path, item, "name", "string")
        rows.append(item)
    if chat_type == "group" and not rows:
        step.notes.append("group conversation returned an empty member list; check capabilities.group_members")
    return rows


def verify_send_response(step: Step, payload: Any) -> dict[str, Any]:
    root = need_object(step, payload)
    if root is None:
        return {}
    checks = step.checks
    receipt_id = check_field(checks, "", root, "msg_id", "string", non_empty=True, max_len=MAX_ID_CHARS)
    if isinstance(receipt_id, str) and not receipt_id.startswith("sc:"):
        checks.append(
            Check(
                "msg_id",
                "msg_id starts with sc:",
                _describe(receipt_id),
                False,
                "contract 1.2 hard constraint",
            )
        )
    check_field(checks, "", root, "ts", "string", non_empty=True, ts=True)
    check_field(checks, "", root, "quote_applied", "boolean")
    return root


# --------------------------------------------------------------------------- #
# id-shape analysis (spike 1 / spike 4 evidence)
# --------------------------------------------------------------------------- #


def _is_display_like(chat_id: str, title: str) -> bool:
    return bool(chat_id == title and chat_id) or bool(CJK_RE.search(chat_id)) or bool(re.search(r"\s", chat_id))


def _prefix_hint(chat_id: str) -> str:
    if chat_id.startswith("sc:"):
        return "relay-namespace(sc:)"
    if chat_id.startswith("wr"):
        return "encrypted-wecom-like(wr...)"
    if chat_id.startswith(("wo", "wm")):
        return "encrypted-wecom-like(wo/wm...)"
    if ID_RE.match(chat_id):
        return "opaque-token"
    return "display-name-like"


def analyze_chat_ids(step: Step, conversations: list[dict[str, Any]]) -> dict[str, Any]:
    samples: list[dict[str, Any]] = []
    sc_prefixed = 0
    stable_like = 0
    display_like = 0
    for conversation in conversations[:MAX_ITEMS]:
        chat_id = conversation.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id:
            continue
        title = conversation.get("title") if isinstance(conversation.get("title"), str) else ""
        display = _is_display_like(chat_id, title)
        sc = chat_id.startswith("sc:")
        stable = (not display) and bool(ID_RE.match(chat_id)) and len(chat_id) <= MAX_ID_CHARS
        sc_prefixed += int(sc)
        display_like += int(display)
        stable_like += int(stable)
        if len(samples) < 10:
            samples.append(
                {
                    "chat_id": chat_id,
                    "chat_type": conversation.get("chat_type"),
                    "title": title,
                    "sc_prefix": sc,
                    "stable_like": stable,
                    "prefix_hint": _prefix_hint(chat_id),
                }
            )
    checked = sum(
        1
        for conversation in conversations[:MAX_ITEMS]
        if isinstance(conversation.get("chat_id"), str) and conversation["chat_id"]
    )
    if checked == 0:
        verdict = "no-data"
    elif display_like == checked:
        verdict = "display-name-like"
    elif sc_prefixed == checked:
        verdict = "sc-prefixed-namespace"
    elif stable_like == checked:
        verdict = "opaque-stable-id"
    else:
        verdict = "mixed"

    notes: list[str] = []
    if sc_prefixed:
        notes.append(
            "chat_id carries an sc: prefix: personal namespace is separated from aibot chatid; compare with aibot ids for spike 1"
        )
    if display_like:
        notes.append(
            "at least one chat_id equals its title or is display-shaped: stable_ids=false is likely; start-by-id must stay blocked"
        )
    if samples and not sc_prefixed and not display_like:
        notes.append(
            "chat_ids look opaque: compare them with the aibot chatid namespace (messages.platform_chat_id of aibot rows) for spike 1"
        )
    if not samples:
        notes.append("no conversations available; chat_id shape cannot be recorded")
    for note in notes:
        step.notes.append(note)

    return {
        "count": len(conversations),
        "checked": checked,
        "sc_prefixed_count": sc_prefixed,
        "stable_like_count": stable_like,
        "display_like_count": display_like,
        "verdict": verdict,
        "samples": samples,
        "notes": notes,
    }


def analyze_msg_ids(
    step: Step, chat_id: str, first: list[dict[str, Any]], second: list[dict[str, Any]]
) -> dict[str, Any]:
    ids_first = [message.get("msg_id") for message in first if isinstance(message.get("msg_id"), str)]
    ids_second = [message.get("msg_id") for message in second if isinstance(message.get("msg_id"), str)]
    set_first = set(ids_first)
    set_second = set(ids_second)
    disappeared = sorted(set_first - set_second)
    new_ids = sorted(set_second - set_first)
    duplicates = sorted(
        {msg_id for msg_id in ids_first if ids_first.count(msg_id) > 1}
        | {msg_id for msg_id in ids_second if ids_second.count(msg_id) > 1}
    )
    page_full = len(ids_second) >= READ_LIMIT
    window_explained = bool(page_full and disappeared and len(disappeared) <= len(new_ids))
    stable = bool(ids_first) and (not disappeared or window_explained) and not duplicates

    second_format_bad = [
        msg_id for msg_id in ids_second if not msg_id.startswith("sc:") or len(msg_id) > MAX_ID_CHARS
    ]
    ts_precision_counts = Counter(
        message.get("ts_precision")
        for message in first + second
        if isinstance(message.get("ts_precision"), str)
    )
    ts_values = [message.get("ts") for message in first if isinstance(message.get("ts"), str)]
    distinct_ts = len(set(ts_values))
    samples = [
        {
            "msg_id": message.get("msg_id"),
            "ts": message.get("ts"),
            "ts_precision": message.get("ts_precision"),
        }
        for message in first[:3]
    ]

    if not ids_first:
        verdict = "insufficient-data"
    elif stable:
        verdict = "stable"
    else:
        verdict = "unstable"

    step.checks.append(
        Check(
            "msg_id.stability",
            "no previously seen msg_id disappears between two consecutive pulls (unless the 50-item window advanced)",
            "%d/%d stable, %d new, %d disappeared%s"
            % (
                len(set_first & set_second),
                len(ids_first),
                len(new_ids),
                len(disappeared),
                ", window effect" if window_explained else "",
            ),
            stable,
            "contract 1.2: msg_id is the idempotency key and must be stable across polls",
        )
    )
    step.checks.append(
        Check(
            "msg_id.duplicates",
            "no duplicate msg_id within one page",
            "%d duplicate(s)" % len(duplicates) if duplicates else "none",
            not duplicates,
        )
    )
    step.checks.append(
        Check(
            "msg_id.second_page_format",
            "second page msg_ids have sc: prefix and <=180 chars",
            "%d bad" % len(second_format_bad) if second_format_bad else "all ok",
            not second_format_bad,
            "hard constraint 1.2 / trap 3",
        )
    )

    notes: list[str] = []
    if ts_values and len(ts_values) > 1 and distinct_ts == 1:
        notes.append(
            "all %d first-page messages share one ts value: per-message timestamps are suspect (spike 2)"
            % len(ts_values)
        )
    if ts_precision_counts.get("batch"):
        notes.append(
            "ts_precision=batch observed: Relay drops platform_created_at for these messages (taskboard trap 7)"
        )
    if disappeared and window_explained:
        notes.append(
            "%d id(s) left the window because the 50-item page advanced; treated as a window effect, not instability"
            % len(disappeared)
        )
    for note in notes:
        step.notes.append(note)

    return {
        "chat_id": chat_id,
        "first_count": len(ids_first),
        "second_count": len(ids_second),
        "intersection": len(set_first & set_second),
        "disappeared_count": len(disappeared),
        "disappeared": disappeared[:10],
        "new_count": len(new_ids),
        "new_ids": new_ids[:10],
        "duplicates": duplicates[:10],
        "window_explained": window_explained,
        "stable": stable,
        "verdict": verdict,
        "ts_precision_counts": dict(ts_precision_counts),
        "ts_distinct": distinct_ts,
        "ts_samples": samples,
        "notes": notes,
    }


# --------------------------------------------------------------------------- #
# probe driver
# --------------------------------------------------------------------------- #


class Probe:
    def __init__(self, args: argparse.Namespace, token: str, base_url: str) -> None:
        self.args = args
        self.token = token
        self.base_url = base_url
        self.read_timeout = httpx.Timeout(args.timeout)
        self.send_timeout = httpx.Timeout(max(args.timeout, 30.0))
        self.client: httpx.AsyncClient | None = None

        self.steps: list[Step] = []
        self.timings: dict[str, float] = {}
        self.health: dict[str, Any] = {}
        self.self_payload: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.conversations: list[dict[str, Any]] = []
        self.target_chat_id: str | None = None
        self.target_chat_type: str | None = None
        self.chat_id_shape: dict[str, Any] = {
            "count": 0,
            "checked": 0,
            "verdict": "not-probed",
            "samples": [],
            "notes": [],
        }
        self.msg_id_stability: dict[str, Any] = {
            "verdict": "not-probed",
            "notes": [],
        }
        self.send_receipt: bool | None = None
        self.send_detail: dict[str, Any] = {
            "tested": False,
            "value": None,
            "note": "run with --send --chat-id <id> --text <text> to measure receipt consistency (spike 4)",
        }
        self.logged_in: bool | None = None
        self.early_stop_reason: str | None = None
        self.unreachable: str | None = None

    # -------------------------------------------------------------- transport

    async def _fetch(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: httpx.Timeout | None = None,
    ) -> FetchResult:
        if self.client is None:  # pragma: no cover - defensive
            raise Unreachable("HTTP client not initialised")
        started = time.perf_counter()
        try:
            response = await self.client.request(
                method,
                path,
                params=params,
                json=json_body,
                timeout=timeout or self.read_timeout,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return FetchResult(
                latency_ms=_ms(started),
                transport_error="connect failed: %s" % exc,
                unreachable=True,
            )
        except httpx.TimeoutException as exc:
            return FetchResult(latency_ms=_ms(started), transport_error="read timeout: %s" % exc)
        except httpx.HTTPError as exc:
            return FetchResult(latency_ms=_ms(started), transport_error="transport error: %s" % exc)
        latency = _ms(started)
        payload: Any = None
        json_error: str | None = None
        try:
            payload = response.json()
        except ValueError:
            body = response.text[:200].replace("\n", " ")
            json_error = "non-JSON body: %r" % body
        return FetchResult(
            status=response.status_code,
            latency_ms=latency,
            payload=payload,
            json_error=json_error,
        )

    async def _request_step(
        self,
        step: Step,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: httpx.Timeout | None = None,
    ) -> tuple[Any, FetchResult]:
        fetch = await self._fetch(
            step.method, step.path, params=params, json_body=json_body, timeout=timeout
        )
        if fetch.unreachable:
            raise Unreachable(fetch.transport_error or "unreachable")
        step.status = fetch.status
        step.latency_ms = fetch.latency_ms
        if fetch.transport_error:
            step.error = fetch.transport_error
            step.checks.append(
                Check("HTTP", "a response from the bridge", fetch.transport_error, False)
            )
            return None, fetch
        if fetch.json_error:
            step.error = "response is not JSON"
            step.checks.append(
                Check("body", "JSON object", fetch.json_error, False, "contract 1.1 requires JSON")
            )
            return None, fetch
        if fetch.status != 200:
            verify_error_envelope(step, fetch.payload)
            step.checks.append(
                Check(
                    "HTTP status",
                    "200",
                    "HTTP %s" % fetch.status,
                    False,
                    _status_hint(fetch.status),
                )
            )
            return None, fetch
        return fetch.payload, fetch

    # ---------------------------------------------------------------- helpers

    def _new_step(self, step_id: str, method: str, path: str) -> Step:
        step = Step(step_id=step_id, method=method, path=path)
        self.steps.append(step)
        return step

    def _skip_reason(self, *, needs_login: bool = True) -> str | None:
        if self.early_stop_reason:
            return self.early_stop_reason
        if needs_login and self.logged_in is False:
            return "health.logged_in=false: log the WeCom client in on the channel machine and rerun"
        return None

    @staticmethod
    def _mark_skip(step: Step, reason: str, kind: str = "precondition") -> None:
        step.skip_kind = kind
        step.notes.append("skipped: " + reason)

    def _set_early_stop(self, step: Step) -> None:
        if step.status in (401, 403):
            self.early_stop_reason = (
                "health returned HTTP %d (bad X-Relay-Token?); fix --token / BRIDGE_TOKEN and rerun"
                % step.status
            )
        elif step.status == 404:
            self.early_stop_reason = (
                "health returned HTTP 404: --base-url probably does not point at the bridge root (paths start with /v1)"
            )

    # ---------------------------------------------------------------- steps

    async def probe_health(self) -> None:
        step = self._new_step("health", "GET", "/v1/health")
        payload, fetch = await self._request_step(step)
        if fetch.latency_ms:
            self.timings["health"] = fetch.latency_ms
        if payload is None:
            self._set_early_stop(step)
            return
        self.health = verify_health(step, payload)
        logged_in = self.health.get("logged_in")
        self.logged_in = logged_in if isinstance(logged_in, bool) else None
        if self.logged_in is False:
            step.notes.append(
                "logged_in=false: /v1/self and all data endpoints will be skipped; scan the QR code in the client and rerun"
            )
        self._set_early_stop(step)

    async def probe_self(self) -> None:
        step = self._new_step("self", "GET", "/v1/self")
        reason = self._skip_reason()
        if reason:
            self._mark_skip(step, reason)
            return
        payload, fetch = await self._request_step(step)
        self.timings["self"] = fetch.latency_ms
        if payload is None:
            return
        self.self_payload = verify_self(step, payload)
        if isinstance(self.self_payload.get("userid"), str) and self.self_payload["userid"]:
            step.notes.append(
                "self userid resolved; Relay compares sender_id against it to classify outbound messages"
            )

    async def probe_capabilities(self) -> None:
        step = self._new_step("capabilities", "GET", "/v1/capabilities")
        reason = self._skip_reason(needs_login=False)
        if reason:
            self._mark_skip(step, reason)
            return
        payload, fetch = await self._request_step(step)
        self.timings["capabilities"] = fetch.latency_ms
        if payload is None:
            return
        self.capabilities = verify_capabilities(step, payload)

    async def probe_conversations(self) -> None:
        step = self._new_step("conversations", "GET", "/v1/conversations")
        reason = self._skip_reason()
        if reason:
            self._mark_skip(step, reason)
            return
        # `since` is intentionally omitted for the baseline probe: the P1 goal is
        # to observe the newest conversations, not an incremental window.
        payload, fetch = await self._request_step(step, params={"limit": READ_LIMIT})
        self.timings["conversations"] = fetch.latency_ms
        if payload is None:
            return
        self.conversations = verify_conversations(step, payload)
        self.chat_id_shape = analyze_chat_ids(step, self.conversations)
        if not self.conversations:
            step.notes.append(
                "no conversations returned; messages/members probing will be skipped (create one chat message and rerun)"
            )

    async def _pull_messages(
        self, step: Step, chat_id: str, *, first_attempt: bool
    ) -> tuple[list[dict[str, Any]], bool]:
        payload, fetch = await self._request_step(
            step, params={"chat_id": chat_id, "limit": READ_LIMIT}
        )
        if first_attempt:
            self.timings["messages"] = fetch.latency_ms
        if payload is None:
            return [], False
        return verify_messages_page(step, payload, chat_id), True

    async def _pull_messages_second(
        self, chat_id: str
    ) -> tuple[list[dict[str, Any]], str | None]:
        fetch = await self._fetch(
            "GET", "/v1/messages", params={"chat_id": chat_id, "limit": READ_LIMIT}
        )
        self.timings["messages_second"] = fetch.latency_ms
        if fetch.unreachable:
            raise Unreachable(fetch.transport_error or "unreachable")
        if fetch.transport_error:
            return [], fetch.transport_error
        if fetch.json_error:
            return [], fetch.json_error
        if fetch.status != 200:
            return [], "HTTP %s" % fetch.status
        if not isinstance(fetch.payload, dict):
            return [], "response root is not a JSON object"
        items = fetch.payload.get("items")
        if not isinstance(items, list):
            return [], "items is not an array"
        return [item for item in items if isinstance(item, dict)], None

    async def probe_messages(self) -> None:
        step = self._new_step("messages", "GET", "/v1/messages")
        reason = self._skip_reason()
        if reason:
            self._mark_skip(step, reason)
            return
        candidates = [
            conversation
            for conversation in self.conversations
            if isinstance(conversation.get("chat_id"), str) and conversation["chat_id"]
        ]
        if not candidates:
            self._mark_skip(
                step,
                "no chat_id available (empty /v1/conversations); msg_id stability cannot be measured",
                kind="no-data",
            )
            self.msg_id_stability = {
                "verdict": "not-probed",
                "notes": ["no conversation available for /v1/messages"],
            }
            return

        target = candidates[0]
        messages, request_ok = await self._pull_messages(
            step, str(target["chat_id"]), first_attempt=True
        )
        index = 1
        while request_ok and not messages and index < min(len(candidates), MAX_FALLBACK_CONVERSATIONS):
            fallback = candidates[index]
            step.notes.append(
                "conversation[%d] (%r) returned no messages; probing conversation[%d] (%r)"
                % (index - 1, target.get("chat_id"), index, fallback.get("chat_id"))
            )
            index += 1
            step.checks.clear()
            target = fallback
            messages, request_ok = await self._pull_messages(
                step, str(target["chat_id"]), first_attempt=False
            )
        self.target_chat_id = str(target["chat_id"])
        self.target_chat_type = (
            target.get("chat_type") if isinstance(target.get("chat_type"), str) else None
        )
        if not messages:
            step.notes.append(
                "no messages found in the first %d conversation(s); responses were field-checked but msg_id stability was not measured"
                % index
            )
            self.msg_id_stability = {
                "verdict": "not-probed",
                "notes": ["all candidate conversations returned an empty items array"],
            }
            return

        second, second_error = await self._pull_messages_second(self.target_chat_id)
        if second_error:
            step.checks.append(
                Check(
                    "msg_id.stability",
                    "second consecutive pull of the same chat_id",
                    "failed: " + second_error,
                    False,
                    "msg_id stability could not be measured because the second read failed",
                )
            )
            self.msg_id_stability = {
                "verdict": "not-probed",
                "notes": [second_error],
            }
            return
        self.msg_id_stability = analyze_msg_ids(step, self.target_chat_id, messages, second)

    async def probe_contacts(self) -> None:
        step = self._new_step("contacts", "GET", "/v1/contacts")
        reason = self._skip_reason()
        if reason:
            self._mark_skip(step, reason)
            return
        payload, fetch = await self._request_step(step, params={"limit": 200})
        self.timings["contacts"] = fetch.latency_ms
        if payload is None:
            return
        rows = verify_contacts(step, payload)
        if rows and self.capabilities.get("contacts") == "none":
            step.notes.append(
                "capabilities.contacts='none' but /v1/contacts returned %d rows; capability contradicts the endpoint"
                % len(rows)
            )

    async def probe_members(self) -> None:
        step = self._new_step("members", "GET", "/v1/conversations/{chat_id}/members")
        reason = self._skip_reason()
        if reason:
            self._mark_skip(step, reason)
            return
        if not self.conversations:
            self._mark_skip(
                step,
                "no chat_id available (empty /v1/conversations)",
                kind="no-data",
            )
            return
        conversation = self.conversations[0]
        chat_id = conversation.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id:
            self._mark_skip(step, "first conversation has no usable chat_id", kind="no-data")
            return
        step.path = "/v1/conversations/%s/members" % quote(chat_id, safe="")
        payload, fetch = await self._request_step(step)
        self.timings["members"] = fetch.latency_ms
        if payload is None:
            return
        chat_type = conversation.get("chat_type") if isinstance(conversation.get("chat_type"), str) else None
        rows = verify_members(step, payload, chat_type)
        if rows and self.capabilities.get("group_members") is False:
            step.notes.append(
                "capabilities.group_members=false but members were returned; capability contradicts the endpoint"
            )

    def _infer_chat_type(self, chat_id: str) -> str | None:
        for conversation in self.conversations:
            if conversation.get("chat_id") == chat_id:
                chat_type = conversation.get("chat_type")
                if chat_type in CHAT_TYPES:
                    return chat_type
        return None

    async def probe_send(self) -> None:
        step = self._new_step("send", "POST", "/v1/send")
        reason = self._skip_reason()
        if reason:
            self._mark_skip(step, reason)
            return
        args = self.args
        chat_type = args.chat_type or self._infer_chat_type(args.chat_id) or "direct"
        client_msg_id = "p1-probe-" + uuid.uuid4().hex[:12]
        body = {
            "chat_id": args.chat_id,
            "chat_type": chat_type,
            "text": args.text,
            "client_msg_id": client_msg_id,
        }
        started = time.perf_counter()
        fetch = await self._fetch("POST", "/v1/send", json_body=body, timeout=self.send_timeout)
        if fetch.unreachable:
            raise Unreachable(fetch.transport_error or "unreachable")
        step.status = fetch.status
        step.latency_ms = fetch.latency_ms
        self.timings["send"] = fetch.latency_ms
        detail: dict[str, Any] = {
            "tested": True,
            "value": None,
            "client_msg_id": client_msg_id,
            "chat_id": args.chat_id,
            "chat_type": chat_type,
            "send_status": fetch.status,
            "send_ms": round(fetch.latency_ms, 3),
            "receipt_msg_id": None,
            "echo_found": None,
            "echo_ms": None,
            "echo_after_send_ms": None,
            "read_attempts": 0,
            "content_match_msg_ids": [],
            "expected_capability": self.capabilities.get("send_receipt"),
            "notes": [],
        }

        def _finish(value: bool | None) -> None:
            detail["value"] = value
            self.send_receipt = value
            self.send_detail = detail
            if value is None:
                self.send_detail["notes"].append("send response unusable; receipt consistency unmeasured")

        if fetch.transport_error:
            step.error = fetch.transport_error
            step.checks.append(Check("send.response", "a response from the bridge", fetch.transport_error, False))
            _finish(None)
            return
        if fetch.json_error:
            step.error = "send response is not JSON"
            step.checks.append(Check("body", "JSON object", fetch.json_error, False))
            _finish(None)
            return
        if fetch.status != 200:
            verify_error_envelope(step, fetch.payload)
            step.checks.append(
                Check(
                    "HTTP status",
                    "200",
                    "HTTP %s" % fetch.status,
                    False,
                    _status_hint(fetch.status),
                )
            )
            detail["error"] = "HTTP %s" % fetch.status
            _finish(False)
            return

        root = verify_send_response(step, fetch.payload)
        receipt_id = root.get("msg_id") if isinstance(root, dict) else None
        detail["receipt_msg_id"] = receipt_id
        detail["quote_applied"] = root.get("quote_applied") if isinstance(root, dict) else None
        if not isinstance(receipt_id, str) or not receipt_id:
            _finish(False)
            return

        deadline = time.monotonic() + max(0.0, float(args.send_wait))
        attempts = 0
        found: dict[str, Any] | None = None
        echo_ms: float | None = None
        last_items: list[dict[str, Any]] = []
        while True:
            attempts += 1
            page = await self._fetch(
                "GET",
                "/v1/messages",
                params={"chat_id": args.chat_id, "limit": READ_LIMIT},
            )
            if page.unreachable:
                raise Unreachable(page.transport_error or "unreachable")
            if page.transport_error or page.json_error or page.status != 200:
                step.checks.append(
                    Check(
                        "send.echo_read",
                        "GET /v1/messages for the sent chat_id",
                        page.transport_error or page.json_error or "HTTP %s" % page.status,
                        False,
                        "read-back failed; receipt consistency cannot be measured",
                    )
                )
                _finish(False)
                return
            payload = page.payload
            rows = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                step.checks.append(
                    Check("send.echo_read", "items array", _describe(payload), False)
                )
                _finish(False)
                return
            last_items = [row for row in rows if isinstance(row, dict)]
            for row in last_items:
                if row.get("msg_id") == receipt_id:
                    found = row
                    echo_ms = (time.perf_counter() - started) * 1000.0
                    break
            if found is not None or time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(0.5, max(0.01, deadline - time.monotonic())))

        content_matches = [
            row.get("msg_id")
            for row in last_items
            if row.get("msg_id") != receipt_id
            and row.get("text") == args.text
            and row.get("is_self") is True
            and isinstance(row.get("msg_id"), str)
        ]
        matched = found is not None
        detail.update(
            {
                "echo_found": matched,
                "echo_ms": round(echo_ms, 3) if echo_ms is not None else None,
                "echo_after_send_ms": round(max(0.0, echo_ms - fetch.latency_ms), 3)
                if echo_ms is not None
                else None,
                "read_attempts": attempts,
                "read_page_size": len(last_items),
                "content_match_msg_ids": content_matches[:5],
            }
        )

        capability = self.capabilities.get("send_receipt")
        if matched:
            step.checks.append(
                Check(
                    "send_receipt.consistency",
                    "read-back msg_id equals the /v1/send msg_id",
                    "matched after %.0f ms (%d read(s))" % (echo_ms or 0.0, attempts),
                    True,
                )
            )
            if capability is False:
                step.notes.append(
                    "capabilities.send_receipt=false but the receipt id matched; spike 4 may allow promoting it to true"
                )
            _finish(True)
        elif capability is False:
            step.checks.append(
                Check(
                    "send_receipt.consistency",
                    "declared send_receipt=false tolerates a different/missing read-back id",
                    "not matched within %.1fs (%d read(s)); %d same-text message(s) carried other ids"
                    % (args.send_wait, attempts, len(content_matches)),
                    True,
                )
            )
            _finish(False)
        else:
            step.checks.append(
                Check(
                    "send_receipt.consistency",
                    "read-back msg_id equals the /v1/send msg_id",
                    "not matched within %.1fs (%d read(s)); %d same-text message(s) carried other ids"
                    % (args.send_wait, attempts, len(content_matches)),
                    False,
                    "capabilities.send_receipt is not false, so a different read-back id is a contract violation",
                )
            )
            _finish(False)
        if content_matches:
            detail["notes"].append(
                "echo content read back under different msg_id(s): "
                + ", ".join(str(msg_id) for msg_id in content_matches[:3])
            )

    # ------------------------------------------------------------------ run

    async def run(self) -> dict[str, Any]:
        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers={"X-Relay-Token": self.token, "Accept": "application/json"},
            timeout=self.read_timeout,
            follow_redirects=True,
        ) as client:
            self.client = client
            try:
                await self.probe_health()
                await self.probe_self()
                await self.probe_capabilities()
                await self.probe_conversations()
                await self.probe_messages()
                await self.probe_contacts()
                await self.probe_members()
                if self.args.send:
                    await self.probe_send()
            except Unreachable as exc:
                self.unreachable = str(exc)
                if self.steps and self.steps[-1].skip_kind is None:
                    self.steps[-1].error = "unreachable: %s" % exc
                    self.steps[-1].notes.append("probe aborted: the bridge became unreachable during this step")
        return self.build_report()

    def build_report(self) -> dict[str, Any]:
        steps = self.steps
        checks = [check for step in steps for check in step.checks]
        failed_checks = [check for check in checks if not check.ok]
        failed_steps = [step for step in steps if step.skip_kind is None and not step.ok]
        precondition_skips = [step for step in steps if step.skip_kind == "precondition"]
        data_skips = [step for step in steps if step.skip_kind == "no-data"]
        expected_steps = 7 + (1 if self.args.send else 0)

        if self.unreachable:
            exit_code = 2
            result = "unreachable"
        elif failed_checks or failed_steps or precondition_skips:
            exit_code = 1
            result = "fail" if (failed_checks or failed_steps) else "incomplete"
        else:
            exit_code = 0
            result = "pass"

        incomplete = bool(precondition_skips or data_skips) or self.unreachable is not None
        summary = {
            "result": result,
            "exit_code": exit_code,
            "steps_expected": expected_steps,
            "steps_total": len(steps),
            "steps_passed": sum(1 for step in steps if step.ok),
            "steps_failed": len(failed_steps),
            "steps_skipped": len(precondition_skips) + len(data_skips),
            "checks_total": len(checks),
            "checks_passed": len(checks) - len(failed_checks),
            "checks_failed": len(failed_checks),
            "notes": sum(len(step.notes) for step in steps),
            "incomplete": incomplete,
            "unreachable": self.unreachable is not None,
            "data_skips": len(data_skips),
            "precondition_skips": len(precondition_skips),
        }
        report: dict[str, Any] = {
            "probe": {
                "name": "wecom_bridge_probe",
                "version": PROBE_VERSION,
                "generated_at": _iso_now(),
            },
            "target": {
                "base_url": self.base_url,
                "token_hint": mask_token(self.token),
            },
            "settings": {
                "timeout_seconds": self.args.timeout,
                "send_timeout_seconds": max(self.args.timeout, 30.0),
                "send_wait_seconds": self.args.send_wait,
                "read_limit": READ_LIMIT,
                "send_requested": bool(self.args.send),
            },
            "preconditions": {
                "logged_in": self.logged_in,
                "early_stop_reason": self.early_stop_reason,
                "unreachable": self.unreachable,
            },
            "self": {
                "userid": self.self_payload.get("userid"),
                "name": self.self_payload.get("name"),
                "corp_id": self.self_payload.get("corp_id"),
                "corp_name": self.self_payload.get("corp_name"),
            },
            "capabilities": dict(self.capabilities),
            "steps": [step.as_dict() for step in steps],
            "timings_ms": {
                key: round(value, 3)
                for key, value in self.timings.items()
                if value is not None
            },
            "chat_id_shape": self.chat_id_shape,
            "msg_id_stability": self.msg_id_stability,
            "send_receipt": self.send_receipt,
            "send_receipt_detail": self.send_detail,
            "summary": summary,
            "ok": exit_code == 0,
        }
        return report


def _status_hint(status: int | None) -> str:
    if status in (401, 403):
        return "check --token / X-Relay-Token; 401 logged_out means the WeCom client needs a QR login"
    if status == 429:
        return "rate limited; wait and retry (contract 1.3)"
    if status and status >= 500:
        return "bridge-side failure; read the bridge log on the channel machine"
    if status == 404:
        return "endpoint missing; confirm the bridge implements the frozen v1 contract"
    return "contract 1.1: successful responses use HTTP 200"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def mask_token(token: str) -> str:
    """Never leak the token: at most the first four characters plus an ellipsis."""
    if len(token) <= 8:
        return "..."
    return token[:4] + "..."


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def normalize_base_url(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return value.rstrip("/")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wecom_bridge_probe.py",
        description=(
            "Probe a running wecom-bridge sidecar against the frozen v1 contract "
            "(docs/wecom-p0-taskboard.md section 1.2) and record P1 spike evidence."
        ),
        epilog=(
            "Examples:\n"
            "  python scripts/wecom_bridge_probe.py --base-url http://127.0.0.1:8790 --token <token>\n"
            "  BRIDGE_TOKEN=<token> python scripts/wecom_bridge_probe.py --base-url http://127.0.0.1:8790 --json\n"
            "  python scripts/wecom_bridge_probe.py --base-url http://127.0.0.1:8790 --token <token> "
            "--send --chat-id zhangsan --text 'p1-spike-4'\n\n"
            "Exit codes: 0 = all checks passed; 1 = a contract check failed or a precondition "
            "prevented probing; 2 = bridge unreachable."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--base-url",
        required=True,
        metavar="URL",
        help="bridge root, e.g. http://127.0.0.1:8790 (paths are appended as /v1/...)",
    )
    parser.add_argument(
        "--token",
        default=None,
        metavar="TOKEN",
        help="value for the X-Relay-Token header; falls back to the BRIDGE_TOKEN environment variable",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print one machine-readable JSON document and nothing else on stdout",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        metavar="SECONDS",
        help="per-request read timeout (default 10.0, matching contract 1.1)",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="perform exactly one real POST /v1/send (requires --chat-id and --text); disabled by default",
    )
    parser.add_argument("--chat-id", default=None, metavar="CHAT_ID", help="target chat_id for --send")
    parser.add_argument(
        "--chat-type",
        choices=list(CHAT_TYPES),
        default=None,
        help="chat_type for --send; inferred from /v1/conversations when omitted",
    )
    parser.add_argument("--text", default=None, metavar="TEXT", help="text to send with --send")
    parser.add_argument(
        "--send-wait",
        type=float,
        default=15.0,
        metavar="SECONDS",
        help="how long to poll /v1/messages for the send receipt (default 15.0)",
    )
    parser.add_argument("--version", action="version", version="wecom_bridge_probe " + PROBE_VERSION)
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.send and not (args.chat_id and args.text):
        parser.error("--send requires both --chat-id and --text")
    if not args.send and (args.chat_id or args.text):
        parser.error("--chat-id/--text only make sense together with --send")
    if args.timeout <= 0:
        parser.error("--timeout must be greater than 0")
    if args.send_wait < 0:
        parser.error("--send-wait must be zero or greater")
    return args


def _out(text: Any = "") -> None:
    """Console-safe print: non-ASCII is escaped so redirected output stays valid ASCII."""
    print(str(text).encode("ascii", "backslashreplace").decode("ascii"))


def render_human(report: dict[str, Any]) -> None:
    _out("wecom-bridge P1 contract probe v%s" % report["probe"]["version"])
    _out("target   %s" % report["target"]["base_url"])
    _out("token    %s (masked)" % report["target"]["token_hint"])
    _out(
        "timeout  %.1fs read / %.1fs send / %.1fs send-wait"
        % (
            report["settings"]["timeout_seconds"],
            report["settings"]["send_timeout_seconds"],
            report["settings"]["send_wait_seconds"],
        )
    )
    _out()

    total = report["summary"]["steps_expected"]
    for index, step in enumerate(report["steps"], start=1):
        header = "[%d/%d] %-4s %-52s" % (index, total, step["method"], step["path"])
        if step["skipped"]:
            reason = step["notes"][0] if step["notes"] else "skipped"
            _out("%s SKIP  %s" % (header, reason))
            for note in step["notes"][1:]:
                _out("        NOTE  %s" % note)
            continue
        status = "HTTP %s" % step["status"] if step["status"] is not None else "no response"
        timing = "%.1f ms" % step["latency_ms"] if step["latency_ms"] is not None else "-"
        _out("%s %-4s %10s  %s" % (header, "PASS" if step["ok"] else "FAIL", timing, status))
        if step["error"]:
            _out("        ERROR %s" % step["error"])
        for check in step["checks"]:
            if check["ok"]:
                _out("        PASS  %-38s %s" % (check["field"], check["expected"]))
            else:
                suffix = ("  [" + check["hint"] + "]") if check["hint"] else ""
                _out(
                    "        FAIL  %-38s expected %s, got %s%s"
                    % (check["field"], check["expected"], check["actual"], suffix)
                )
        for note in step["notes"]:
            _out("        NOTE  %s" % note)

    _out()
    _out("--- observations ---")
    timings = report["timings_ms"]
    if timings:
        _out(
            "timings_ms     "
            + " ".join("%s=%.1f" % (key, value) for key, value in timings.items())
        )
    self_info = report.get("self") or {}
    if self_info.get("userid"):
        _out(
            "self           userid=%s name=%s corp_id=%s corp_name=%s"
            % (
                self_info.get("userid"),
                self_info.get("name"),
                self_info.get("corp_id"),
                self_info.get("corp_name"),
            )
        )
    shape = report["chat_id_shape"]
    sample = shape.get("samples")[0] if shape.get("samples") else {}
    if sample:
        _out(
            "chat_id_shape  count=%s first=%r chat_type=%s sc_prefix=%s stable_like=%s verdict=%s"
            % (
                shape.get("count"),
                sample.get("chat_id"),
                sample.get("chat_type"),
                sample.get("sc_prefix"),
                sample.get("stable_like"),
                shape.get("verdict"),
            )
        )
        _out(
            "               samples: "
            + ", ".join(
                "%r(%s,%s)" % (item.get("chat_id"), item.get("chat_type"), item.get("prefix_hint"))
                for item in shape.get("samples", [])[:5]
            )
        )
    else:
        _out("chat_id_shape  not-probed (%s)" % shape.get("verdict"))

    stability = report["msg_id_stability"]
    if stability.get("verdict") == "not-probed":
        _out("msg_id         not-probed")
    else:
        _out(
            "msg_id         chat=%r first=%s second=%s disappeared=%s new=%s duplicates=%s -> %s"
            % (
                stability.get("chat_id"),
                stability.get("first_count"),
                stability.get("second_count"),
                stability.get("disappeared_count"),
                stability.get("new_count"),
                len(stability.get("duplicates") or []),
                stability.get("verdict").upper(),
            )
        )
        if stability.get("ts_precision_counts"):
            _out(
                "               ts_precision=%s ts_distinct=%s/%s"
                % (
                    stability.get("ts_precision_counts"),
                    stability.get("ts_distinct"),
                    stability.get("first_count"),
                )
            )

    send = report["send_receipt_detail"]
    if not send.get("tested"):
        _out("send_receipt=not-tested (%s)" % send.get("note", "run with --send"))
    elif report["send_receipt"] is None:
        _out(
            "send_receipt=unmeasured (%s)"
            % "; ".join(send.get("notes") or ["send response was unusable"])
        )
    else:
        _out(
            "send_receipt=%s (echo %s ms after send, %s read(s), client_msg_id=%s)"
            % (
                "true" if report["send_receipt"] else "false",
                send.get("echo_after_send_ms"),
                send.get("read_attempts"),
                send.get("client_msg_id"),
            )
        )
        for note in send.get("notes") or []:
            _out("               NOTE %s" % note)

    _out()
    _out("--- summary ---")
    summary = report["summary"]
    _out(
        "steps    %d passed / %d failed / %d skipped (expected %d)"
        % (
            summary["steps_passed"],
            summary["steps_failed"],
            summary["steps_skipped"],
            summary["steps_expected"],
        )
    )
    _out(
        "checks   %d passed / %d failed"
        % (summary["checks_passed"], summary["checks_failed"])
    )
    _out("notes    %d advisory note(s)" % summary["notes"])
    if summary["result"] == "unreachable":
        _out("RESULT   UNREACHABLE (%s) -> exit 2" % (report["preconditions"].get("unreachable") or ""))
    elif summary["result"] == "fail":
        _out("RESULT   FAIL -> exit 1")
    elif summary["result"] == "incomplete":
        _out("RESULT   INCOMPLETE (precondition) -> exit 1")
    else:
        suffix = "  [incomplete: data-dependent steps skipped]" if summary["incomplete"] else ""
        _out("RESULT   PASS -> exit 0%s" % suffix)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    args = parse_args(argv)
    base_url = normalize_base_url(args.base_url)
    if base_url is None:
        print(
            "ERROR: --base-url must be an absolute http(s) URL, e.g. http://127.0.0.1:8790",
            file=sys.stderr,
        )
        return 2
    token = (args.token or os.environ.get("BRIDGE_TOKEN") or "").strip()
    if not token:
        print("ERROR: missing token: pass --token or set the BRIDGE_TOKEN environment variable", file=sys.stderr)
        return 2

    probe = Probe(args, token, base_url)
    try:
        report = asyncio.run(probe.run())
    except KeyboardInterrupt:  # pragma: no cover - interactive
        print("interrupted", file=sys.stderr)
        return 130
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        render_human(report)
    return int(report["summary"]["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
