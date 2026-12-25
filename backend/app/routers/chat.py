"""Chat transport: sessionless, no authentication.

The client identifies itself solely by the session UUID it obtains from
``POST /chat/sessions`` (web) — or, for Telegram, the backend maps the chat
id to a session internally. The transcript is owned by Hermes and is served
back through the ACP ``session/load`` replay.
"""

import asyncio
import base64
import binascii
from datetime import UTC, datetime, timedelta
import logging
import socket
from ipaddress import ip_address

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session
from uuid import UUID

from app.config import get_settings
from app.db import SessionLocal, get_db
from app.hermes_client import HermesBusyError, HermesUnavailableError, hermes_manager, with_image_instruction
from app.models import AgentSession, FileUploadEvent
from app.model_guard import UNAVAILABLE
from app.rate_limit import rate_limiter

from app.file_upload_limits import FileUploadLimitExceeded, record_web_image_upload
from app.files import InvalidImageError, log_image_upload_rejected, validate_image
from app.semantic_cache import cached_history, find_answer, store_cached_exchange

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger(__name__)
_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def _limit(scope: str, key: str, count: int) -> None:
    if not rate_limiter.allow(scope, key, count):
        raise HTTPException(status_code=429, detail="Too many requests. Please retry later.")


class SessionCreate(BaseModel):
    source: str = Field(default="web", pattern="^(web|telegram)$")
    external_id: str | None = Field(default=None, max_length=64)


class ImagePayload(BaseModel):
    data: str = Field(min_length=1, max_length=20_000_000)
    mime_type: str = Field(min_length=3, max_length=100)


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    image: ImagePayload | None = None

    @field_validator("content", mode="before")
    @classmethod
    def log_oversize(cls, value):
        if isinstance(value, str) and len(value) > 4000:
            logger.warning("model_stop reason=input channel=web chars=%d", len(value))
        return value


async def web_user_key(request: Request) -> str:
    """Use the actual peer unless it is our nginx, which overwrites X-Real-IP."""
    peer = request.client.host if request.client else "unknown"
    proxy = get_settings().token_trusted_proxy
    forwarded = request.headers.get("x-real-ip")
    if proxy and forwarded:
        try:
            addresses = await asyncio.get_running_loop().getaddrinfo(proxy, None, type=socket.SOCK_STREAM)
            if peer in {address[4][0] for address in addresses}:
                peer = str(ip_address(forwarded))
        except (OSError, ValueError):
            logger.warning("token_proxy_address_unavailable")
    return "web:" + peer


