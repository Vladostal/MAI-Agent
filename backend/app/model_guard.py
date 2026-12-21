"""Per-process loopback adapter for Hermes 0.19 chat completions.

The ACP adapter ignores max_turns and can retry after exhausting its retry
counter. Gate the actual upstream requests, including streamed tool calls.
"""
import asyncio
import json
import logging
import os
import secrets
import socket
import ssl
from contextlib import nullcontext

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.token_budget import BudgetExceeded, Reservation, TokenBudget

logger = logging.getLogger(__name__)
MAX_STEPS = 10
MAX_TOKENS = 4096
TIMEOUT = 25
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
CONTACT = "Приёмная комиссия МАИ — https://priem.mai.ru/"
UNAVAILABLE = "Помощник временно недоступен. Попробуйте позже. " + CONTACT
STOPPED = "Не удалось завершить запрос в пределах лимита. Уточните вопрос. " + CONTACT
BUDGET_MESSAGES = {
    "budget_dialog": "Лимита этого диалога недостаточно. Начните новый чат. " + CONTACT,
    "budget_user": "Дневной лимит исчерпан. Попробуйте после 00:00 UTC. " + CONTACT,
    "budget_global": "Дневной лимит сервиса исчерпан. Попробуйте после 00:00 UTC. " + CONTACT,
}


class _LocalServer(uvicorn.Server):
    # Only the parent ASGI server owns process signals.
    def capture_signals(self):
        return nullcontext()


class Turn:
    def __init__(self, budget: TokenBudget | None = None):
        self.budget = budget
        self.unreported: list[Reservation] = []
        self.last_answer: tuple[Reservation, int] | None = None
        self.output_tokens = self.output_chars = self.output_words = 0
        self.last_text = ""
        self.silent_steps = 0
        self.stopped = asyncio.Event()
        self.reason = ""
        self.steps = self.tools = self.repeats = self.tokens = 0
        self.usage_complete = True
        self.previous = None
        self.lock = asyncio.Lock()

    def stop(self, reason):
        if not self.stopped.is_set():
            self.reason = reason
            self.stopped.set()
            logger.warning("model_stop reason=%s steps=%d tools=%d tokens=%d",
                           reason, self.steps, self.tools, self.tokens)

    @property
    def fallback(self):
        if self.reason in BUDGET_MESSAGES:
            return BUDGET_MESSAGES[self.reason]
        return STOPPED if self.reason in {"steps", "repeat", "output", "no_progress"} else UNAVAILABLE

    async def reconcile(self, acp_delta: int | None):
        # Keep the final answer's reserve until ACP reports the turn total.
        # Provider receipts also include calls omitted by ACP (e.g. helpers).
        if self.last_answer:
            receipt, actual = self.last_answer
            if not self.unreported and acp_delta and acp_delta > self.tokens:
                actual += acp_delta - self.tokens
                self.tokens = acp_delta
            await asyncio.to_thread(receipt.settle, actual)
            self.last_answer = None
            if actual > receipt.amount:
                self.stop("usage_over_reserve")
        # Only an unambiguous missing provider receipt can be replaced by
        # ACP usage. Never bill the same model call twice or refund a timeout.
        if len(self.unreported) == 1 and acp_delta and acp_delta > self.tokens:
            receipt = self.unreported[0]
            actual = acp_delta - self.tokens
            await asyncio.to_thread(receipt.settle, actual)
            self.tokens += actual
            self.usage_complete = True
            self.unreported.clear()
            if actual > receipt.amount:
                self.stop("usage_over_reserve")

    def inspect(self, payload: bytes, streaming: bool):
        if streaming:
            lines = [line[5:].strip() for line in payload.splitlines() if line.startswith(b"data:")]
            if not lines or lines.pop() != b"[DONE]":
                raise ValueError("incomplete stream")
            chunks = map(json.loads, lines)
        else:
            chunks = [json.loads(payload)]
        text, calls = [], {}
        usage = None
        for chunk in chunks:
            if chunk.get("error"):
                raise ValueError("provider error")
            usage = chunk.get("usage") or usage
            for choice in chunk["choices"]:
                msg = choice.get("delta") or choice.get("message") or {}
                text.append(msg.get("content") or "")
                for i, call in enumerate(msg.get("tool_calls") or []):
                    fn = call.get("function") or {}
                    key = call.get("index", i)
                    name, parts = calls.setdefault(key, ["", []])
                    calls[key][0] = fn.get("name") or name
                    parts.append(fn.get("arguments") or "")
        answer = "".join(text)
        total = (usage or {}).get("total_tokens")
        output = (usage or {}).get("completion_tokens", 0)
        if type(output) is not int or output < 0:
            raise ValueError("Invalid completion usage")
        if type(total) is int and total >= max(1, output):
            self.tokens += total
        else:
            total = None
            self.usage_complete = False
            logger.warning("model_usage_missing step=%d", self.steps)
        # Provider usage is authoritative. Bound text even if usage is missing
        # or the provider ignores max_tokens. Words are not a tokenizer.
        self.output_tokens += output
        self.output_chars += len(answer)
        self.output_words += len(answer.split())
        if (self.output_tokens > MAX_TOKENS or self.output_chars > MAX_TOKENS * 4
                or self.output_words > MAX_TOKENS):
            self.stop("output")
        if answer.strip() and answer.strip() != self.last_text:
            self.last_text = answer.strip()
            self.silent_steps = 0
        else:
            self.silent_steps += 1
        if (not answer.strip() and not calls) or self.silent_steps >= 4:
            self.stop("no_progress")
        for name, parts in calls.values():
            args = "".join(parts)
            try:
                args = json.loads(args)
            except ValueError:
                pass
            current = (name, args)
            self.repeats = self.repeats + 1 if current == self.previous else 1
            self.previous = current
            self.tools += 1
            if self.repeats >= 3:
                self.stop("repeat")
            if self.tools > MAX_STEPS:
                self.stop("steps")
        return total


