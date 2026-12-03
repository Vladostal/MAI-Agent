from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session as DbSession

from app.file_upload_limits import FileUploadLimitExceeded, record_web_image_upload
from app.files import InvalidImageError, validate_image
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


def test_validate_image_limits_animated_frames():
    frames = [Image.new("RGB", (1, 1), (index, 0, 0)) for index in range(11)]
    content = _image_bytes(frames[0], "GIF", save_all=True, append_images=frames[1:])
    with pytest.raises(InvalidImageError, match="frames") as error:
        validate_image(content, "image/gif", 1024)
    assert error.value.user_message == "В GIF или WebP слишком много кадров. Допускается не больше 10."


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
