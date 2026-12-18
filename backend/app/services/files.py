from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import utcnow
from ..models import FileRecord, FileStatus, FileView, Message
from ..platform.registry import AdapterRegistry
from .accounts import context_for_user
from .payloads import file_payload
from .resilience import platform_gate

PREVIEWABLE = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    # image/svg+xml is deliberately absent: an SVG is a script-bearing document
    # and serving it inline on the app origin would let a chat peer run JS with
    # the operator's session. SVGs stay downloadable.
    "application/pdf",
    "text/plain",
    "text/csv",
    "text/markdown",
    "application/json",
}


# One magic-number table shared by inbound downloads and lazy re-downloads.
# Tuple order matters: JPEG/PNG/GIF/WEBP are checked before the generic ZIP
# signature, and Office documents (which are ZIP containers) get their own
# content-type hint from the caller's filename.
SNIFF_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"GIF87a", "image/gif", ".gif"),
    (b"GIF89a", "image/gif", ".gif"),
    (b"%PDF", "application/pdf", ".pdf"),
    (b"PK\x03\x04", "application/zip", ".zip"),
    (b"{\\rtf", "application/rtf", ".rtf"),
    (b"BM", "image/bmp", ".bmp"),
)

MIME_EXTENSIONS: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/json": ".json",
    "application/rtf": ".rtf",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/markdown": ".md",
    "audio/mpeg": ".mp3",
    "video/mp4": ".mp4",
}

_SAFE_SUFFIX = re.compile(r"[^A-Za-z0-9.]")


def safe_suffix(filename: str) -> str:
    """Whitelist-clean a filename suffix for use in a storage key.

    A peer-controlled filename may contain NUL, CRLF, path separators or header
    injection text. ``Path(filename).suffix`` alone lets those bytes escape into
    the generated key and can make ``path.write_bytes`` raise ``ValueError``.
    """
    suffix = Path(str(filename or "")).suffix[:20]
    cleaned = _SAFE_SUFFIX.sub("", suffix)
    # A colon/dot-only "suffix" is not a usable extension.
    return cleaned if cleaned not in {"", ".", ".."} else ""


def sniff_mime(data: bytes, declared: str = "") -> str:
    """Return the byte-accurate MIME, preferring magic numbers over headers."""
    for signature, mime, _ext in SNIFF_SIGNATURES:
        if data.startswith(signature):
            return mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if declared:
        return declared.split(";")[0].strip().lower()
    return "application/octet-stream"


def mime_extension(mime: str, filename: str = "") -> str:
    """Extension for a MIME type, with a filename fallback."""
    clean = (mime or "").split(";")[0].strip().lower()
    if clean in MIME_EXTENSIONS:
        return MIME_EXTENSIONS[clean]
    suffix = safe_suffix(filename)
    return suffix or ".bin"


def _storage_path(settings: Settings, key: str) -> Path:
    return settings.file_dir / key