class ModelGuard:
    def __init__(self, upstream: str | None, key: str):
        self.url = httpx.URL(upstream.rstrip("/") + "/chat/completions") if upstream else None
        self.key = key
        self.turn: Turn | None = None
        self.secret = secrets.token_urlsafe(24)
        self.task = None

    async def start(self):
        app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        app.post("/v1/chat/completions")(self.complete)
        config = uvicorn.Config(app, log_config=None, access_log=False, lifespan="off",
                                ws="none", timeout_graceful_shutdown=0)
        self.server = _LocalServer(config)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.base = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        self.task = asyncio.create_task(self.server.serve(sockets=[sock]))
        while not self.server.started:
            if self.task.done():
                await self.task
                raise RuntimeError("model guard startup failed")
            await asyncio.sleep(0.01)

    async def close(self):
        if self.task is not None and not self.task.done():
            self.server.should_exit = True
            await asyncio.gather(self.task, return_exceptions=True)

    async def complete(self, request: Request):
        if not secrets.compare_digest(request.headers.get("authorization", ""), "Bearer " + self.secret):
            return Response(status_code=403)
        turn = self.turn
        if turn is None:
            return Response(status_code=409)
        body = await request.json()
        async with turn.lock:
            if turn is not self.turn or turn.stopped.is_set():
                return Response(status_code=409)
            if turn.steps >= MAX_STEPS:
                turn.stop("steps")
                return Response(status_code=409)
            if turn.output_tokens >= MAX_TOKENS:
                turn.stop("output")
                return Response(status_code=409)
            if turn.budget is None:
                turn.stop("budget_storage")
                return Response(status_code=503)
            turn.steps += 1
            if not self.url or self.url.scheme not in {"http", "https"}:
                turn.stop("configuration")
                return Response(status_code=503)
            try:
                return await self.forward(turn, body)
            except BudgetExceeded as exc:
                turn.stop(exc.reason)
                return Response(status_code=429)
            except (SQLAlchemyError, RuntimeError):
                turn.stop("budget_storage")
                return Response(status_code=503)
            except (OSError, ValueError, TypeError, httpx.HTTPError):
                turn.stop("transport")
                return Response(status_code=503)

    async def forward(self, turn, body):
        remaining = MAX_TOKENS - turn.output_tokens
        body["max_tokens"] = min(body.get("max_tokens") or MAX_TOKENS, remaining)
        if turn.last_answer:
            await turn.reconcile(None)
        streaming = bool(body.get("stream"))
        if streaming:
            body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
        if self.url.host == "api-ai.mai.ru":
            headers = {"x-api-key": self.key}
            if body.get("reasoning_effort") == "none":
                body["reasoning_effort"] = "low"
                body.pop("think", None)
        else:
            headers = {"Authorization": "Bearer " + self.key}
        headers["x-stainless-read-timeout"] = str(TIMEOUT)
        ca_file = os.getenv("AI_API_CA_BUNDLE")
        verify = await asyncio.to_thread(ssl.create_default_context, cafile=ca_file) if ca_file else True
        async with httpx.AsyncClient(timeout=TIMEOUT, verify=verify) as client:
            for attempt in (1, 2):
                if turn.stopped.is_set():
                    break
                # Charge before each network attempt. On cancellation, broken
                # streams or timeouts its cost is unknown, so retain the reserve.
                receipt = await asyncio.to_thread(turn.budget.reserve)
                if turn.stopped.is_set() or turn is not self.turn:
                    await asyncio.to_thread(receipt.settle, 0)
                    break
                try:
                    # A read timeout alone can be kept alive by slow SSE chunks.
                    async with asyncio.timeout(TIMEOUT):
                        async with client.stream("POST", self.url, json=body, headers=headers) as res:
                            res.raise_for_status()
                            data = bytearray()
                            async for part in res.aiter_bytes():
                                if len(data) + len(part) > MAX_RESPONSE_BYTES:
                                    turn.stop("output")
                                    return Response(status_code=413)
                                data.extend(part)
                    tools_before = turn.tools
                    actual = turn.inspect(bytes(data), streaming)
                    if actual is None:
                        turn.unreported.append(receipt)
                    elif actual > receipt.amount or turn.stopped.is_set() or turn.tools > tools_before:
                        await asyncio.to_thread(receipt.settle, actual)
                        if actual > receipt.amount:
                            turn.stop("usage_over_reserve")
                    else:
                        turn.last_answer = (receipt, actual)
                    if turn.stopped.is_set():
                        break
                    return Response(bytes(data), media_type="text/event-stream" if streaming else "application/json")
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    await asyncio.to_thread(receipt.settle, 0)
                    if status < 500 and status not in (408, 429):
                        turn.stop("provider_rejected")
                        break
                    reason = "provider_error"
                except (TimeoutError, httpx.TimeoutException):
                    reason = "timeout"
                except httpx.TransportError:
                    reason = "transport"
                except (ValueError, KeyError, TypeError, AttributeError):
                    turn.stop("invalid_response")
                    break
                logger.warning("model_attempt_failed attempt=%d reason=%s", attempt, reason)
                if attempt == 2:
                    turn.stop(reason)
        return Response(status_code=503)
