"""Validation for image attachments received through Web and Telegram."""

from __future__ import annotations

import logging
from io import BytesIO

from PIL import Image, UnidentifiedImageError


MAX_IMAGE_PIXELS = 25_000_000
MAX_IMAGE_FRAMES = 10
SUPPORTED_FORMATS = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}
logger = logging.getLogger(__name__)


def log_image_upload_rejected(source: str, reason: str, status_code: int) -> None:
    """Write a structured security event without attachment data or user IDs."""
    logger.warning(
        "FILE_IMAGE_REJECTED source=%s reason=%s status_code=%d",
        source,
        reason,
        status_code,
        extra={
            "event_code": "FILE_IMAGE_REJECTED",
            "event_source": source,
            "event_reason": reason,
            "event_status_code": status_code,
        },
    )


class InvalidImageError(ValueError):
    """An attachment is not a supported, safe image."""

    @property
    def user_message(self) -> str:
        return {
            "Image is too large": "Изображение слишком большое. Выберите файл меньшего размера.",
            "Unsupported or mismatched image format": (
                "Формат изображения не поддерживается или не совпадает с содержимым файла."
            ),
            "Image dimensions exceed the limit": (
                "Изображение превышает ограничение в 25 мегапикселей."
            ),
            "Image has too many frames": (
                "В GIF или WebP слишком много кадров. Допускается не больше 10."
            ),
            "Image data is invalid": (
                "Не удалось прочитать изображение: файл повреждён или имеет неверный формат."
            ),
        }.get(str(self), "Не удалось проверить изображение.")


def validate_image(
    content: bytes, declared_mime_type: str | None, max_size_bytes: int
) -> str:
    """Validate byte size, image signature, dimensions, and animation frame count.

    Returns the MIME type inferred from the image format. The caller's MIME
    type is checked against the detected format, never used to identify it.
    """
    if len(content) > max_size_bytes:
        raise InvalidImageError("Image is too large")

    try:
        with Image.open(BytesIO(content)) as image:
            mime_type = SUPPORTED_FORMATS.get(image.format or "")
            if mime_type is None or (
                declared_mime_type is not None and declared_mime_type.lower() != mime_type
            ):
                raise InvalidImageError("Unsupported or mismatched image format")
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise InvalidImageError("Image dimensions exceed the limit")
            frame_count = getattr(image, "n_frames", 1)
            if frame_count > MAX_IMAGE_FRAMES:
                raise InvalidImageError("Image has too many frames")
            image.verify()
    except InvalidImageError:
        raise
    except (
        UnidentifiedImageError,
        OSError,
        EOFError,
        SyntaxError,
        ValueError,
        Image.DecompressionBombError,
    ) as exc:
        raise InvalidImageError("Image data is invalid") from exc
    return mime_type
