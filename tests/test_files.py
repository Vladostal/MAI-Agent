from io import BytesIO

import pytest
from PIL import Image

from app.files import InvalidImageError, validate_image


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
