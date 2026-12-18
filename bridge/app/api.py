"""The ten frozen HTTP endpoints (``docs/wecom-p0-taskboard.md`` section 1.2).

Routes stay thin: authentication is a router dependency, the service owns all
semantics, and every error leaves through the shared envelope.
"""
from __future__ import annotations

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import Response

from .auth import require_relay_token
from .errors import BridgeError
from .models import (
    CapabilitiesResponse,
    ContactsResponse,
    ConversationsResponse,
    HealthResponse,
    MembersResponse,
    MessagesResponse,
    SelfResponse,
    SendFileResponse,
    SendRequest,
    SendResponse,
)
from .service import BridgeService, content_disposition

router = APIRouter(prefix="/v1", dependencies=[Depends(require_relay_token)])


def _service(request: Request) -> BridgeService:
    return request.app.state.service


@router.get("/health", response_model=HealthResponse)
async def get_health(request: Request) -> HealthResponse:
    return await _service(request).health()


@router.get("/self", response_model=SelfResponse)
async def get_self(request: Request) -> SelfResponse:
    return await _service(request).self_info()


@router.get("/capabilities", response_model=CapabilitiesResponse)
async def get_capabilities(request: Request) -> CapabilitiesResponse:
    return await _service(request).capabilities()


@router.get("/conversations", response_model=ConversationsResponse)
async def get_conversations(
    request: Request,
    since: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1),
) -> ConversationsResponse:
    return await _service(request).conversations(since_raw=since, limit=limit)


@router.get("/messages", response_model=MessagesResponse)
async def get_messages(
    request: Request,
    chat_id: str = Query(..., min_length=1, max_length=180),
    since: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1),
    cursor: str | None = Query(default=None),
) -> MessagesResponse:
    return await _service(request).messages(
        chat_id=chat_id, since_raw=since, limit=limit, cursor=cursor
    )


@router.get("/messages/{msg_id}/resources/{resource_id}")
async def download_resource(
    request: Request, msg_id: str, resource_id: str
) -> Response:
    payload = await _service(request).download_resource(
        msg_id=msg_id, resource_id=resource_id
    )
    return Response(
        content=payload.data,
        media_type=payload.mime,
        headers={
            "Content-Disposition": content_disposition(payload.filename),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/send", response_model=SendResponse)
async def send_text(request: Request, payload: SendRequest) -> SendResponse:
    return await _service(request).send_text(payload)


@router.post("/send-file", response_model=SendFileResponse)
async def send_file(
    request: Request,
    chat_id: str = Form(..., min_length=1, max_length=180),
    chat_type: str = Form(default="direct"),
    text: str | None = Form(default=None),
    client_msg_id: str | None = Form(default=None),
    file: UploadFile = File(...),
) -> SendFileResponse:
    settings = request.app.state.settings
    # Read at most one byte past the cap so an oversized upload is rejected
    # without loading an unbounded body into memory.
    data = await file.read(settings.max_file_bytes + 1)
    if len(data) > settings.max_file_bytes:
        raise BridgeError.file_too_large(
            f"文件超过 {settings.max_file_bytes} 字节上限"
        )
    return await _service(request).send_file(
        chat_id=chat_id,
        chat_type=chat_type,
        text=text,
        data=data,
        filename=file.filename or "upload.bin",
        mime=file.content_type or "application/octet-stream",
        client_msg_id=client_msg_id,
    )


@router.get("/contacts", response_model=ContactsResponse)
async def get_contacts(
    request: Request,
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1),
) -> ContactsResponse:
    return await _service(request).contacts(query=q, limit=limit)


@router.get("/conversations/{chat_id}/members", response_model=MembersResponse)
async def get_members(request: Request, chat_id: str) -> MembersResponse:
    return await _service(request).members(chat_id=chat_id)


__all__ = ["router"]
