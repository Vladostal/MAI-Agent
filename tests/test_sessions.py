"""Sessionless chat API: sessions are the only unit of user context.

The Hermes ACP layer (``hermes_manager``) is mocked; the database is real.
"""
import base64
import time
from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID

from PIL import Image

import pytest
from app import hermes_client
from app.hermes_client import hermes_manager, with_image_instruction


def _mock_hermes(monkeypatch, hermes_session_id="hermes-abc-123"):
    """Install a scripted hermes_manager: start_session / prompt / history."""
    state = {"hermes_session_id": hermes_session_id, "closed": [], "starts": 0, "prompts": []}

    async def fake_start(session_id):
        state["starts"] += 1
        return state["hermes_session_id"]

    async def fake_prompt(session_id, hermes_session_id, text, content_blocks=None, *, user_key=None):
        state["prompts"].append(content_blocks)
        if content_blocks is not None:
            return f"answered-image:{content_blocks['mime_type']}", state["hermes_session_id"]
        return f"answered:{text}", state["hermes_session_id"]

    async def fake_history(session_id, hermes_session_id):
        if hermes_session_id is None:
            return []
        return [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "answered:first"},
        ]

    async def fake_close(session_id):
        state["closed"].append(session_id)

    monkeypatch.setattr(hermes_manager, "start_session", fake_start)
    monkeypatch.setattr(hermes_manager, "prompt", fake_prompt)
    monkeypatch.setattr(hermes_manager, "history", fake_history)
    monkeypatch.setattr(hermes_manager, "close_session", fake_close)
    return state


def test_create_session_is_lazy_and_returns_uuid(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    response = client.post("/chat/sessions", json={})
    assert response.status_code == 201
    body = response.json()
    UUID(body["id"])  # raises if not a UUID
    assert body["source"] == "web"
    assert body["hermes_session_id"] is None
    assert state["starts"] == 0


def test_get_session_and_404(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    got = client.get(f"/chat/sessions/{session_id}")
    assert got.status_code == 200
    assert got.json()["id"] == session_id
    assert client.get("/chat/sessions/00000000-0000-0000-0000-000000000000").status_code == 404


def test_send_message_replies_and_history_is_served(client, monkeypatch):
    _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]

    sent = client.post(
        f"/chat/sessions/{session_id}/messages", json={"content": "привет"}
    )
    assert sent.status_code == 200
    assert sent.json() == {"role": "assistant", "content": "answered:привет"}

    history = client.get(f"/chat/sessions/{session_id}/messages")
    assert history.status_code == 200
    assert history.json() == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answered:first"},
    ]


def test_cache_hit_skips_hermes_and_is_kept_in_web_history(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    async def approved_answer(db, question, *, has_image=False):
        assert question == "Какие условия поступления на бюджет в 2025 году?"
        assert has_image is False
        return "Проверенный ответ приёмной комиссии."

    monkeypatch.setattr("app.routers.chat.find_answer", approved_answer)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    response = client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "Какие условия поступления на бюджет в 2025 году?"},
    )
    assert response.status_code == 200
    assert response.json() == {"role": "assistant", "content": "Проверенный ответ приёмной комиссии."}
    assert state["prompts"] == []
    history = client.get(f"/chat/sessions/{session_id}/messages").json()
    assert history[-2:] == [
        {"role": "user", "content": "Какие условия поступления на бюджет в 2025 году?"},
        {"role": "assistant", "content": "Проверенный ответ приёмной комиссии."},
    ]


def test_overload_disables_images_and_keeps_text_cache_only(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    monkeypatch.setattr(
        hermes_client.HermesClientManager,
        "is_overloaded",
        property(lambda self: True),
    )
    monkeypatch.setattr(
        hermes_client.HermesClientManager,
        "model_available",
        property(lambda self: True),
    )
    async def cache_miss(db, question, *, has_image=False):
        return None

    monkeypatch.setattr("app.routers.chat.find_answer", cache_miss)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    image = client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "Что изображено?", "image": {"data": "eA==", "mime_type": "image/png"}},
    )
    assert image.status_code == 503
    text = client.post(
        f"/chat/sessions/{session_id}/messages", json={"content": "обычный вопрос"}
    )
    assert text.status_code == 503
    assert "только на вопросы из кэша" in text.json()["detail"]
    assert state["prompts"] == []


def test_twenty_parallel_ten_mib_images_do_not_break_text_chat(client, monkeypatch):
    state = _mock_hermes(monkeypatch)

    async def unique_session_start(session_id):
        return f"hermes-{session_id}"

    async def unique_prompt(session_id, hermes_session_id, text, content_blocks=None, *, user_key=None):
        state["prompts"].append(content_blocks)
        return f"answered:{text}", hermes_session_id

    monkeypatch.setattr(hermes_manager, "start_session", unique_session_start)
    monkeypatch.setattr(hermes_manager, "prompt", unique_prompt)
    image = BytesIO()
    Image.new("RGB", (1, 1), "blue").save(image, format="PNG")
    png = image.getvalue()
    png += b"\x00" * (10 * 1024 * 1024 - len(png))
    encoded = base64.b64encode(png).decode("ascii")
    # Prepare twenty independent chats before the timed upload burst.
    from app.db import SessionLocal
    from app.models import AgentSession
    with SessionLocal() as db:
        chats = [AgentSession(source="web") for _ in range(20)]
        db.add_all(chats)
        db.flush()
        session_ids = [str(chat.id) for chat in chats]
        db.commit()

    def send_image(session_id):
        response = client.post(
            f"/chat/sessions/{session_id}/messages",
            json={"content": "Что изображено?", "image": {"data": encoded, "mime_type": "image/png"}},
        )
        return response.status_code

    with ThreadPoolExecutor(max_workers=20) as pool:
        statuses = list(pool.map(send_image, session_ids))
    assert statuses == [200] * 20
    text = client.post(
        f"/chat/sessions/{session_ids[0]}/messages", json={"content": "обычный текстовый запрос"}
    )
    assert text.status_code == 200
    assert len(state["prompts"]) == 21



