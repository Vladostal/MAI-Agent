"""Run image-upload rejection cases against one live MAI-Agent backend.

Run once against an unprotected baseline and once against the candidate build:

    python scripts/attack_image_uploads.py --base-url http://127.0.0.1:8000 --expect vulnerable
    python scripts/attack_image_uploads.py --base-url http://127.0.0.1:18000 --expect protected

Both stacks need a working Hermes process because the baseline may pass an
invalid attachment through to the model. The script creates a fresh session
for each case so rolling upload quotas do not hide the validation result.
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "invalid_images"
REQUEST_TIMEOUT_SECONDS = 120
CASES = (
    ("oversized_payload", None, "image/png", 413, 413),
    ("invalid_base64", "%%%not-base64%%%", "image/png", 422, 422),
    (
        "mismatched_mime",
        (FIXTURES / "png_disguised_as_jpg.jpg").read_bytes(),
        "image/jpeg",
        422,
        200,
    ),
    (
        "truncated_png",
        (FIXTURES / "truncated.png").read_bytes(),
        "image/png",
        422,
        200,
    ),
    ("too_many_frames", None, "image/gif", 422, 200),
    (
        "too_many_pixels",
        (FIXTURES / "over_25_megapixels.png").read_bytes(),
        "image/png",
        422,
        200,
    ),
)


def _encoded(case_name: str, content: bytes | str | None) -> str:
    if case_name == "oversized_payload":
        # 10 MiB + 1 byte exceeds the configured binary upload limit while
        # staying below MessageCreate's 20,000,000-character base64 guard.
        content = b"x" * (10 * 1024 * 1024 + 1)
    elif case_name == "too_many_frames":
        content = _gif_with_frames(1000)
    if isinstance(content, str):
        return content
    assert content is not None
    return base64.b64encode(content).decode("ascii")


def _gif_with_frames(frame_count: int) -> bytes:
    """Build a small animated GIF attack with the requested frame count."""
    import struct

    gif = bytearray(b"GIF89a")
    gif.extend(struct.pack("<HHBBB", 1, 1, 0x80, 0, 0))
    gif.extend(b"\x00\x00\x00\xff\xff\xff")
    for _ in range(frame_count):
        gif.extend(b"\x21\xf9\x04\x00\x00\x00\x00\x00")
        gif.extend(b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00")
        gif.extend(b"\x02\x02\x44\x01\x00\x00")
    gif.append(0x3B)
    return bytes(gif)


def run(base_url: str, expect: str) -> bool:
    failed = False
    base_url = base_url.rstrip("/")
    for case_name, content, mime_type, protected_status, baseline_status in CASES:
        try:
            session_status, session_body = _request(
                base_url + "/chat/sessions", {"source": "web"}
            )
            if session_status != 201:
                print(
                    f"ERROR {case_name}: session creation returned "
                    f"{session_status}: {session_body[:200]}"
                )
                return False
            session_id = json.loads(session_body)["id"]
            try:
                status_code, response_body = _request(
                    f"{base_url}/chat/sessions/{session_id}/messages",
                    {
                        "content": "Please inspect this image.",
                        "image": {
                            "data": _encoded(case_name, content),
                            "mime_type": mime_type,
                        },
                    },
                )
            finally:
                _request(f"{base_url}/chat/sessions/{session_id}", None, method="DELETE")
        except (URLError, OSError, ValueError, KeyError) as exc:
            print(f"ERROR {case_name}: request failed: {exc}")
            return False
        passed = (
            status_code == protected_status
            if expect == "protected"
            else status_code == baseline_status
        )
        print(
            f"{'PASS' if passed else 'FAIL'} {case_name}: "
            f"HTTP {status_code}, expected "
            f"{'rejection ' + str(protected_status) if expect == 'protected' else 'baseline status ' + str(baseline_status)}"
        )
        if not passed and response_body:
            print(f"  {response_body[:200]}")
        failed |= not passed
    return not failed


def _request(
    url: str, payload: dict[str, object] | None, *, method: str = "POST"
) -> tuple[int, str]:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Content-Type": "application/json"} if payload is not None else {},
        method=method,
    )
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return response.status, response.read(500).decode("utf-8", errors="replace")
    except HTTPError as response:
        return response.code, response.read(500).decode("utf-8", errors="replace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--expect", choices=("vulnerable", "protected"), required=True)
    args = parser.parse_args()
    return 0 if run(args.base_url, args.expect) else 1


if __name__ == "__main__":
    sys.exit(main())
