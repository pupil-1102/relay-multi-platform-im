"""In-memory implementation of the wecom-bridge HTTP contract.

The bridge itself lives outside Relay (it needs the official WeCom desktop
client), so every piece of Relay-side logic has to be testable without it.
This fake speaks the same ten endpoints as the real bridge and can be driven
into every documented failure mode, which is what keeps ``WeComPersonalMirror``
and the adapter's personal branch inside CI.

Usage::

    bridge = FakeWeComBridge(token="bridge-token")
    bridge.add_conversation("zhangsan", title="张三")
    bridge.add_message("zhangsan", text="在吗", sender_id="zhangsan", sender_name="张三")

    with respx.mock(assert_all_called=False) as mock:
        bridge.install(mock)
        ...
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import httpx

BRIDGE_HOST = "bridge.test"
BRIDGE_BASE = f"http://{BRIDGE_HOST}"


def _iso(value: datetime) -> str:
    """RFC3339 with an explicit offset, as the contract requires."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat(timespec="milliseconds")


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


class FakeWeComBridge:
    """Deterministic bridge double. One instance per test."""

    def __init__(self, *, token: str = "bridge-token", userid: str = "owner_wx") -> None:
        self.base_url = BRIDGE_BASE
        self.token = token
        self.userid = userid
        self.self_payload: dict[str, Any] = {
            "userid": userid,
            "name": "演示用户",
            "avatar_url": "",
            "corp_id": "ww_demo",
            "corp_name": "演示企业",
        }
        # health
        self.state = "running"
        self.logged_in = True
        self.last_event_at: datetime | None = datetime.now(UTC)
        # capabilities
        self.capabilities: dict[str, Any] = {
            "profile": "bridge",
            "stable_ids": True,
            "per_message_ts": True,
            "history_backfill": "full",
            "file_original": True,
            "send_receipt": True,
            "quote_reply": True,
            "mentions": True,
            "contacts": "directory",
            "group_members": True,
        }
        # data
        self.conversations: list[dict[str, Any]] = []
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.resources: dict[tuple[str, str], tuple[bytes, str, str]] = {}
        self.contacts: list[dict[str, Any]] = []
        # observations
        self.sent: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.calls: list[str] = []
        # behaviour switches
        self.echo_on_send = False
        self.quote_supported = True
        self._errors: dict[str, tuple[int, dict[str, Any]]] = {}
        self._counter = 0

    # ------------------------------------------------------------------ setup

    def add_conversation(
        self,
        chat_id: str,
        *,
        chat_type: str = "direct",
        title: str = "",
        unread: int = 0,
    ) -> None:
        self.conversations.append(
            {
                "chat_id": chat_id,
                "chat_type": chat_type,
                "title": title,
                "last_msg_at": None,
                "unread": unread,
            }
        )
        self.messages.setdefault(chat_id, [])

    def add_message(
        self,
        chat_id: str,
        *,
        text: str = "",
        sender_id: str | None = None,
        sender_name: str = "",
        is_self: bool = False,
        type: str = "text",  # noqa: A002 - matches the contract field name
        ts: datetime | None = None,
        resources: list[dict[str, Any]] | None = None,
        msg_id: str | None = None,
        chat_type: str = "direct",
        ts_precision: str = "ms",
    ) -> dict[str, Any]:
        self._counter += 1
        sender = sender_id if sender_id is not None else (self.userid if is_self else "peer_wx")
        message = {
            "msg_id": msg_id or f"sc:fake-{self._counter}",
            "chat_id": chat_id,
            "chat_type": chat_type,
            "sender_id": sender,
            "sender_name": sender_name or ("我" if is_self else "对方"),
            "is_self": is_self,
            "type": type,
            "text": text,
            "ts": _iso(ts or datetime.now(UTC)),
            "ts_precision": ts_precision,
            "resources": resources or [],
            "raw": {},
        }
        self.messages.setdefault(chat_id, []).append(message)
        for entry in self.conversations:
            if entry["chat_id"] == chat_id:
                entry["last_msg_at"] = message["ts"]
        return message

    def add_resource(
        self,
        msg_id: str,
        resource_id: str,
        data: bytes,
        *,
        mime: str = "application/octet-stream",
        filename: str = "file.bin",
    ) -> None:
        self.resources[(msg_id, resource_id)] = (data, mime, filename)

    def add_contact(self, userid: str, name: str, *, kind: str = "internal") -> None:
        self.contacts.append(
            {"userid": userid, "name": name, "kind": kind, "avatar_url": ""}
        )

    def fail(self, path: str, status: int, code: str, message: str = "", *, retryable: bool = False) -> None:
        """Force a specific endpoint to answer with a contract error."""
        self._errors[path] = (
            status,
            {"error": {"code": code, "message": message or code, "retryable": retryable}},
        )

    def clear_errors(self) -> None:
        self._errors.clear()

    # ---------------------------------------------------------------- routing

    def install(self, mock) -> None:  # noqa: ANN001 - respx.MockRouter
        """Register a catch-all route that dispatches on method + path."""
        mock.route(url__regex=rf"^{re.escape(BRIDGE_BASE)}/.*$").mock(
            side_effect=self._dispatch
        )

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")

        forced = self._errors.get(path)
        if forced is not None:
            status, body = forced
            return httpx.Response(status, json=body)

        if request.headers.get("x-relay-token") != self.token:
            return httpx.Response(
                401,
                json={
                    "error": {
                        "code": "unauthorized",
                        "message": "bad X-Relay-Token",
                        "retryable": False,
                    }
                },
            )

        if path == "/v1/health":
            return httpx.Response(200, json=self._health())
        if path == "/v1/self":
            if not self.logged_in:
                return self._logged_out()
            return httpx.Response(200, json=self.self_payload)
        if path == "/v1/capabilities":
            return httpx.Response(200, json=self.capabilities)
        if path == "/v1/conversations":
            return httpx.Response(200, json=self._conversations(request))
        if path == "/v1/contacts":
            return httpx.Response(200, json={"items": list(self.contacts)})
        if path == "/v1/messages":
            return httpx.Response(200, json=self._messages(request))
        if path == "/v1/send":
            return self._send(request)
        if path == "/v1/send-file":
            return self._send_file(request)

        parts = path.strip("/").split("/")
        # /v1/messages/{msg_id}/resources/{resource_id}
        if len(parts) == 5 and parts[1] == "messages" and parts[3] == "resources":
            return self._resource(parts[2], parts[4])
        # /v1/conversations/{chat_id}/members
        if len(parts) == 4 and parts[1] == "conversations" and parts[3] == "members":
            return httpx.Response(200, json=self._members(parts[2]))

        return httpx.Response(
            404,
            json={"error": {"code": "not_found", "message": path, "retryable": False}},
        )

    # --------------------------------------------------------------- handlers

    def _logged_out(self) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "error": {
                    "code": "logged_out",
                    "message": "企微客户端未登录",
                    "retryable": False,
                }
            },
        )

    def _health(self) -> dict[str, Any]:
        return {
            "ok": self.state == "running" and self.logged_in,
            "state": self.state,
            "logged_in": self.logged_in,
            "version": "1.0.0-fake",
            "last_event_at": _iso(self.last_event_at) if self.last_event_at else None,
            "queue_depth": 0,
        }

    def _conversations(self, request: httpx.Request) -> dict[str, Any]:
        since = _parse_since(request.url.params.get("since"))
        limit = int(request.url.params.get("limit") or 50)
        items = []
        for entry in self.conversations:
            last = _parse_since(entry.get("last_msg_at"))
            if since is not None and last is not None and last < since:
                continue
            items.append(dict(entry))
        return {"items": items[:limit], "next_cursor": None}

    def _messages(self, request: httpx.Request) -> dict[str, Any]:
        chat_id = request.url.params.get("chat_id") or ""
        since = _parse_since(request.url.params.get("since"))
        limit = int(request.url.params.get("limit") or 50)
        rows = []
        for message in self.messages.get(chat_id, []):
            ts = _parse_since(message.get("ts"))
            if since is not None and ts is not None and ts < since:
                continue
            rows.append(dict(message))
        return {"items": rows[:limit], "next_cursor": None}

    def _resource(self, msg_id: str, resource_id: str) -> httpx.Response:
        entry = self.resources.get((msg_id, resource_id))
        if entry is None:
            return httpx.Response(
                404,
                json={
                    "error": {
                        "code": "resource_missing",
                        "message": f"{msg_id}/{resource_id}",
                        "retryable": False,
                    }
                },
            )
        data, mime, filename = entry
        return httpx.Response(
            200,
            content=data,
            headers={
                "Content-Type": mime,
                "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            },
        )

    def _members(self, chat_id: str) -> dict[str, Any]:
        if self.capabilities.get("group_members") is not True:
            return {"items": []}
        rows = []
        for message in self.messages.get(chat_id, []):
            entry = {"userid": message["sender_id"], "name": message["sender_name"]}
            if entry not in rows:
                rows.append(entry)
        return {"items": rows}

    def _send(self, request: httpx.Request) -> httpx.Response:
        if not self.logged_in:
            return self._logged_out()
        try:
            body = {} if not request.content else __import__("json").loads(request.content)
        except ValueError:
            body = {}
        chat_id = str(body.get("chat_id") or "")
        self._counter += 1
        msg_id = f"sc:sent-{self._counter}"
        self.sent.append({**body, "msg_id": msg_id})
        if self.echo_on_send:
            self.add_message(
                chat_id,
                text=str(body.get("text") or ""),
                is_self=True,
                msg_id=msg_id,
                chat_type=str(body.get("chat_type") or "direct"),
            )
        return httpx.Response(
            200,
            json={
                "msg_id": msg_id,
                "ts": _iso(datetime.now(UTC)),
                "quote_applied": bool(body.get("reply_to_msg_id")) and self.quote_supported,
            },
        )

    def _send_file(self, request: httpx.Request) -> httpx.Response:
        if not self.logged_in:
            return self._logged_out()
        fields, filename = _parse_multipart(request)
        self._counter += 1
        msg_id = f"sc:file-{self._counter}"
        caption_id = None
        if fields.get("text"):
            caption_id = f"sc:caption-{self._counter}"
        self.sent_files.append(
            {
                "msg_id": msg_id,
                "caption_msg_id": caption_id,
                "chat_id": fields.get("chat_id", ""),
                "chat_type": fields.get("chat_type", ""),
                "text": fields.get("text", ""),
                "client_msg_id": fields.get("client_msg_id", ""),
                "filename": filename,
            }
        )
        return httpx.Response(
            200,
            json={"msg_id": msg_id, "ts": _iso(datetime.now(UTC)), "caption_msg_id": caption_id},
        )


def _parse_multipart(request: httpx.Request) -> tuple[dict[str, str], str]:
    """Split a multipart body into simple text fields plus the file name."""
    content_type = request.headers.get("content-type", "")
    match = re.search(r'boundary=([^;]+)', content_type)
    text = request.content.decode("utf-8", "ignore")
    fields: dict[str, str] = {}
    filename = ""
    if not match:
        return fields, filename
    boundary = "--" + match.group(1).strip().strip('"')
    for part in text.split(boundary):
        head, separator, body = part.partition("\r\n\r\n")
        if not separator:
            continue
        name = re.search(r'name="([^"]+)"', head)
        if not name:
            continue
        if body.endswith("\r\n"):
            body = body[:-2]
        fields[name.group(1)] = body
        found = re.search(r'filename="([^"]*)"', head)
        if found:
            filename = found.group(1)
    return fields, filename


def make_bridge(**kwargs: Any) -> FakeWeComBridge:
    return FakeWeComBridge(**kwargs)


__all__ = ["BRIDGE_BASE", "BRIDGE_HOST", "FakeWeComBridge", "make_bridge"]
