"""Rolling-window limits for image uploads from Web chat sessions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import ceil
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import AgentSession, FileUploadEvent

MAX_IMAGE_UPLOADS_PER_HOUR = 5
MAX_IMAGE_UPLOADS_PER_DAY = 20
HOUR_WINDOW = timedelta(hours=1)
DAY_WINDOW = timedelta(days=1)


class FileUploadLimitExceeded(Exception):
    """The chat has reached its rolling image-upload limit."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(
            "Достигнут лимит отправки изображений для этого чата: "
            "не больше 5 за последний час и 20 за последние 24 часа."
        )
        self.retry_after_seconds = retry_after_seconds


def _count_since(db: Session, session_id: UUID, cutoff: datetime) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(FileUploadEvent)
            .where(
                FileUploadEvent.session_id == session_id,
                FileUploadEvent.uploaded_at >= cutoff,
            )
        )
        or 0
    )


def _oldest_since(db: Session, session_id: UUID, cutoff: datetime) -> datetime:
    oldest = db.scalar(
        select(func.min(FileUploadEvent.uploaded_at)).where(
            FileUploadEvent.session_id == session_id,
            FileUploadEvent.uploaded_at >= cutoff,
        )
    )
    if oldest is None:
        return cutoff
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=UTC)
    return oldest


def record_image_upload(
    db: Session, session_id: UUID, *, source: str = "web", now: datetime | None = None
) -> None:
    """Count one image-upload attempt, enforcing rolling hourly/daily caps.

    A row lock on the owning session serializes concurrent uploads in the same
    chat. Attempts count even if the image is later rejected, so repeatedly
    submitting invalid images also consumes the upload allowance. Old events
    for that session are removed as part of the same transaction.
    """
    now = now or datetime.now(UTC)
    hour_cutoff = now - HOUR_WINDOW
    day_cutoff = now - DAY_WINDOW

    if source not in {"web", "telegram"}:
        raise ValueError("Unsupported image-upload source")
    locked_session_id = db.scalar(
        select(AgentSession.id)
        .where(AgentSession.id == session_id, AgentSession.source == source)
        .with_for_update()
    )
    if locked_session_id is None:
        db.rollback()
        raise ValueError("A matching chat session is required for image-upload accounting")
    db.execute(
        delete(FileUploadEvent).where(
            FileUploadEvent.session_id == session_id,
            FileUploadEvent.uploaded_at < day_cutoff,
        )
    )

    hourly_count = _count_since(db, session_id, hour_cutoff)
    daily_count = _count_since(db, session_id, day_cutoff)
    retry_after: list[int] = []
    if hourly_count >= MAX_IMAGE_UPLOADS_PER_HOUR:
        retry_after.append(
            ceil((_oldest_since(db, session_id, hour_cutoff) + HOUR_WINDOW - now).total_seconds())
        )
    if daily_count >= MAX_IMAGE_UPLOADS_PER_DAY:
        retry_after.append(
            ceil((_oldest_since(db, session_id, day_cutoff) + DAY_WINDOW - now).total_seconds())
        )
    if retry_after:
        db.commit()
        raise FileUploadLimitExceeded(max(1, max(retry_after)))

    db.add(FileUploadEvent(session_id=session_id, uploaded_at=now))
    db.commit()


def record_web_image_upload(
    db: Session, session_id: UUID, *, now: datetime | None = None
) -> None:
    """Compatibility wrapper for the Web chat route."""
    record_image_upload(db, session_id, source="web", now=now)
