from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..deps import AdaptersDep, CurrentUser, SettingsDep
from ..services import wecom_callback
from ..services.ingest import InboundMessageData, ingest_message

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/wecom", tags=["wecom"])

_CALLBACK_TEXT_TYPES = {
    "text": "",
    "image": "[图片]",
    "voice": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "location": "[位置]",
    "link": "[链接]",
    "mixed": "[消息]",
}


async def ingest_callback_message(
    session: AsyncSession,
    *,
    settings: Any,
    adapters: Any,
    bus: Any,
    owner_id: str,
    inner: dict[str, str],
) -> Any:
    """Turn one decrypted application-callback push into an inbox row.

    The callback endpoint used to verify and acknowledge only, so a WeCom user
    replying to an application-identity message (the 「多IM集成」 chat that
    Relay used to fall back to) was silently lost. This ingests the push under
    the same conversation key the application send path uses (direct chats are
    keyed by the peer's userid; a group push carries ``ChatId``). Events (menus,
    enter/leave, subscribe) are not messages and return None.

    Personal-identity traffic does NOT arrive here — a reply in the operator's
    own chat with a colleague is read by the MCP mirror. This is only the
    fallback for application-identity conversations, so it never changes the
    identity of the main path.
    """
    msg_type = str(inner.get("MsgType") or "").strip().lower()
    if msg_type in {"", "event"} or msg_type not in _CALLBACK_TEXT_TYPES:
        return None
    sender = str(inner.get("FromUserName") or "").strip()
    if not sender:
        return None
    msg_id = str(inner.get("MsgId") or "").strip()
    if not msg_id:
        # A callback without MsgId (some legacy pushes) still needs a stable
        # dedupe key: hash the identifying fields.
        msg_id = "h" + hashlib.sha1(
            json.dumps(
                {
                    "from": sender,
                    "time": inner.get("CreateTime"),
                    "type": msg_type,
                    "content": inner.get("Content") or inner.get("MediaId") or "",
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()[:24]

    chat_id = str(inner.get("ChatId") or "").strip()
    chat_type = "group" if chat_id else "direct"
    if not chat_id:
        chat_id = sender

    text = str(inner.get("Content") or "").strip()
    if not text:
        text = _CALLBACK_TEXT_TYPES.get(msg_type) or "[消息]"

    created: datetime | None = None
    raw_time = str(inner.get("CreateTime") or "").strip()
    if raw_time:
        try:
            created = datetime.fromtimestamp(int(raw_time), tz=UTC)
        except (ValueError, OverflowError, OSError):
            created = None

    sender_name = sender
    resolver = getattr(adapters.get("wecom") if adapters is not None else None, "_member_name", None)
    if resolver is not None:
        try:
            resolved = await resolver(sender)
        except Exception:  # noqa: BLE001 - attribution is best effort
            resolved = ""
        if resolved:
            sender_name = resolved

    data_raw = {
        "source": "wecom_callback",
        "msgtype": msg_type,
        "msgid": msg_id,
        "from": sender,
        "agentid": str(inner.get("AgentID") or ""),
        "create_time": raw_time,
    }
    return await ingest_message(
        session,
        settings=settings,
        bus=bus,
        owner_id=owner_id,
        adapters=adapters,
        data=InboundMessageData(
            platform="wecom",
            platform_msg_id=f"wecom_app_{msg_id}",
            text=text,
            chat_id=chat_id,
            chat_type=chat_type,
            sender_platform_id=sender,
            sender_name=sender_name,
            content_type=msg_type if msg_type in {"text", "image", "file", "voice", "video"} else "text",
            direction="inbound",
            platform_created_at=created,
            raw=data_raw,
        ),
    )


def _require_callback_config(settings) -> tuple[str, str]:
    token = getattr(settings, "wecom_callback_token", "") or ""
    aes_key = getattr(settings, "wecom_callback_aes_key", "") or ""
    if not token or not aes_key:
        raise HTTPException(
            status_code=400,
            detail="企微回调未配置：需要 WECOM_CALLBACK_TOKEN 和 WECOM_CALLBACK_AES_KEY",
        )
    return token, aes_key


@router.get("/events")
async def wecom_events_verify(
    settings: SettingsDep,
    msg_signature: str = "",
    timestamp: str = "",
    nonce: str = "",
    echostr: str = "",
) -> PlainTextResponse:
    """URL verification handshake for the WeCom callback configuration.

    WeCom sends a GET with an encrypted ``echostr``; the URL only validates if we
    decrypt it and echo the plaintext back. No session is required — WeCom cannot
    log in — so the signature is the only credential.
    """
    token, aes_key = _require_callback_config(settings)
    try:
        plain = wecom_callback.verify(
            token=token,
            aes_key=aes_key,
            corp_id=settings.wecom_corp_id,
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            encrypt=echostr,
        )
    except wecom_callback.WeComCryptoError as exc:
        logger.warning("wecom callback verify rejected: %s", exc)
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return PlainTextResponse(plain)


@router.post("/events")
async def wecom_events(
    request: Request,
    settings: SettingsDep,
    msg_signature: str = "",
    timestamp: str = "",
    nonce: str = "",
) -> PlainTextResponse:
    """Receive a message push from WeCom.

    A signed push is decrypted and, for message types, ingested here when the
    deployment has an owner to attach it to. That covers replies to
    application-identity conversations (the 「多IM集成」 chat Relay fell back to
    before the MCP fix); personal-identity replies are read by the MCP mirror.
    The endpoint still answers ``success`` even when ingestion fails: WeCom
    retries any non-200 response and would flood the callback.
    """
    token, aes_key = _require_callback_config(settings)
    body = (await request.body()).decode("utf-8", "replace")
    fields = wecom_callback.parse_xml_fields(body)
    encrypt = fields.get("Encrypt", "")
    try:
        plain = wecom_callback.verify(
            token=token,
            aes_key=aes_key,
            corp_id=settings.wecom_corp_id,
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            encrypt=encrypt,
        )
    except wecom_callback.WeComCryptoError as exc:
        logger.warning("wecom callback message rejected: %s", exc)
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    inner = wecom_callback.parse_xml_fields(plain)
    msg_type = inner.get("MsgType")
    sender = inner.get("FromUserName")
    ingested = None
    state = getattr(request.app, "state", None)
    db = getattr(state, "db", None) if state is not None else None
    bus = getattr(state, "bus", None) if state is not None else None
    if settings.enable_real_channels and not settings.demo_mode and msg_type not in {"event", None}:
        try:
            from ..services.realtime import find_any_owner

            adapters = getattr(state, "adapters", None) if state is not None else None
            owner_id = await find_any_owner(db) if db is not None else None
            if db is not None and bus is not None and adapters is not None and owner_id:
                async with db.session() as session:
                    ingested = await ingest_callback_message(
                        session,
                        settings=settings,
                        adapters=adapters,
                        bus=bus,
                        owner_id=owner_id,
                        inner=inner,
                    )
        except Exception:  # noqa: BLE001 - WeCom must always get "success"
            logger.warning("wecom callback ingest failed", exc_info=True)
    logger.info(
        "wecom callback message: msgtype=%s from=%s ingested=%s",
        msg_type,
        sender,
        bool(ingested),
    )
    return PlainTextResponse("success")


@router.get("/jsapi-config")
async def jsapi_config(
    url: str,
    user: CurrentUser,
    settings: SettingsDep,
    adapters: AdaptersDep,
) -> dict:
    if settings.demo_mode:
        return {
            "demo": True,
            "corp_id": "demo-corp",
            "agent_id": "0",
            "timestamp": 0,
            "nonce_str": "demo",
            "signature": "demo",
            "url": url,
        }
    adapter = adapters.get("wecom")
    if not hasattr(adapter, "jsapi_config"):
        raise HTTPException(status_code=400, detail="当前企微 adapter 不支持 JS-SDK 签名")
    try:
        return await adapter.jsapi_config(url)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
