from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session as DbSession

from app.file_upload_limits import (
    FileUploadLimitExceeded,
    record_image_upload,
    record_web_image_upload,
)
from app.files import InvalidImageError, validate_image
from app.files import log_image_upload_rejected
from app.db import Base
from app.models import AgentSession, FileUploadEvent


def _image_bytes(image: Image.Image, format_name: str, **kwargs) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=format_name, **kwargs)
    return buffer.getvalue()


def test_validate_image_detects_actual_format_and_checks_mime():
    content = _image_bytes(Image.new("RGB", (2, 3)), "PNG")
    assert validate_image(content, "image/png", 1024) == "image/png"
    with pytest.raises(InvalidImageError, match="mismatched"):
        validate_image(content, "image/jpeg", 1024)


def test_validate_image_rejects_corrupt_data():
    with pytest.raises(InvalidImageError, match="invalid"):
        validate_image(b"\x89PNG\r\n\x1a\nnot-an-image", "image/png", 1024)


def test_validate_image_rejects_oversized_content_generated_in_test():
    max_size = 10 * 1024 * 1024
    content = b"x" * (max_size + 1)
    with pytest.raises(InvalidImageError, match="too large"):
        validate_image(content, "image/png", max_size)


def test_image_rejection_emits_structured_event(caplog):
    log_image_upload_rejected("web", "invalid_base64", 422)
    record = next(item for item in caplog.records if item.event_code == "FILE_IMAGE_REJECTED")
    assert record.event_source == "web"
    assert record.event_reason == "invalid_base64"
    assert record.event_status_code == 422


def test_validate_image_limits_animated_frames():
    frames = [Image.new("RGB", (1, 1), (index, 0, 0)) for index in range(11)]
    content = _image_bytes(frames[0], "GIF", save_all=True, append_images=frames[1:])
    with pytest.raises(InvalidImageError, match="frames") as error:
        validate_image(content, "image/gif", 1024)
    assert error.value.user_message == "В GIF или WebP слишком много кадров. Допускается не больше 10."


def test_validate_image_rejects_gif_with_one_thousand_frames():
    import struct

    content = bytearray(b"GIF89a")
    content.extend(struct.pack("<HHBBB", 1, 1, 0x80, 0, 0))
    content.extend(b"\x00\x00\x00\xff\xff\xff")
    for _ in range(1000):
        content.extend(b"\x21\xf9\x04\x00\x00\x00\x00\x00")
        content.extend(b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00")
        content.extend(b"\x02\x02\x44\x01\x00\x00")
    content.append(0x3B)
    with pytest.raises(InvalidImageError, match="frames"):
        validate_image(bytes(content), "image/gif", 1024 * 1024)


def test_validate_image_limits_pixels():
    content = _image_bytes(Image.new("RGB", (5001, 5000)), "PNG", optimize=True)
    with pytest.raises(InvalidImageError, match="dimensions"):
        validate_image(content, "image/png", 1024 * 1024)


@pytest.fixture
def upload_quota_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(
        bind=engine,
        tables=[AgentSession.__table__, FileUploadEvent.__table__],
    )
    try:
        with DbSession(engine) as db:
            yield db
    finally:
        engine.dispose()


def test_web_image_quota_limits_five_attempts_per_rolling_hour(upload_quota_db):
    db = upload_quota_db
    session = AgentSession(source="web")
    db.add(session)
    db.commit()
    now = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

    for _ in range(5):
        record_web_image_upload(db, session.id, now=now)

    with pytest.raises(FileUploadLimitExceeded) as error:
        record_web_image_upload(db, session.id, now=now + timedelta(seconds=1))
    assert error.value.retry_after_seconds == 3599


def test_web_image_quota_limits_twenty_attempts_per_rolling_day(upload_quota_db):
    db = upload_quota_db
    session = AgentSession(source="web")
    db.add(session)
    db.commit()
    now = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    db.add_all(
        FileUploadEvent(
            session_id=session.id,
            uploaded_at=now - timedelta(hours=2, minutes=index),
        )
        for index in range(19)
    )
    db.commit()

    record_web_image_upload(db, session.id, now=now)
    with pytest.raises(FileUploadLimitExceeded) as error:
        record_web_image_upload(db, session.id, now=now + timedelta(seconds=1))
    assert error.value.retry_after_seconds > 0


def test_telegram_image_quota_is_tracked_per_chat(upload_quota_db):
    db = upload_quota_db
    first_chat = AgentSession(source="telegram", external_id="chat-1")
    second_chat = AgentSession(source="telegram", external_id="chat-2")
    db.add_all([first_chat, second_chat])
    db.commit()
    now = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

    for _ in range(5):
        record_image_upload(db, first_chat.id, source="telegram", now=now)
    with pytest.raises(FileUploadLimitExceeded):
        record_image_upload(
            db, first_chat.id, source="telegram", now=now + timedelta(seconds=1)
        )

    # A separate Telegram chat has its own allowance.
    record_image_upload(db, second_chat.id, source="telegram", now=now)
