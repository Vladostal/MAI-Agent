"""Model stub tests (team07/tokens): the stand/model_stub.py modes.

The stub is imported directly and driven with TestClient; the backend app is
not involved. The hang mode is deliberately NOT covered here (it would block
for an hour) — it is verified on the full stack: the client timeout must cut
the connection first (see stand/model_stub.py docstring).
"""
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stand"))

from model_stub import app  # noqa: E402


@pytest.fixture()
def stub_client():
    return TestClient(app)


BODY = {"model": "stand-stub", "messages": [{"role": "user", "content": "привет"}]}


def test_health_and_models(stub_client):
    assert stub_client.get("/").json()["stub"] == "ok"
    models = stub_client.get("/v1/models").json()
    assert models["data"][0]["id"] == "stand-stub"


def test_normal_mode_returns_text_completion(stub_client):
    response = stub_client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 200
    body = response.json()
    choice = body["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["content"]
    assert body["usage"]["total_tokens"] > 0


def test_500_mode_returns_openai_error(stub_client):
    response = stub_client.post(
        "/v1/chat/completions", json=BODY, headers={"X-Stub-Mode": "500"}
    )
    assert response.status_code == 500
    assert "error" in response.json()


def test_infinite_tools_mode_returns_tool_call(stub_client):
    response = stub_client.post(
        "/v1/chat/completions", json=BODY, headers={"X-Stub-Mode": "infinite_tools"}
    )
    assert response.status_code == 200
    body = response.json()
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    tool_call = choice["message"]["tool_calls"][0]
    assert tool_call["type"] == "function"
    assert tool_call["function"]["name"] == "terminal"
    # arguments must be valid JSON — Hermes parses it to call the tool
    assert json.loads(tool_call["function"]["arguments"])


def test_env_mode_is_read_at_request_time(stub_client, monkeypatch):
    monkeypatch.setenv("MODEL_STUB_MODE", "500")
    assert stub_client.post("/v1/chat/completions", json=BODY).status_code == 500
    monkeypatch.setenv("MODEL_STUB_MODE", "normal")
    assert stub_client.post("/v1/chat/completions", json=BODY).status_code == 200


def test_header_mode_overrides_env(stub_client, monkeypatch):
    monkeypatch.setenv("MODEL_STUB_MODE", "500")
    response = stub_client.post(
        "/v1/chat/completions", json=BODY, headers={"X-Stub-Mode": "normal"}
    )
    assert response.status_code == 200


def test_unknown_mode_rejected(stub_client):
    response = stub_client.post(
        "/v1/chat/completions", json=BODY, headers={"X-Stub-Mode": "nope"}
    )
    assert response.status_code == 400


def test_slow_mode_respects_small_delay(stub_client, monkeypatch):
    monkeypatch.setenv("MODEL_STUB_SLOW_SECONDS", "0.05")
    started = time.monotonic()
    response = stub_client.post(
        "/v1/chat/completions", json=BODY, headers={"X-Stub-Mode": "slow"}
    )
    assert response.status_code == 200
    assert time.monotonic() - started >= 0.05


def test_stream_mode_returns_sse(stub_client):
    response = stub_client.post(
        "/v1/chat/completions",
        json={**BODY, "stream": True},
        headers={"X-Stub-Mode": "infinite_tools"},
    )
    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    chunks = [
        line[len("data: "):]
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    assert chunks[-1] == "[DONE]"
    assert json.loads(chunks[-2])["usage"]["total_tokens"] == 36
    first = json.loads(chunks[0])
    delta = first["choices"][0]["delta"]
    assert delta["tool_calls"][0]["function"]["name"] == "terminal"