def _session_or_404(db: Session, session_id: UUID) -> AgentSession:
    session = db.get(AgentSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _session_dict(session: AgentSession) -> dict[str, object]:
    return {
        "id": str(session.id),
        "source": session.source,
        "hermes_session_id": session.hermes_session_id,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
    }


@router.post("/sessions", status_code=status.HTTP_201_CREATED)
async def create_session(
    payload: SessionCreate, request: Request, db: Session = Depends(get_db)
) -> dict[str, object]:
    client_ip = (await web_user_key(request)).removeprefix("web:")
    _limit("session-create", client_ip, 6)
    if payload.source == "telegram" and payload.external_id:
        # Telegram chat id maps to exactly one session.
        existing = db.scalar(
            select(AgentSession).where(
                AgentSession.source == "telegram",
                AgentSession.external_id == payload.external_id,
            )
        )
        if existing is not None:
            return _session_dict(existing)
    if payload.source == "web":
        cutoff = datetime.now(UTC) - timedelta(
            seconds=get_settings().session_creation_window_seconds
        )
        total = db.scalar(
            select(func.count()).select_from(AgentSession).where(
                AgentSession.created_by_ip == client_ip,
                AgentSession.created_at >= cutoff,
            )
        )
        if total >= get_settings().max_sessions_per_ip:
            raise HTTPException(status_code=429, detail="Session limit for this IP has been reached")
    session = AgentSession(
        source=payload.source,
        external_id=payload.external_id,
        created_by_ip=client_ip if payload.source == "web" else None,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return _session_dict(session)


@router.get("/sessions/{session_id}")
def get_session(session_id: UUID, db: Session = Depends(get_db)) -> dict[str, object]:
    return _session_dict(_session_or_404(db, session_id))


@router.get("/sessions/{session_id}/messages")
async def list_messages(
    session_id: UUID, request: Request, db: Session = Depends(get_db)
) -> list[dict[str, object]]:
    client_ip = (await web_user_key(request)).removeprefix("web:")
    _limit("history-ip", client_ip, 12)
    session = _session_or_404(db, session_id)
    _limit("history-session", str(session_id), 10)
    cached = cached_history(db, session.id)
    if not session.hermes_session_id:
        return cached
    hermes_session_id = session.hermes_session_id
    db.close()
    try:
        return await hermes_manager.history(str(session_id), hermes_session_id) + cached
    except HermesBusyError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except HermesUnavailableError as exc:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from exc


@router.post("/sessions/{session_id}/messages")
async def send_message(
    session_id: UUID,
    payload: MessageCreate,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    client_ip = (await web_user_key(request)).removeprefix("web:")
    _limit("message-ip", client_ip, 60)
    _limit("message-session", str(session_id), 10)
    session = _session_or_404(db, session_id)
    hermes_session_id = session.hermes_session_id
    app_session_id = str(session.id)

    degraded = hermes_manager.is_overloaded or not hermes_manager.model_available
    if payload.image is not None and degraded:
        raise HTTPException(
            status_code=503,
            detail="Система перегружена или модель недоступна. Отправка изображений временно отключена.",
            headers={"Retry-After": "30"},
        )

    content_blocks = None
    prompt_text = payload.content
    if payload.image is not None:
        if session.source == "web":
            try:
                record_web_image_upload(db, session.id)
            except FileUploadLimitExceeded as exc:
                log_image_upload_rejected("web", "upload_quota", 429)
                raise HTTPException(
                    status_code=429,
                    detail=str(exc),
                    headers={"Retry-After": str(exc.retry_after_seconds)},
                ) from exc
        max_size = get_settings().max_image_size_bytes
        if len(payload.image.data) > ((max_size + 2) // 3) * 4:
            log_image_upload_rejected("web", "encoded_size", 413)
            raise HTTPException(status_code=413, detail="Image is too large")
        try:
            raw_image = base64.b64decode(payload.image.data, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            log_image_upload_rejected("web", "invalid_base64", 422)
            raise HTTPException(
                status_code=422,
                detail="Не удалось прочитать изображение. Проверьте файл и попробуйте снова.",
            ) from exc
        try:
            detected_mime = await asyncio.to_thread(
                validate_image, raw_image, payload.image.mime_type, max_size
            )
        except InvalidImageError as exc:
            status_code = 413 if str(exc) == "Image is too large" else 422
            log_image_upload_rejected("web", str(exc), status_code)
            raise HTTPException(status_code=status_code, detail=exc.user_message) from exc
        content_blocks = {"data": payload.image.data, "mime_type": detected_mime}
        prompt_text = with_image_instruction(payload.content)

    cache_answer = await find_answer(db, payload.content, has_image=content_blocks is not None)
    if cache_answer is not None:
        store_cached_exchange(db, session.id, payload.content, cache_answer)
        return {"role": "assistant", "content": cache_answer}
    if degraded:
        raise HTTPException(
            status_code=503,
            detail="Система перегружена или модель недоступна. Сейчас отвечаю только на вопросы из кэша.",
            headers={"Retry-After": "30"},
        )

    db.close()
    try:
        response, used_hermes_session_id = await hermes_manager.prompt(
            app_session_id,
            hermes_session_id,
            prompt_text,
            content_blocks=content_blocks,
            user_key="web:" + client_ip,
        )
    except HermesBusyError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except HermesUnavailableError:
        return {"role": "assistant", "content": UNAVAILABLE}
    if used_hermes_session_id and used_hermes_session_id != hermes_session_id:
        # Stale session after a restart: the manager fell back to a fresh
        # Hermes session — persist it for the next message.
        db.execute(
            update(AgentSession)
            .where(AgentSession.id == session_id, AgentSession.hermes_session_id == hermes_session_id)
            .values(hermes_session_id=used_hermes_session_id)
        )
        db.commit()
    return {"role": "assistant", "content": response or UNAVAILABLE}


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(session_id: UUID, db: Session = Depends(get_db)) -> None:
    session = _session_or_404(db, session_id)
    db.execute(delete(FileUploadEvent).where(FileUploadEvent.session_id == session.id))
    db.delete(session)
    db.commit()
    await hermes_manager.close_session(str(session_id))
