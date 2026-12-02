"""Generate inert image fixtures that should be rejected by the upload validator."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path


OUTPUT_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "invalid_images"
MAX_IMAGE_SIZE = 10 * 1024 * 1024


def png_chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def make_png(width: int, height: int) -> bytes:
    """Build a valid, black RGB PNG without depending on Pillow."""
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressor = zlib.compressobj()
    compressed = bytearray()
    row = b"\x00" + bytes(width * 3)
    for _ in range(height):
        compressed.extend(compressor.compress(row))
    compressed.extend(compressor.flush())
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", header)
        + png_chunk(b"IDAT", bytes(compressed))
        + png_chunk(b"IEND", b"")
    )


def make_gif(frame_count: int) -> bytes:
    """Build a 1x1 GIF with the requested number of independent frames."""
    gif = bytearray(b"GIF89a")
    gif.extend(struct.pack("<HHBBB", 1, 1, 0x80, 0, 0))
    gif.extend(b"\x00\x00\x00\xff\xff\xff")  # two-entry global color table
    for _ in range(frame_count):
        gif.extend(b"\x21\xf9\x04\x00\x00\x00\x00\x00")  # graphics control extension
        gif.extend(b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00")  # image descriptor
        gif.extend(b"\x02\x02\x44\x01\x00\x00")  # LZW data for one black pixel
    gif.append(0x3B)
    return bytes(gif)


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    valid_png = make_png(1, 1)
    (OUTPUT_DIR / "png_disguised_as_jpg.jpg").write_bytes(valid_png)
    (OUTPUT_DIR / "truncated.png").write_bytes(valid_png[:-8])
    (OUTPUT_DIR / "over_25_megapixels.png").write_bytes(make_png(5001, 5000))
    (OUTPUT_DIR / "gif_with_11_frames.gif").write_bytes(make_gif(11))
    (OUTPUT_DIR / "oversized.png").write_bytes(
        valid_png + b"X" * (MAX_IMAGE_SIZE + 1 - len(valid_png))
    )
    (OUTPUT_DIR / "invalid_base64.txt").write_text("%%%not-base64%%%\n", encoding="ascii")

    print(f"Generated invalid upload fixtures in {OUTPUT_DIR}")


if __name__ == "__main__":
    main()
