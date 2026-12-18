"""Pure, offline parsing of the OCR capture JSON used by the Windows OCR driver.

Everything here is stdlib-only and has **no Windows/OCR dependency**: the
capture script (``scripts/wx_ocr_grab.ps1``) produces a JSON document with
``ok`` / ``width`` / ``height`` / ``rect`` / ``lines`` and this module turns it
into conversations, chat-pane messages and click points. That split is what
makes the driver testable on a machine without a running WeCom client.

Layout facts are taken from the frozen task, not from a specific screenshot:

* the window is split by the **left edge** of an OCR line:
  left navigation ``x < 130``, conversation list ``130 <= x < 640``,
  chat pane ``x >= 640``;
* rows on one visual line are clustered by their vertical centre;
* Chinese OCR inserts spaces between every CJK glyph, so normalisation removes
  whitespace *between two CJK characters only* (ASCII spacing is preserved);
* a conversation's click point is the centre of its **name row** bounding box —
  there is deliberately no hard-coded click coordinate anywhere;
* a duplicate conversation name (same normalised text twice) keeps the topmost
  row and records a warning;
* own messages in the chat pane are recognised by the row's left edge being
  farther right than 55% of the chat-pane width.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

#: Left navigation column: line.x1 below this is the app sidebar.
LEFT_NAV_MAX_X = 130
#: Conversation list column: 130 <= line.x1 < 640.
CONVERSATION_LIST_MAX_X = 640
#: Chat pane: line.x1 at or beyond this.
CHAT_MIN_X = 640
#: A chat row whose left edge is farther right than this fraction of the chat
#: pane width is considered "sent by me".
SELF_X_FRACTION = 0.55

_CJK_RANGES = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_SPACE_RE = re.compile(rf"(?<=[{_CJK_RANGES}])\s+(?=[{_CJK_RANGES}])")
#: OCR'd time separators in a conversation list / chat pane. Used only to tell
#: metadata rows (preview + relative time) from conversation-name rows; no
#: timestamp is ever parsed into the message model.
_TIME_RE = re.compile(
    r"^(?:"
    r"\d{1,2}[:：]\d{2}"
    r"|\d+\s*(?:秒钟|分钟|小时|天)前"
    r"|\d{1,2}/\d{1,2}"
    r"|昨天|前天|星期[一二三四五六日天]"
    r")$"
)

Warn = Callable[[str], None]


class OcrFormatError(ValueError):
    """The capture payload is not the JSON shape ``wx_ocr_grab.ps1`` promises."""


def normalize_text(value: str | None) -> str:
    """Trim and remove whitespace that OCR inserted *between CJK glyphs*."""
    text = str(value or "").strip()
    # Iterate because one pass can leave a new adjacent pair (e.g. "你 好 世 界").
    while True:
        collapsed = _CJK_SPACE_RE.sub("", text)
        if collapsed == text:
            return text
        text = collapsed


def _as_int(value: Any, *, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True, slots=True)
class OcrLine:
    x1: int
    y1: int
    x2: int
    y2: int
    text: str

    @property
    def normalized(self) -> str:
        return normalize_text(self.text)

    @property
    def width(self) -> int:
        return max(0, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(0, self.y2 - self.y1)

    @property
    def center_x(self) -> float:
        return (self.x1 + self.x2) / 2.0

    @property
    def center_y(self) -> float:
        return (self.y1 + self.y2) / 2.0


@dataclass(frozen=True, slots=True)
class OcrRow:
    """One visual line of OCR: every line whose vertical centre is close."""

    lines: tuple[OcrLine, ...]

    @property
    def x1(self) -> int:
        return min(line.x1 for line in self.lines)

    @property
    def y1(self) -> int:
        return min(line.y1 for line in self.lines)

    @property
    def x2(self) -> int:
        return max(line.x2 for line in self.lines)

    @property
    def y2(self) -> int:
        return max(line.y2 for line in self.lines)

    @property
    def center_x(self) -> float:
        return (self.x1 + self.x2) / 2.0

    @property
    def center_y(self) -> float:
        return (self.y1 + self.y2) / 2.0

    @property
    def click_point(self) -> tuple[int, int]:
        """Centre of this row's bounding box (integer window coordinates)."""
        return ((self.x1 + self.x2) // 2, (self.y1 + self.y2) // 2)

    @property
    def text(self) -> str:
        return " ".join(line.text for line in self.lines).strip()

    @property
    def normalized(self) -> str:
        return normalize_text(self.text)


@dataclass(frozen=True, slots=True)
class OcrCapture:
    ok: bool
    width: int
    height: int
    rect_left: int
    rect_top: int
    lines: tuple[OcrLine, ...]
    error: str | None = None
    message: str | None = None

    def column_lines(self, column: str) -> tuple[OcrLine, ...]:
        return tuple(line for line in self.lines if column_of(line) == column)

    def rows(self, column: str | None = None) -> tuple[OcrRow, ...]:
        lines = (
            self.lines
            if column is None
            else tuple(line for line in self.lines if column_of(line) == column)
        )
        return group_rows(lines)


@dataclass(frozen=True, slots=True)
class ConversationCandidate:
    name: str
    normalized_name: str
    chat_id: str
    click_x: int
    click_y: int
    chat_type: str
    y: int


@dataclass(frozen=True, slots=True)
class ConversationScan:
    candidates: tuple[ConversationCandidate, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ChatMessageCandidate:
    text: str
    is_self: bool
    y: int


def parse_capture(payload: Mapping[str, Any]) -> OcrCapture:
    """Parse the script's JSON into an :class:`OcrCapture` (no error mapping)."""
    if not isinstance(payload, Mapping):
        raise OcrFormatError("capture payload must be a JSON object")
    width = _as_int(payload.get("width"))
    height = _as_int(payload.get("height"))
    rect = payload.get("rect")
    rect_left = rect_top = 0
    if isinstance(rect, Mapping):
        rect_left = _as_int(rect.get("left"))
        rect_top = _as_int(rect.get("top"))
    ok = bool(payload.get("ok"))
    error = payload.get("error")
    message = payload.get("message")
    lines: list[OcrLine] = []
    if ok:
        if width <= 0 or height <= 0:
            raise OcrFormatError(f"capture has invalid size {width}x{height}")
        raw_lines = payload.get("lines")
        if not isinstance(raw_lines, Sequence) or isinstance(raw_lines, (str, bytes)):
            raise OcrFormatError("capture.lines must be an array")
        for entry in raw_lines:
            if not isinstance(entry, Mapping):
                continue
            text = entry.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            line = OcrLine(
                x1=_as_int(entry.get("x1")),
                y1=_as_int(entry.get("y1")),
                x2=_as_int(entry.get("x2")),
                y2=_as_int(entry.get("y2")),
                text=text,
            )
            if line.width <= 0 or line.height <= 0:
                continue
            lines.append(line)
    return OcrCapture(
        ok=ok,
        width=width,
        height=height,
        rect_left=rect_left,
        rect_top=rect_top,
        lines=tuple(lines),
        error=str(error) if isinstance(error, str) else None,
        message=str(message) if isinstance(message, str) else None,
    )


def column_of(line: OcrLine) -> str:
    """Classify one OCR line by its left edge: ``nav``/``list``/``chat``."""
    if line.x1 < LEFT_NAV_MAX_X:
        return "nav"
    if line.x1 < CONVERSATION_LIST_MAX_X:
        return "list"
    return "chat"


def group_rows(lines: Sequence[OcrLine]) -> tuple[OcrRow, ...]:
    """Cluster lines that share a visual baseline into rows, ordered by y."""
    ordered = sorted(lines, key=lambda line: (line.center_y, line.x1))
    if not ordered:
        return ()
    heights = sorted(line.height for line in ordered if line.height > 0)
    # Relative tolerance: half of the median line height, at least 4px. This is
    # an algorithm constant, not a screenshot coordinate.
    tolerance = max(4.0, heights[len(heights) // 2] * 0.5) if heights else 4.0
    rows: list[OcrRow] = []
    current: list[OcrLine] = [ordered[0]]
    center_sum = ordered[0].center_y
    for line in ordered[1:]:
        average = center_sum / len(current)
        if abs(line.center_y - average) <= tolerance:
            current.append(line)
            center_sum += line.center_y
            continue
        rows.append(OcrRow(tuple(sorted(current, key=lambda item: item.x1))))
        current = [line]
        center_sum = line.center_y
    rows.append(OcrRow(tuple(sorted(current, key=lambda item: item.x1))))
    return tuple(rows)


def _compact(text: str) -> str:
    """Whitespace-free form used only for time-like OCR lines.

    Chinese OCR often spaces even around digits/punctuation (``8 ： 1 3``), so
    the CJK-only normalisation above is not enough to recognise a metadata row.
    """
    return re.sub(r"\s+", "", text)


def _row_has_time(row: OcrRow) -> bool:
    return any(_TIME_RE.match(_compact(line.normalized)) for line in row.lines)


def _chat_type_for(name: str) -> str:
    # OCR cannot know the real chat type; this is only a UI hint and the
    # contract's normaliser falls back to "direct" for anything else.
    if any(marker in name for marker in ("群", "团队", "组")):
        return "group"
    return "direct"


def chat_id_for_name(name: str) -> str:
    """Stable public id for a conversation name: ``name:<sha1(first 16)>``."""
    normalized = normalize_text(name)
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:16]
    return f"name:{digest}"


def scan_conversations(
    capture: OcrCapture, *, warn: Warn | None = None
) -> ConversationScan:
    """Extract conversation candidates (name rows) from the list column.

    A conversation row is the OCR row immediately above a metadata row (the
    row carrying the preview text and the relative-time string). The click
    point is that name row's bounding-box centre; duplicate names keep the
    topmost occurrence and produce a warning.
    """
    warnings: list[str] = []
    rows = capture.rows("list")
    metadata = [_row_has_time(row) for row in rows]

    name_rows: list[OcrRow] = []
    for index, row in enumerate(rows):
        if metadata[index] or not row.normalized:
            continue
        if index + 1 < len(rows) and metadata[index + 1]:
            name_rows.append(row)
    if not name_rows:
        # No metadata rows at all (very small window / one-line list): treat
        # every non-metadata list row with text as a name rather than returning
        # an empty conversation list.
        name_rows = [
            row
            for index, row in enumerate(rows)
            if not metadata[index] and row.normalized
        ]

    selected: dict[str, OcrRow] = {}
    for row in sorted(name_rows, key=lambda item: (item.y1, item.x1)):
        name = row.normalized
        if not name:
            continue
        previous = selected.get(name)
        if previous is not None:
            message = (
                f"duplicate conversation name {name!r} at y={row.y1}; "
                f"keeping topmost y={previous.y1}"
            )
            warnings.append(message)
            if warn is not None:
                warn(message)
            continue
        selected[name] = row

    candidates = tuple(
        ConversationCandidate(
            name=name,
            normalized_name=name,
            chat_id=chat_id_for_name(name),
            click_x=row.click_point[0],
            click_y=row.click_point[1],
            chat_type=_chat_type_for(name),
            y=row.y1,
        )
        for name, row in sorted(selected.items(), key=lambda item: item[1].y1)
    )
    return ConversationScan(candidates=candidates, warnings=tuple(warnings))


def chat_title(capture: OcrCapture) -> str | None:
    """The topmost non-empty row in the chat pane, normalised."""
    for row in capture.rows("chat"):
        text = row.normalized
        if text:
            return text
    return None


def scan_chat_messages(capture: OcrCapture) -> tuple[ChatMessageCandidate, ...]:
    """Parse the chat pane below the title into message candidates.

    Rows are ordered top-to-bottom. A row is "mine" when its left edge is
    farther right than ``SELF_X_FRACTION`` of the chat-pane width; no message
    timestamp is invented here (the driver stamps the whole batch with one
    capture time and ``ts_precision=batch``).
    """
    rows = capture.rows("chat")
    if not rows:
        return ()
    title = chat_title(capture)
    chat_width = capture.width - CHAT_MIN_X
    messages: list[ChatMessageCandidate] = []
    skipped_title = False
    for row in rows:
        text = row.normalized
        if not text:
            continue
        if not skipped_title and text == title:
            skipped_title = True
            continue
        if _TIME_RE.match(_compact(text)):
            # Bare time separators are not messages; including them would
            # fabricate content that was never sent.
            continue
        is_self = False
        if chat_width > 0:
            offset = row.x1 - CHAT_MIN_X
            is_self = (offset / chat_width) > SELF_X_FRACTION
        messages.append(
            ChatMessageCandidate(text=text, is_self=is_self, y=row.y1)
        )
    return tuple(messages)


def message_logical_key(chat_id: str, text: str, *, is_self: bool) -> str:
    """Poll-stable-enough identity for one OCR message.

    OCR has no message id (``stable_ids=false``); the best available identity is
    the chat + direction + normalised content digest. Identical texts in the
    same direction collapse — a documented limitation of this driver.
    """
    digest = hashlib.sha1(normalize_text(text).encode("utf-8")).hexdigest()[:16]
    direction = "self" if is_self else "peer"
    return f"ocr:{chat_id}:{direction}:{digest}"


__all__ = [
    "CHAT_MIN_X",
    "CONVERSATION_LIST_MAX_X",
    "LEFT_NAV_MAX_X",
    "SELF_X_FRACTION",
    "ChatMessageCandidate",
    "ConversationCandidate",
    "ConversationScan",
    "OcrCapture",
    "OcrFormatError",
    "OcrLine",
    "OcrRow",
    "chat_id_for_name",
    "chat_title",
    "column_of",
    "group_rows",
    "message_logical_key",
    "normalize_text",
    "parse_capture",
    "scan_chat_messages",
    "scan_conversations",
]
