"""Input length limits (team07/tokens): web 4 000 chars, Telegram 4 000 chars.

Mocked: the Hermes ACP layer and the Telegram Bot API. The database is real.
"""
import asyncio

from app.hermes_client import HermesUnavailableError, hermes_manager
from app.model_guard import UNAVAILABLE
from app import telegram_service as tg_module


def _mock_hermes(monkeypatch, hermes_session_id="hermes-lim-1"):
    state = {"started": [], "prompts": []}

    async def fake_start(session_id):
        state["started"].append(session_id)
        return hermes_session_id

    async def fake_prompt(session_id, hermes_session_id, text, content_blocks=None, *, user_key=None):
        if hermes_session_id is None:
            hermes_session_id = await fake_start(session_id)
        state["prompts"].append((session_id, text))
        return "answered", hermes_session_id

    monkeypatch.setattr(hermes_manager, "start_session", fake_start)
    monkeypatch.setattr(hermes_manager, "prompt", fake_prompt)
    return state


def test_web_rejects_message_over_4000(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    response = client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "a" * 4001},
    )
    assert response.status_code == 422
    assert state["prompts"] == []  # the model was never called


def test_web_accepts_message_of_exactly_4000(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    session_id = client.post("/chat/sessions", json={}).json()["id"]
    response = client.post(
        f"/chat/sessions/{session_id}/messages",
        json={"content": "a" * 4000},
    )
    assert response.status_code == 200
    assert state["prompts"] == [(session_id, "a" * 4000)]


class FakeBotAPI:
    """Records sendMessage texts sent to the chat."""

    def __init__(self):
        self.sent: list[str] = []

    async def post(self, token, method, payload):
        if method == "sendMessage":
            self.sent.append(payload["text"])
        return {"ok": True, "result": {}}


def _install_fake_bot(monkeypatch, fake):
    async def fake_post(token, method, payload):
        return await fake.post(token, method, payload)

    monkeypatch.setattr(tg_module.telegram_service, "_post", fake_post)


def _update(update_id, chat_id, text):
    return {
        "update_id": update_id,
        "message": {"chat": {"id": chat_id}, "message_id": update_id, "text": text},
    }


def test_telegram_rejects_message_over_4000(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    fake = FakeBotAPI()
    _install_fake_bot(monkeypatch, fake)

    asyncio.run(
        tg_module.telegram_service._handle_update("token", _update(1, 900, "б" * 4001))
    )

    assert fake.sent == ["Слишком длинное сообщение: не более 4000 символов за раз."]
    assert state["prompts"] == []  # the model was never called
    assert state["started"] == []  # no session was created for an oversized message


def test_telegram_accepts_message_of_exactly_4000(client, monkeypatch):
    state = _mock_hermes(monkeypatch)
    fake = FakeBotAPI()
    _install_fake_bot(monkeypatch, fake)

    asyncio.run(
        tg_module.telegram_service._handle_update("token", _update(1, 901, "б" * 4000))
    )

    assert state["prompts"] == [(state["started"][0], "б" * 4000)]
    assert fake.sent == ["answered"]


def test_telegram_model_failure(client, monkeypatch):
    _mock_hermes(monkeypatch)
    fake = FakeBotAPI()
    _install_fake_bot(monkeypatch, fake)

    async def failed(*args, **kwargs):
        raise HermesUnavailableError("private error")

    monkeypatch.setattr(hermes_manager, "prompt", failed)
    asyncio.run(tg_module.telegram_service._handle_update("token", _update(1, 902, "test")))
    assert fake.sent == [UNAVAILABLE]