def save_bytes(settings: Settings, data: bytes, filename: str) -> tuple[str, str, int]:
    digest = hashlib.sha256(data).hexdigest()
    suffix = safe_suffix(filename)
    key = f"{digest[:2]}/{digest}{suffix}"
    path = _storage_path(settings, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(data)
    return key, digest, len(data)


def _detect_type(data: bytes, filename: str, mime: str) -> tuple[str, str]:
    """Fill in missing MIME/filename metadata from bytes.

    WeCom aibot file/image frames only carry a signed URL and aeskey, so the
    original filename is often unavailable. Always sniff once: a response may
    lie about its Content-Type, and a wrong MIME silently kills previews.
    """
    for signature, detected, extension in SNIFF_SIGNATURES:
        if data.startswith(signature):
            # An OOXML file is a ZIP; keep the specialised MIME when the
            # filename already tells us which office format it is.
            if detected == "application/zip" and mime and mime != "application/octet-stream":
                return "", ""
            return detected, extension
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if mime and mime != "application/octet-stream":
        return "", ""
    return "", ""


async def get_file(session: AsyncSession, file_id: str, owner_id: str) -> FileRecord | None:
    return await session.scalar(
        select(FileRecord).where(FileRecord.id == file_id, FileRecord.owner_id == owner_id)
    )


async def ensure_ready(
    session: AsyncSession,
    *,
    settings: Settings,
    adapters: AdapterRegistry,
    file: FileRecord,
) -> Path:
    if file.storage_key:
        path = _storage_path(settings, file.storage_key)
        if path.exists():
            file.download_status = FileStatus.READY
            return path

    # WeCom MCP media (``wecom_mcp_media:<media_id>``) has no URL and no
    # platform account requirement: the bytes live behind the MCP tool
    # ``message_files_get``. Retry through that tool instead of the adapter so
    # a failed mirror-time download stays recoverable from the UI.
    if file.platform == "wecom":
        from . import wecom_mcp  # noqa: PLC0415 - avoid import cycle at module load

        media_id = wecom_mcp.parse_media_file_key(file.platform_file_key)
        if media_id:
            return await _ensure_mcp_media_ready(
                session, settings=settings, file=file, media_id=media_id
            )

    try:
        account = await context_for_user(session, file.owner_id, file.platform, settings)
        adapter = adapters.get(file.platform)
        # A personal-bridge download is a local hop; using the "wecom" bucket
        # would add the official app-API interval to every file open. Only use
        # the fast bucket when the bridge is fully configured (enabled + URL +
        # token), otherwise the adapter falls back to the official API.
        personal_ready = bool(
            settings.wecom_personal_enabled
            and (settings.wecom_personal_base_url or "").strip()
            and (settings.wecom_personal_token or "").strip()
        )
        gate_key = (
            "wecom_personal"
            if file.platform == "wecom" and personal_ready
            else file.platform
        )
        data = await platform_gate.idempotent(
            gate_key, lambda: adapter.download_file(account, file)
        )
        if len(data) > settings.max_file_bytes:
            raise ValueError(f"文件超过 {settings.max_file_mb}MB 上限")
        mime, extension = _detect_type(data, file.filename, file.mime_type)
        if mime:
            file.mime_type = mime
        if extension and not Path(file.filename).suffix:
            file.filename = f"{file.filename}{extension}"
        key, digest, size = save_bytes(settings, data, file.filename)
        file.storage_key = key
        file.sha256 = digest
        file.size_bytes = size
        file.download_status = FileStatus.READY
        await session.commit()
        return _storage_path(settings, key)
    except Exception:
        file.download_status = FileStatus.FAILED
        await session.commit()
        raise


async def _ensure_mcp_media_ready(
    session: AsyncSession,
    *,
    settings: Settings,
    file: FileRecord,
    media_id: str,
) -> Path:
    """Download a WeCom MCP media payload and store it as the file's blob."""
    from . import wecom_mcp  # noqa: PLC0415 - avoid import cycle at module load

    try:
        fetched = await wecom_mcp.fetch_media(settings, media_id)
        data = fetched.data
        if len(data) > settings.max_file_bytes:
            raise ValueError(f"文件超过 {settings.max_file_mb}MB 上限")
        mime, extension = _detect_type(data, file.filename, file.mime_type)
        if mime:
            file.mime_type = mime
        if extension and not Path(file.filename).suffix:
            file.filename = f"{file.filename}{extension}"
        if not file.filename or file.filename.startswith("wecom-"):
            # The MCP list has no original filename; the download response
            # often carries a better one (e.g. <media_id>.jpeg).
            file.filename = fetched.filename or file.filename
        key, digest, size = save_bytes(settings, data, file.filename)
        file.storage_key = key
        file.sha256 = digest
        file.size_bytes = size
        file.download_status = FileStatus.READY
        await session.commit()
        return _storage_path(settings, key)
    except Exception:
        file.download_status = FileStatus.FAILED
        await session.commit()
        raise


def _view_map(views: list[FileView]) -> dict[str, FileView]:
    return {view.file_id: view for view in views}


async def file_payloads(
    session: AsyncSession,
    *,
    owner_id: str,
    user_id: str,
    q: str | None = None,
    platform: str | None = None,
    recent: bool = False,
) -> list[dict[str, Any]]:
    stmt = (
        select(FileRecord, Message)
        .outerjoin(Message, FileRecord.message_id == Message.id)
        .where(
            FileRecord.owner_id == owner_id,
            # Files with no message are auto-reply rule assets; they stay out of
            # the conversation file drawer.
            #
            # Filtering on "has no message" alone was wrong once conversation
            # deletion arrived: deleting a conversation nulls ``message_id`` on
            # its attachments on purpose (the files must be kept), and the old
            # predicate then made every kept file vanish from the drawer while
            # its row and blob were still on disk. Rule assets are identified by
            # their own platform value, which is set when they are uploaded and
            # never changes, so keying on that keeps the original intent and
            # leaves deleted-conversation attachments visible.
            FileRecord.platform != "asset",
        )
    )
    if platform:
        stmt = stmt.where(FileRecord.platform == platform)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(
                FileRecord.filename.ilike(like),
                Message.text.ilike(like),
                Message.sender_name.ilike(like),
            )
        )
    if recent:
        stmt = (
            stmt.join(FileView, FileView.file_id == FileRecord.id)
            .where(FileView.user_id == user_id, FileView.open_count > 0)
            .order_by(FileView.last_opened_at.desc())
        )
    else:
        stmt = stmt.order_by(FileRecord.created_at.desc())
    rows = (await session.execute(stmt)).all()
    if not rows:
        return []
    files = [row[0] for row in rows]
    message_map = {row[0].id: row[1] for row in rows}
    views = (
        await session.scalars(
            select(FileView).where(
                FileView.user_id == user_id,
                FileView.file_id.in_([file.id for file in files]),
            )
        )
    ).all()
    vm = _view_map(list(views))
    return [file_payload(file, vm.get(file.id), message_map.get(file.id)) for file in files]


async def record_open(session: AsyncSession, file: FileRecord, user_id: str) -> FileView:
    view = await session.scalar(
        select(FileView).where(FileView.file_id == file.id, FileView.user_id == user_id)
    )
    now = datetime.now(UTC)
    if view is None:
        view = FileView(file_id=file.id, user_id=user_id, first_opened_at=now, last_opened_at=now, open_count=1)
        session.add(view)
    else:
        view.last_opened_at = now
        view.open_count += 1
    await session.commit()
    return view


def content_disposition(filename: str, *, inline: bool) -> str:
    safe = filename.replace('"', "'")
    mode = "inline" if inline else "attachment"
    return f"{mode}; filename*=UTF-8''{quote(safe)}"


def is_previewable(mime_type: str) -> bool:
    return mime_type.split(";")[0].strip().lower() in PREVIEWABLE


def read_stored_bytes(settings: Settings, record: FileRecord) -> bytes | None:
    """Local bytes for a stored file, or None when the blob is missing."""
    if not record.storage_key:
        return None
    try:
        return _storage_path(settings, record.storage_key).read_bytes()
    except OSError:
        return None


__all__ = [
    "ensure_ready",
    "file_payloads",
    "record_open",
    "get_file",
    "save_bytes",
    "content_disposition",
    "is_previewable",
    "read_stored_bytes",
    "utcnow",
]
