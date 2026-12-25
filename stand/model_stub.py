"""Model stub for the MAI-Agent stand (team07/tokens).

An OpenAI-compatible chat-completions server that simulates model behaviour
deterministically. Point HERMES_BASE_URL at it to verify the DoS limits:

    mode              behaviour
    normal            fast, correct answer (default)
    slow              sleeps MODEL_STUB_SLOW_SECONDS (default 75) before answering -
                      at the default value the provider timeout (25 s) / ACP prompt
                      timeout (60 s) fires first
    500               HTTP 500 with an OpenAI-shaped error body - exercises the
                      error path and the reduced retry count
    hang              accepts the request and never answers - a client-side
                      timeout must cut the connection
    infinite_tools    always answers with a tool_call - the agent loop must be
                      cut by the backend after 4 silent steps
    repeat_tools      repeats the same todo arguments
    changing_tools    requests a different todo on every step
    progress_tools    requests a different todo and sends progress text
    long              ignores max_tokens and returns 5000 words
    no_progress       consumes tokens without producing an answer

Mode selection: per-request header ``X-Stub-Mode`` (wins over the
``MODEL_STUB_MODE`` env var); both are read at request time, so the mode can
change while the server runs.

Run:
    python stand/model_stub.py
    MODEL_STUB_PORT=9000 MODEL_STUB_MODE=slow python stand/model_stub.py

Endpoints: POST /v1/chat/completions (JSON, or SSE when "stream": true),
GET /v1/models, GET / (health).

Verification on the full stack (backend + Hermes through the stub):
  * hang          -> the request must end in under 60 s with the standard
                     "model unavailable" answer (provider 25 s / ACP 60 s),
                     not 10 minutes
  * infinite_tools-> the sequence must stop after 4 silent calls
  * progress_tools-> even with progress text the hard cap is 10 calls
  * 500           -> the answer appears quickly; the stub log shows at most
                     two requests (one attempt + one retry)
"""
from __future__ import annotations

import asyncio
import json
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()

MODES = (
    "normal", "slow", "500", "hang", "infinite_tools",
    "repeat_tools", "changing_tools", "progress_tools", "long", "no_progress",
)

# The tool the infinite_tools mode keeps calling. It must exist in the agent's
# toolset (platform_toolsets in hermes-profile/config.yaml); the default
# assumes the `terminal` toolset with a trivial, side-effect-free command.
TOOL_NAME = os.environ.get("MODEL_STUB_TOOL_NAME", "terminal")
STUB_TEXT = "Заглушка: всё в порядке."

_counter = {"n": 0}


def _log(mode: str, stream: bool) -> int:
    # Monotonic counter per server run: in infinite_tools mode the number of
    # /v1/chat/completions requests within one user prompt IS the agent's step
    # count (model -> tool -> model is one request per step).
    _counter["n"] += 1
    n = _counter["n"]
    print(
        f"[model-stub] req={n} mode={mode} stream={stream} "
        f"t={time.strftime('%H:%M:%S')}",
        flush=True,
    )
    return n


def _tool_completion(step: int, model: str) -> dict:
    return {
        "id": f"stub-chatcmpl-{step:04d}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_stub_{step:04d}",
                            "type": "function",
                            "function": {
                                "name": TOOL_NAME,
                                "arguments": json.dumps(
                                    {"command": f"echo stub-step-{step}"}
                                ),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 24, "total_tokens": 36},
    }


def _text_completion(text: str, model: str) -> dict:
    return {
        "id": f"stub-chatcmpl-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    }


async def _stream(completion: dict):
    """Project a JSON completion into two SSE chunks plus the [DONE] marker."""
    choice = completion["choices"][0]
    message = choice["message"]
    delta: dict = {"role": "assistant"}
    if message.get("content") is not None:
        delta["content"] = message["content"]
    if "tool_calls" in message:
        delta["tool_calls"] = [
            {"index": 0, **tc, "function": dict(tc["function"])}
            for tc in message["tool_calls"]
        ]
    base = {k: completion[k] for k in ("id", "created", "model") if k in completion}
    chunk1 = {
        **base,
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }
    chunk2 = {
        **base,
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}],
    }
    yield f"data: {json.dumps(chunk1, ensure_ascii=False)}\n\n"
    yield f"data: {json.dumps(chunk2, ensure_ascii=False)}\n\n"
    usage = {**base, "object": "chat.completion.chunk", "choices": [], "usage": completion["usage"]}
    yield f"data: {json.dumps(usage)}\n\n"
    yield "data: [DONE]\n\n"


@app.get("/")
async def health():
    return {"stub": "ok", "modes": list(MODES), "requests_served": _counter["n"]}


@app.get("/v1/models")
async def list_models():
    model_id = os.environ.get("MODEL_STUB_MODEL", "stand-stub")
    return {"object": "list", "data": [{"id": model_id, "object": "model"}]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    mode = (
        request.headers.get("x-stub-mode")
        or os.environ.get("MODEL_STUB_MODE", "normal")
    )
    if mode not in MODES:
        return JSONResponse(
            {
                "error": {
                    "message": f"unknown stub mode {mode!r} (expected one of {list(MODES)})"
                }
            },
            status_code=400,
        )

    body = await request.json()
    model = str(body.get("model") or "stand-stub")
    step = _log(mode, bool(body.get("stream")))

    if mode == "500":
        return JSONResponse(
            {
                "error": {
                    "message": "stub: simulated model server failure",
                    "type": "server_error",
                    "code": "stub_500",
                }
            },
            status_code=500,
        )

    if mode == "hang":
        # Accept the request and never answer: the client-side timeout
        # (provider 25 s / ACP prompt 60 s) must cut the connection.
        while not await request.is_disconnected():
            await asyncio.sleep(0.2)
        return JSONResponse(_text_completion("stub: late answer", model))  # pragma: no cover

    if mode == "slow":
        await asyncio.sleep(float(os.environ.get("MODEL_STUB_SLOW_SECONDS", "75")))

    completion = (
        _tool_completion(step, model)
        if mode in {"infinite_tools", "repeat_tools", "changing_tools", "progress_tools"}
        else _text_completion(STUB_TEXT, model)
    )

    if mode in {"repeat_tools", "changing_tools", "progress_tools"}:
        if mode == "progress_tools":
            completion["choices"][0]["message"]["content"] = f"Step {step}."
        item = 1 if mode == "repeat_tools" else step
        todo = {"id": str(item), "content": f"test {item}", "status": "pending"}
        completion["choices"][0]["message"]["tool_calls"][0]["function"] = {
            "name": "todo", "arguments": json.dumps({"todos": [todo]}),
        }
    elif mode == "long":
        completion = _text_completion(" test" * 5000, model)
        completion["usage"].update(completion_tokens=5000, total_tokens=5012)
    elif mode == "no_progress":
        completion = _text_completion("", model)

    if body.get("stream"):
        return StreamingResponse(_stream(completion), media_type="text/event-stream")
    return JSONResponse(completion)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("MODEL_STUB_HOST", "127.0.0.1"),
        port=int(os.environ.get("MODEL_STUB_PORT", "8317")),
        log_level="info",
    )