def test_send_message_with_image_passes_content_blocks(client, monkeypatch):
    _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    image_buffer = BytesIO()
    Image.new("RGB", (1, 1), "red").save(image_buffer, format="PNG")
    png_1x1 = base64.b64encode(image_buffer.getvalue()).decode()
    response = client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "что это?", "image": {"data": png_1x1, "mime_type": "image/png"}},
    )
    assert response.status_code == 200
    assert response.json()["content"] == "answered-image:image/png"


def test_send_message_rejects_bad_image(client, monkeypatch):
    _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    assert client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "x", "image": {"data": "AAAA", "mime_type": "text/plain"}},
    ).status_code == 422
    assert client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "x", "image": {"data": "!!!not-base64!!!", "mime_type": "image/png"}},
    ).status_code == 422
    assert client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "x", "image": {
            "data": base64.b64encode(b"\x89PNG fake bytes").decode(),
            "mime_type": "image/png",
        }},
    ).status_code == 422


def test_web_rejects_gif_over_frame_limit_before_calling_hermes(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    frames = [Image.new("RGB", (2, 2), (index, 0, 0)) for index in range(11)]
    image_buffer = BytesIO()
    frames[0].save(
        image_buffer,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=100,
        loop=0,
    )

    response = client.post(
        f"/chat/sessions/{session_id}/messages",
        json={
            "content": "опиши gif",
            "image": {
                "data": base64.b64encode(image_buffer.getvalue()).decode(),
                "mime_type": "image/gif",
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "В GIF или WebP слишком много кадров. Допускается не больше 10."
    assert state["prompts"] == []


def test_web_image_limit_rejects_sixth_upload_for_session(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    image_buffer = BytesIO()
    Image.new("RGB", (1, 1), "red").save(image_buffer, format="PNG")
    image_data = base64.b64encode(image_buffer.getvalue()).decode()
    payload = {
        "content": "Что на изображении?",
        "image": {"data": image_data, "mime_type": "image/png"},
    }

    responses = [
        client.post(f"/chat/sessions/{session_id}/messages", json=payload)
        for _ in range(6)
    ]

    assert [response.status_code for response in responses] == [200] * 5 + [429]
    assert responses[-1].json()["detail"].startswith(
        "Достигнут лимит отправки изображений"
    )
    assert int(responses[-1].headers["Retry-After"]) > 0
    assert len(state["prompts"]) == 5


def test_delete_session(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    assert client.delete(f"/chat/sessions/{session_id}").status_code == 204
    assert client.get(f"/chat/sessions/{session_id}").status_code == 404
    assert state["closed"] == [session_id]


def test_telegram_chat_maps_to_single_session(client, monkeypatch):
    _mock_hermes(monkeypatch)
    first = client.post(
        "/chat/sessions", json={"source": "telegram", "external_id": "42"}
    ).json()
    second = client.post(
        "/chat/sessions", json={"source": "telegram", "external_id": "42"}
    ).json()
    assert first["id"] == second["id"]
    assert first["source"] == "telegram"


def test_two_sessions_are_isolated(client, monkeypatch):
    seen = {"prompts": []}

    async def fake_start(session_id):
        return f"hermes-{session_id[:8]}"

    async def fake_prompt(session_id, hermes_session_id, text, content_blocks=None, *, user_key=None):
        seen["prompts"].append((session_id, text))
        return f"answer-{session_id[:8]}", hermes_session_id

    monkeypatch.setattr(hermes_manager, "start_session", fake_start)
    monkeypatch.setattr(hermes_manager, "prompt", fake_prompt)
    first = client.post("/chat/sessions", json={}).json()
    second = client.post("/chat/sessions", json={}).json()
    assert first["id"] != second["id"]
    client.post(f"/chat/sessions/{first['id']}/messages", json={"content": "a"})
    client.post(f"/chat/sessions/{second['id']}/messages", json={"content": "b"})
    assert [item[1] for item in seen["prompts"]] == ["a", "b"]
    # Each prompt went to its own session id — contexts cannot mix.
    assert len({item[0] for item in seen["prompts"]}) == 2


def test_session_creation_limit_is_five_per_ip_in_ten_minutes(client, monkeypatch):
    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import AgentSession

    settings = get_settings()
    monkeypatch.setattr(settings, "max_sessions_per_ip", 5)
    monkeypatch.setattr(settings, "session_creation_window_seconds", 600)
    for _ in range(5):
        assert client.post("/chat/sessions", json={}).status_code == 201
    assert client.post("/chat/sessions", json={}).status_code == 429

    now = time.monotonic()
    monkeypatch.setattr("app.rate_limit.monotonic", lambda: now + 61)
    with SessionLocal() as db:
        expired = db.query(AgentSession).first()
        expired.created_at = datetime.now(UTC) - timedelta(minutes=11)
        db.commit()
    assert client.post("/chat/sessions", json={}).status_code == 201


def test_image_instruction_is_prepended_for_prompts():
    text = with_image_instruction("опиши")
    assert text.startswith("К сообщению прикреплено изображение")
    assert text.endswith("опиши")
