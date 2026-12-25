import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app import model_guard
from app.hermes_client import (
    HermesCallbacks, HermesClientManager, HermesProcess, HermesUnavailableError, hermes_manager,
)
from app.model_guard import ModelGuard, Turn, UNAVAILABLE
from app.token_budget import TokenBudget


def completion(text="ok", tokens=2, calls=()):
    return {
        "choices": [{"message": {"content": text, "tool_calls": list(calls)}}],
        "usage": {"completion_tokens": tokens, "total_tokens": tokens + 10},
    }


def tool(n):
    return {"function": {"name": "todo", "arguments": json.dumps({"id": n})}}


def inspect(turn, **kwargs):
    turn.inspect(json.dumps(completion(**kwargs)).encode(), False)


def test_tool_limit_and_parallel_batch():
    turn = Turn()
    inspect(turn, calls=map(tool, range(10)))
    assert not turn.reason
    inspect(turn, calls=[tool(11)])
    assert turn.reason == "steps"


def test_three_repeated_calls_are_blocked_even_with_different_ids():
    turn = Turn()
    for i in range(3):
        inspect(turn, calls=[dict(tool(42), id=str(i))])
    assert turn.reason == "repeat"
    assert turn.tokens == 36


@pytest.mark.parametrize("text,tokens,reason", [
    ("", 20, "no_progress"), ("ok", 4097, "output"), (" test" * 5000, 8, "output"),
    ("ok", 4096, ""),
])
def test_output(text, tokens, reason):
    turn = Turn()
    inspect(turn, text=text, tokens=tokens)
    assert turn.reason == reason


def test_streamed_arguments_are_combined():
    turn = Turn()
    for i in range(3):
        chunks = [{"choices": [{"delta": {"tool_calls": [{"index": 0, "function": fn}]}}]}
                  for fn in ({"name": "todo", "arguments": '{"id":'}, {"arguments": "42}"})]
        data = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        turn.inspect(data.encode(), True)
    assert turn.tools == 3
    assert turn.reason == "repeat"


def test_output_limit_includes_intermediate_steps():
    turn = Turn()
    inspect(turn, calls=[tool(1)], tokens=2048)
    inspect(turn, tokens=2049)
    assert turn.reason == "output"


def test_no_text_in_four_different_tool_steps():
    turn = Turn()
    for i in range(4):
        assert not turn.reason
        inspect(turn, text="", calls=[tool(i)])
    assert turn.reason == "no_progress"


def test_new_text_allows_progress_but_not_repetition():
    turn = Turn()
    for i in range(5):
        inspect(turn, text=f"Step {i}", calls=[tool(i)])
    assert not turn.reason
    for i in range(5, 9):
        inspect(turn, text="Step 4", calls=[tool(i)])
    assert turn.reason == "no_progress"


@pytest.mark.parametrize("status,attempts,reason", [
    (500, 2, "provider_error"), (401, 1, "provider_rejected"),
    (408, 2, "provider_error"), (200, 1, ""), (0, 2, "timeout"),
])
def test_attempts_and_terminal_stop(monkeypatch, status, attempts, reason):
    requests = []

    async def upstream(request):
        requests.append(request)
        assert json.loads(request.content)["max_tokens"] == 4096
        assert request.headers["x-api-key"] == "fake"
        assert "authorization" not in request.headers
        if not status:
            await asyncio.sleep(1)
        return httpx.Response(status, json=completion())

    async def run():
        guard = ModelGuard("https://api-ai.mai.ru/v1", "fake")
        guard.turn = Turn(TokenBudget("dialog", "user"))
        req = AsyncMock()
        req.headers = {"authorization": "Bearer " + guard.secret}
        req.json.return_value = {"max_tokens": 10000}
        await guard.complete(req)
        assert guard.turn.reason == reason
        if reason:
            assert (await guard.complete(req)).status_code == 409
        assert len(requests) == attempts

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(
        transport=httpx.MockTransport(upstream), **kw
    ))
    if not status:
        monkeypatch.setattr(model_guard, "TIMEOUT", 0.03)
    asyncio.run(run())


def test_guard_denies_other_sessions_and_step_11():
    async def run():
        guard = ModelGuard("http://localhost/v1", "fake")
        req = AsyncMock()
        req.headers = {}
        assert (await guard.complete(req)).status_code == 403
        req.headers["authorization"] = "Bearer " + guard.secret
        assert (await guard.complete(req)).status_code == 409
        guard.turn = Turn()
        guard.turn.steps = 10
        assert (await guard.complete(req)).status_code == 409
        assert guard.turn.reason == "steps"

    asyncio.run(run())


def test_cancel_closes_process_and_discards_partial_answer(monkeypatch):
    async def run():
        manager = HermesClientManager()
        guard = ModelGuard("http://localhost/v1", "fake")
        connection = AsyncMock()
        entry = HermesProcess(AsyncMock(), connection, HermesCallbacks(), "sid", guard=guard)
        cancelled = asyncio.Event()

        async def prompt(**kwargs):
            entry.callbacks.messages.append("partial")
            guard.turn.stop("repeat")
            await cancelled.wait()

        async def cancel(session_id):
            assert session_id == "sid"
            cancelled.set()

        connection.prompt.side_effect = prompt
        connection.cancel.side_effect = cancel
        monkeypatch.setattr(manager, "_open", AsyncMock(return_value=entry))
        monkeypatch.setattr(manager, "_stop_process", AsyncMock())
        manager._processes["app"] = entry
        answer, sid = await manager.prompt("app", "sid", "test")
        assert sid == "sid" and answer == model_guard.STOPPED
        connection.cancel.assert_awaited_once()
        assert "app" not in manager._processes
        assert guard.turn is None

    asyncio.run(run())


def test_missing_usage_is_not_treated_as_known_zero():
    turn = Turn()
    data = completion()
    del data["usage"]
    turn.inspect(json.dumps(data).encode(), False)
    assert not turn.usage_complete
    assert not turn.reason


def test_web_model_error_is_safe(client, monkeypatch):
    monkeypatch.setattr(hermes_manager, "start_session", AsyncMock(return_value="sid"))
    monkeypatch.setattr(hermes_manager, "prompt", AsyncMock(
        side_effect=HermesUnavailableError("private details")
    ))
    sid = client.post("/chat/sessions", json={}).json()["id"]
    response = client.post(f"/chat/sessions/{sid}/messages", json={"content": "test"})
    assert response.status_code == 200
    assert response.json() == {"role": "assistant", "content": UNAVAILABLE}
