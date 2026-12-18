"""Single source of truth for identifier characters.

The bridge validates the same kind of opaque id in three places:

* outbound — ids a driver returns (``chat_id`` / ``resource_id``) and the bridge
  then hands to Relay in a URL (``service.driver_id_problem``);
* inbound — ids Relay sends back (``service.validate_path_component``);
* the standalone probe script, which analyses id shapes and must accept what the
  bridge accepts.

Keeping one character set here avoids the previous trap where an inbound id was
accepted but the same id was rejected outbound (a real WeCom group id like
``12345678@chatroom``). The set only excludes characters that are dangerous in a
path segment or a header: ``/``, ``\\``, whitespace, control bytes and NUL.
``@``/``$`` are ordinary URL path characters, so they are allowed.

This module is deliberately dependency-free (``re`` only): the probe imports it
without pulling FastAPI into a machine that only has ``httpx``.
"""
from __future__ import annotations

import re

#: Contract maximum for a driver-visible identifier (chat_id / resource_id).
MAX_ID_LEN = 180
#: Regex character-class body shared by every identifier validator.
ID_CHARSET = "A-Za-z0-9_.:@$-"
#: One or more allowed characters. Used with ``fullmatch``.
ID_RE = re.compile(rf"[{ID_CHARSET}]+")
#: Public ``msg_id`` shape (``sc:`` + at most 176 allowed characters).
SAFE_MSG_ID_RE = re.compile(rf"sc:[{ID_CHARSET}]{{1,176}}")


def is_safe_id(value: str | None, *, max_len: int = MAX_ID_LEN) -> bool:
    """True when ``value`` is a non-empty, addressable opaque identifier.

    ``..`` is rejected explicitly even though ``.`` itself is allowed: it is the
    only path-traversal fragment that survives a character whitelist.
    """
    text = str(value or "")
    return (
        bool(text)
        and len(text) <= max_len
        and ".." not in text
        and ID_RE.fullmatch(text) is not None
    )


def is_safe_msg_id(value: str | None) -> bool:
    """True when ``value`` has exactly the shape of a ``msg_id`` this bridge issues."""
    return SAFE_MSG_ID_RE.fullmatch(str(value or "")) is not None


__all__ = [
    "ID_CHARSET",
    "ID_RE",
    "MAX_ID_LEN",
    "SAFE_MSG_ID_RE",
    "is_safe_id",
    "is_safe_msg_id",
]
