"""Windows OCR driver: read the WeCom desktop client by screenshot + OCR.

This driver is intentionally **best effort** and does not pretend to be a
first-class client integration:

* reads are passive — ``scripts/wx_ocr_grab.ps1`` captures the WXWork window
  and runs the built-in ``Windows.Media.Ocr`` engine (zh-Hans-CN); the Python
  side never hard-codes a pixel coordinate, it derives every click point from
  the OCR box of the conversation-name row (see ``windows_ocr_layout``);
* there is no stable message id and no per-message timestamp, so the public
  ``msg_id`` comes from the content digest and every batch is stamped with one
  capture time (``ts_precision=batch``);
* the write path is **off by default** and only enabled by
  ``BRIDGE_OCR_ALLOW_WRITE=1``. When enabled, every send performs exactly one
  controlled action sequence (activate → click conversation → paste → Enter)
  with random 1.5–4 s pauses, a 60 s per-conversation cooldown, and a fresh OCR
  check that the chat-pane title still matches the target conversation. A
  mismatch aborts before any paste/Enter — the driver never sends blind.

All Windows interaction goes through ``subprocess``; importing this module is
safe on a machine without the client. Tests inject ``capture`` / ``write_action``
callables and never start PowerShell.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from ..config import Settings
from ..errors import BridgeError
from ..timefmt import now_utc
from .base import (
    DriverCapabilities,
    DriverContact,
    DriverConversation,
    DriverHealth,
    DriverMember,
    DriverMessage,
    DriverMessagePage,
    DriverResourceBytes,
    DriverResourceStream,
    DriverSelf,
    DriverSendFileResult,
    DriverSendResult,
)
from .windows_ocr_layout import (
    ChatMessageCandidate,
    ConversationCandidate,
    OcrCapture,
    OcrFormatError,
    chat_title,
    message_logical_key,
    normalize_text,
    parse_capture,
    scan_chat_messages,
    scan_conversations,
)

logger = logging.getLogger("bridge")

DRIVER_NAME = "windows-ocr"
VERSION = "1.0.0"
#: Default capture script shipped with the repository.
DEFAULT_SCRIPT_PATH = (
    Path(__file__).resolve().parents[3] / "scripts" / "wx_ocr_grab.ps1"
)
#: Random pause inserted between controlled write actions (seconds).
ACTION_DELAY_RANGE = (1.5, 4.0)
#: A second send to the same conversation within this window is refused.
COOLDOWN_SECONDS = 60.0
CAPTURE_TIMEOUT_SECONDS = 30.0
WRITE_TIMEOUT_SECONDS = 20.0
DEFAULT_SELF_USERID = "ocr-self"
DEFAULT_SELF_NAME = "OCR 操作者"

CaptureFunc = Callable[..., Awaitable[Mapping[str, Any]]]
WriteStep = Callable[[str, str | None], Awaitable[None]]
SleepFunc = Callable[[float], Awaitable[None]]
RngFunc = Callable[[float, float], float]
ClockFunc = Callable[[], float]


class WindowsOcrDriver:
    """Best-effort WeCom client driver based on screen OCR (see module doc)."""

    name = DRIVER_NAME

    def __init__(
        self,
        *,
        allow_write: bool = False,
        script_path: str | Path | None = None,
        capture: CaptureFunc | None = None,
        write_action: WriteStep | None = None,
        sleep: SleepFunc | None = None,
        rng: RngFunc | None = None,
        clock: ClockFunc | None = None,
        action_delay_range: tuple[float, float] = ACTION_DELAY_RANGE,
        cooldown_seconds: float = COOLDOWN_SECONDS,
        self_userid: str | None = None,
        self_name: str | None = None,
        logger_: logging.Logger | None = None,
    ) -> None:
        self._allow_write = bool(allow_write)
        self._script_path = Path(script_path) if script_path else DEFAULT_SCRIPT_PATH
        self._capture_func = capture
        self._write_func = write_action
        self._sleep = sleep or asyncio.sleep
        self._rng = rng or random.uniform
        self._clock = clock or time.monotonic
        self._action_delay_range = action_delay_range
        self._cooldown_seconds = float(cooldown_seconds)
        self._last_send_at: dict[str, float] = {}
        self._self_userid = (
            self_userid
            or os.environ.get("BRIDGE_OCR_SELF_USERID")
            or DEFAULT_SELF_USERID
        )
        self._self_name = (
            self_name
            or os.environ.get("BRIDGE_OCR_SELF_NAME")
            or DEFAULT_SELF_NAME
        )
        self._logger = logger_ or logger

    @classmethod
    def from_settings(cls, settings: Settings) -> "WindowsOcrDriver":
        return cls(allow_write=settings.ocr_allow_write)

    @property
    def allow_write(self) -> bool:
        """Whether the controlled write path is enabled for this instance."""
        return self._allow_write

    # --------------------------------------------------------------- health
    async def health(self) -> DriverHealth:
        try:
            await self._capture_or_raise(no_ocr=True)
        except BridgeError as exc:
            # The window may be gone while the WeCom session itself is fine;
            # report client_not_running and keep logged_in=True so read calls
            # surface the real 503 instead of a misleading 401 logged_out.
            state = (
                "client_not_running"
                if exc.code == "client_not_running"
                else "error"
            )
            return DriverHealth(
                state=state,
                logged_in=True,
                version=VERSION,
                last_event_at=None,
                queue_depth=0,
            )
        return DriverHealth(
            state="running",
            logged_in=True,
            version=VERSION,
            last_event_at=now_utc(),
            queue_depth=0,
        )

    async def self_info(self) -> DriverSelf:
        # OCR cannot read the operator identity; these are explicit placeholders.
        return DriverSelf(
            userid=self._self_userid,
            name=self._self_name,
            avatar_url="",
            corp_id="",
            corp_name="",
        )

    async def capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            profile="uia",
            stable_ids=False,
            per_message_ts=False,
            history_backfill="none",
            # OCR only sees pixels: an attachment's original bytes cannot be
            # retrieved, so ``file_original`` is honestly False (the matching
            # read_resource below returns capability_unsupported).
            file_original=False,
            send_receipt=False,
            quote_reply=False,
            mentions=False,
            contacts="conversation_derived",
            group_members=False,
        )

    # ----------------------------------------------------------------- reads
    async def list_conversations(
        self, *, since=None, limit: int = 50  # noqa: ANN001 - protocol shape
    ) -> Sequence[DriverConversation]:
        _ = since  # OCR only has the current screen; there is no history window
        _, scan = await self._scan_conversations()
        return [
            DriverConversation(
                chat_id=candidate.chat_id,
                chat_type=candidate.chat_type,
                title=candidate.name,
                last_msg_at=None,
                unread=0,
            )
            for candidate in scan.candidates[: max(1, int(limit))]
        ]

    async def list_messages(
        self,
        *,
        chat_id: str,
        since=None,  # noqa: ANN001 - protocol shape
        limit: int = 50,
        cursor: str | None = None,
    ) -> DriverMessagePage:
        if cursor:
            raise BridgeError.bad_request(
                "Windows OCR driver 只读取当前可见屏幕，不支持 cursor 分页"
            )
        _ = since
        _, candidate = await self._resolve_conversation(chat_id)
        capture = await self._capture_clicked_conversation(candidate)
        title = chat_title(capture)
        if title is not None and normalize_text(title) != candidate.normalized_name:
            raise BridgeError.ui_not_found(
                f"聊天区标题与目标会话不一致（期望 {candidate.name!r}，"
                f"实际 {title!r}），已中止读取"
            )
        batch_ts = now_utc()
        items: list[DriverMessage] = []
        candidates = scan_chat_messages(capture)
        for candidate_message in candidates[: max(1, int(limit))]:
            items.append(
                self._build_message(
                    chat_id=candidate.chat_id,
                    chat_type=candidate.chat_type,
                    candidate=candidate_message,
                    batch_ts=batch_ts,
                )
            )
        return DriverMessagePage(items=items, next_cursor=None)

    async def read_resource(
        self, *, native_msg_id: str, resource_id: str
    ) -> DriverResourceBytes | DriverResourceStream:
        # OCR sees pixels, not the original attachment bytes, which is exactly
        # why capabilities advertises ``file_original=False``. Fail loudly
        # instead of returning a screenshot dressed up as the original file.
        raise BridgeError.capability_unsupported(
            "Windows OCR driver 只能读取屏幕文本，无法取得附件原始字节"
        )

    # ---------------------------------------------------------------- writes
    async def send_text(
        self,
        *,
        chat_id: str,
        chat_type: str,
        text: str,
        reply_to_native_id: str | None = None,
        mentions: Sequence[Mapping[str, str]] = (),
        client_msg_id: str | None = None,
    ) -> DriverSendResult:
        _ = (chat_type, reply_to_native_id, mentions, client_msg_id)
        self._require_write_enabled()
        self._check_cooldown(chat_id)
        _, candidate = await self._resolve_conversation(chat_id)
        await self._pause()
        await self._verified_chat_capture(candidate)
        await self._pause()
        await self._write_step("paste_text", text)
        await self._pause()
        await self._write_step("enter", None)
        self._last_send_at[chat_id] = self._clock()
        return DriverSendResult(
            native_id=None,
            ts=now_utc(),
            quote_applied=False,
            logical_key=message_logical_key(chat_id, text, is_self=True),
        )

    async def send_file(
        self,
        *,
        chat_id: str,
        chat_type: str,
        data: bytes,
        filename: str,
        mime: str,
        text: str | None = None,
        client_msg_id: str | None = None,
    ) -> DriverSendFileResult:
        _ = (chat_type, mime, client_msg_id)
        self._require_write_enabled()
        self._check_cooldown(chat_id)
        _, candidate = await self._resolve_conversation(chat_id)
        suffix = Path(filename or "upload.bin").suffix[:16]
        handle, path = tempfile.mkstemp(prefix="bridge-ocr-", suffix=suffix)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
            await self._pause()
            await self._verified_chat_capture(candidate)
            await self._pause()
            await self._write_step("paste_file", path)
            await self._pause()
            await self._write_step("enter", None)
        finally:
            try:
                os.unlink(path)
            except OSError:  # pragma: no cover - best effort cleanup
                pass
        self._last_send_at[chat_id] = self._clock()
        # The file bubble's OCR text is the filename; use the same formula the
        # poll path will compute for it. ``caption_native_id`` stays None (no
        # fabricated caption binding, F11).
        logical_text = text if (text or "").strip() else (filename or "upload.bin")
        return DriverSendFileResult(
            native_id=None,
            ts=now_utc(),
            caption_native_id=None,
            logical_key=message_logical_key(chat_id, logical_text, is_self=True),
        )

    # ------------------------------------------------------------- contacts
    async def list_contacts(
        self, *, query: str = "", limit: int = 50
    ) -> Sequence[DriverContact]:
        _, scan = await self._scan_conversations()
        needle = normalize_text(query).lower()
        contacts: list[DriverContact] = []
        for candidate in scan.candidates:
            if needle and needle not in candidate.name.lower():
                continue
            contacts.append(
                DriverContact(
                    userid=candidate.chat_id,
                    name=candidate.name,
                    kind="external",
                    avatar_url="",
                )
            )
            if len(contacts) >= max(1, int(limit)):
                break
        return contacts

    async def list_members(self, *, chat_id: str) -> Sequence[DriverMember]:
        _ = chat_id  # group_members=False: OCR has no reliable member list
        return []

    async def close(self) -> None:
        """No persistent resources are held."""

    # ------------------------------------------------------------- internals
    def _build_message(
        self,
        *,
        chat_id: str,
        chat_type: str,
        candidate: ChatMessageCandidate,
        batch_ts,  # noqa: ANN001 - datetime
    ) -> DriverMessage:
        sender_id = self._self_userid if candidate.is_self else "peer"
        sender_name = self._self_name if candidate.is_self else "对方"
        return DriverMessage(
            chat_id=chat_id,
            chat_type=chat_type,
            sender_id=sender_id,
            sender_name=sender_name,
            is_self=candidate.is_self,
            type="text",
            text=candidate.text,
            ts=batch_ts,
            ts_precision="batch",
            resources=(),
            raw={"ocr": True},
            native_id=None,
            logical_key=message_logical_key(
                chat_id, candidate.text, is_self=candidate.is_self
            ),
        )

    async def _scan_conversations(self):  # noqa: ANN202 - tuple return
        capture = await self._capture_or_raise()
        scan = scan_conversations(capture, warn=self._logger.warning)
        return capture, scan

    async def _resolve_conversation(
        self, chat_id: str
    ) -> tuple[OcrCapture, ConversationCandidate]:
        capture, scan = await self._scan_conversations()
        for candidate in scan.candidates:
            if candidate.chat_id == chat_id:
                return capture, candidate
        raise BridgeError.ui_not_found(
            f"当前可见的 OCR 会话列表中找不到 {chat_id!r}"
            "（会话可能已滚动出可见区域或名称发生变化）"
        )

    async def _capture_clicked_conversation(
        self, candidate: ConversationCandidate
    ) -> OcrCapture:
        return await self._capture_or_raise(
            click=(candidate.click_x, candidate.click_y)
        )

    async def _verified_chat_capture(
        self, candidate: ConversationCandidate
    ) -> OcrCapture:
        """Click the conversation and verify the chat-pane title before writing."""
        capture = await self._capture_clicked_conversation(candidate)
        title = chat_title(capture)
        if title is None or normalize_text(title) != candidate.normalized_name:
            raise BridgeError.ui_not_found(
                f"聊天区标题与目标会话不一致（期望 {candidate.name!r}，"
                f"实际 {title!r}），已中止发送，未产生任何输入事件"
            )
        return capture

    def _require_write_enabled(self) -> None:
        if not self._allow_write:
            raise BridgeError.capability_unsupported(
                "Windows OCR driver 写路径默认关闭："
                "需要显式设置 BRIDGE_OCR_ALLOW_WRITE=1 并重启 bridge"
            )

    def _check_cooldown(self, chat_id: str) -> None:
        last = self._last_send_at.get(chat_id)
        if last is None:
            return
        elapsed = self._clock() - last
        remaining = self._cooldown_seconds - elapsed
        if remaining > 0:
            raise BridgeError.rate_limited(
                f"同一会话 {self._cooldown_seconds:g}s 冷却中"
                f"（剩余 {remaining:.0f}s），请稍后重试",
                retry_after=max(1, math.ceil(remaining)),
            )

    async def _pause(self) -> None:
        low, high = self._action_delay_range
        delay = self._rng(low, high)
        if delay > 0:
            await self._sleep(delay)

    async def _write_step(self, kind: str, payload: str | None) -> None:
        try:
            if self._write_func is not None:
                await self._write_func(kind, payload)
            else:
                await asyncio.to_thread(self._run_write_step_sync, kind, payload)
        except BridgeError:
            raise
        except Exception as exc:  # noqa: BLE001 - the envelope is the boundary
            self._logger.error(
                "OCR write action %s failed", kind, exc_info=exc
            )
            raise BridgeError.send_failed(
                "OCR 写路径动作失败（详情见通道机日志）"
            ) from exc

    # ------------------------------------------------------------- capture io
    async def _capture_payload(
        self, click: tuple[int, int] | None = None, *, no_ocr: bool = False
    ) -> Mapping[str, Any]:
        if self._capture_func is not None:
            return await self._capture_func(click, no_ocr=no_ocr)
        return await asyncio.to_thread(self._run_grab_sync, click, no_ocr)

    async def _capture_or_raise(
        self,
        click: tuple[int, int] | None = None,
        *,
        no_ocr: bool = False,
    ) -> OcrCapture:
        try:
            payload = await self._capture_payload(click, no_ocr=no_ocr)
        except BridgeError:
            raise
        except Exception as exc:  # noqa: BLE001 - the envelope is the boundary
            self._logger.error("OCR capture failed", exc_info=exc)
            raise BridgeError.client_not_running(
                "OCR 抓屏脚本不可用（详情见通道机日志）"
            ) from exc
        try:
            capture = parse_capture(payload)
        except OcrFormatError as exc:
            self._logger.error("malformed OCR capture: %s", exc)
            raise BridgeError.internal_error(
                "OCR 抓屏脚本返回了无法解析的 JSON"
            ) from exc
        if not capture.ok:
            raise self._capture_error(capture)
        return capture

    def _capture_error(self, capture: OcrCapture) -> BridgeError:
        code = (capture.error or "").lower()
        if code in {"no_window", "bad_rect"}:
            return BridgeError.client_not_running(
                "找不到企业微信主窗口（客户端未运行/未登录/被隐藏）"
            )
        if code == "no_ocr_engine":
            return BridgeError.capability_unsupported(
                "系统缺少 zh-Hans-CN OCR 语言包（Windows.Media.Ocr）"
            )
        self._logger.warning(
            "OCR capture error code=%s message=%s", code, capture.message
        )
        return BridgeError.internal_error("OCR 抓屏失败（详情见通道机日志）")

    @property
    def _powershell(self) -> str:
        # Windows PowerShell 5.1 is the only interpreter guaranteed on a
        # stock channel machine; the script targets it directly.
        return "powershell.exe"

    def _run_grab_sync(
        self, click: tuple[int, int] | None, no_ocr: bool
    ) -> Mapping[str, Any]:
        script = self._script_path
        if not script.is_file():
            raise BridgeError.capability_unsupported(
                f"找不到 OCR 抓屏脚本：{script}"
            )
        escaped = str(script).replace("'", "''")
        inner = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            f"& '{escaped}'"
        )
        if click is not None:
            inner += f" -ClickX {int(click[0])} -ClickY {int(click[1])}"
        if no_ocr:
            inner += " -NoOcr"
        command = [
            self._powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            inner,
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=CAPTURE_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BridgeError.client_not_running(
                "OCR 抓屏超时（客户端窗口无响应）"
            ) from exc
        except OSError as exc:
            raise BridgeError.capability_unsupported(
                "无法启动 powershell.exe 执行 OCR 抓屏"
            ) from exc
        payload = _extract_json(completed.stdout)
        if payload is None:
            stderr = _decode_output(completed.stderr)[:500]
            self._logger.error(
                "OCR script produced no JSON (exit=%s): %s",
                completed.returncode,
                stderr,
            )
            raise BridgeError.internal_error(
                "OCR 抓屏脚本未返回 JSON（详情见通道机日志）"
            )
        return payload

    def _run_write_step_sync(self, kind: str, payload: str | None) -> None:
        environment = os.environ.copy()
        cleanup_path: str | None = None
        if kind == "paste_text":
            handle, path = tempfile.mkstemp(prefix="bridge-ocr-text-", suffix=".txt")
            cleanup_path = path
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(payload or "")
            environment["BRIDGE_OCR_PAYLOAD"] = path
            action = (
                "$ProgressPreference='SilentlyContinue'; "
                "Set-Clipboard -Value (Get-Content -Raw -Encoding UTF8 "
                "$env:BRIDGE_OCR_PAYLOAD); "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Start-Sleep -Milliseconds 150; "
                "[System.Windows.Forms.SendKeys]::SendWait('^v')"
            )
        elif kind == "paste_file":
            environment["BRIDGE_OCR_PAYLOAD"] = payload or ""
            action = (
                "$ProgressPreference='SilentlyContinue'; "
                "Set-Clipboard -Path $env:BRIDGE_OCR_PAYLOAD; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Start-Sleep -Milliseconds 150; "
                "[System.Windows.Forms.SendKeys]::SendWait('^v')"
            )
        elif kind == "enter":
            action = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')"
            )
        else:  # pragma: no cover - internal misuse
            raise ValueError(f"unknown OCR write step: {kind}")
        try:
            completed = subprocess.run(
                [
                    self._powershell,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    action,
                ],
                env=environment,
                capture_output=True,
                timeout=WRITE_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BridgeError.send_failed("OCR 写路径动作超时") from exc
        except OSError as exc:
            raise BridgeError.send_failed(
                "无法启动 powershell.exe 执行 OCR 写路径动作"
            ) from exc
        finally:
            if cleanup_path is not None:
                try:
                    os.unlink(cleanup_path)
                except OSError:  # pragma: no cover - best effort
                    pass
        if completed.returncode != 0:
            stderr = _decode_output(completed.stderr)[:500]
            self._logger.error(
                "OCR write step %s failed (exit=%s): %s",
                kind,
                completed.returncode,
                stderr,
            )
            raise BridgeError.send_failed(
                "OCR 写路径动作失败（详情见通道机日志）"
            )


def _decode_output(raw: bytes | None) -> str:
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_json(raw: bytes | None) -> Mapping[str, Any] | None:
    text = _decode_output(raw).strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            payload = json.loads(text[start : end + 1])
        except ValueError:
            return None
    return payload if isinstance(payload, Mapping) else None


__all__ = [
    "ACTION_DELAY_RANGE",
    "COOLDOWN_SECONDS",
    "DEFAULT_SCRIPT_PATH",
    "DRIVER_NAME",
    "WindowsOcrDriver",
]
