"""Real service schema on SQLite. No network requests or Hermes process."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app import token_budget
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.hermes_client import HermesCallbacks, HermesClientManager, HermesProcess, hermes_manager
from app.model_guard import BUDGET_MESSAGES, ModelGuard, Turn, UNAVAILABLE
from app.models import TokenUsage
from app.routers.chat import web_user_key
from app.telegram_service import TelegramService
from app.token_budget import BudgetExceeded, TokenBudget


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "token_call_reserve", 20)
    monkeypatch.setattr(settings, "token_dialog_limit", 40)
    monkeypatch.setattr(settings, "token_user_daily_limit", 60)
    monkeypatch.setattr(settings, "token_global_daily_limit", 80)
    monkeypatch.setattr(settings, "token_trusted_proxy", None)


def values(scope="global"):
    with SessionLocal() as db:
        return sorted(db.scalars(select(TokenUsage.tokens).filter_by(scope=scope)))


def test_reserve_must_fit():
    with pytest.raises(ValueError, match="TOKEN_CALL_RESERVE"):
        Settings(token_call_reserve=50, token_dialog_limit=49)


def test_new_session_and_new_user_do_not_reset_daily_limits():
    for i in range(2):
        TokenBudget("one", "web:ip").reserve().settle(20)
    with pytest.raises(BudgetExceeded, match="budget_dialog"):
        TokenBudget("one", "web:other").reserve()
    assert values("user") == [40]  # No partial increments or orphan user.
    assert values() == [40]
    TokenBudget("two", "web:ip").reserve().settle(20)
    with pytest.raises(BudgetExceeded, match="budget_user"):
        TokenBudget("three", "web:ip").reserve()
    TokenBudget("four", "telegram:ip").reserve().settle(20)
    with pytest.raises(BudgetExceeded, match="budget_global"):
        TokenBudget("five", "other").reserve()
    assert values() == [80]
    assert values("dialog") == [20, 20, 40]
    assert values("user") == [20, 60]


def test_midnight_keeps_dialog_and_settles_original_day(monkeypatch):
    monkeypatch.setattr(token_budget, "utc_day", lambda: date(2026, 1, 1))
    budget = TokenBudget("one", "web:ip")
    first = budget.reserve()
    budget.reserve().settle(20)
    monkeypatch.setattr(token_budget, "utc_day", lambda: date(2026, 1, 2))
    first.settle(7)
    with pytest.raises(BudgetExceeded, match="budget_dialog"):
        budget.reserve()
    TokenBudget("two", "web:ip").reserve().settle(3)
    assert values("dialog") == [3, 27]
    assert values("user") == values() == [3, 27]


@pytest.mark.parametrize("scope,capacity", [("dialog", 2), ("user", 3), ("global", 4)])
def test_concurrent_first_use(scope, capacity):
    def attempt(i):
        dialog = "d" if scope == "dialog" else f"d{i}"
        user = f"u{i}" if scope == "global" else "u"
        try:
            return TokenBudget(dialog, user).reserve()
        except BudgetExceeded as exc:
            assert exc.reason == "budget_" + scope
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = [r for r in pool.map(attempt, range(12)) if r]
        assert len(receipts) == capacity
        list(pool.map(lambda r: r.settle(9), receipts))
    for name in ("global", "user", "dialog"):
        assert sum(values(name)) == capacity * 9


def test_storage_failure_and_preflight_do_not_start_hermes(monkeypatch):
    manager = HermesClientManager()
    opened = AsyncMock()
    monkeypatch.setattr(manager, "_open", opened)
    budget = TokenBudget("dialog", "user")
    budget.reserve()
    budget.reserve()
    answer, _ = asyncio.run(manager.prompt("app", "dialog", "test", user_key="user"))
    assert answer == BUDGET_MESSAGES["budget_dialog"]

    def failed_check(self):
        raise SQLAlchemyError("private details")

    monkeypatch.setattr(TokenBudget, "check", failed_check)
    answer, _ = asyncio.run(manager.prompt("app", "dialog", "test", user_key="user"))
    assert answer == UNAVAILABLE
    opened.assert_not_awaited()


@pytest.mark.parametrize("receipt,acp_totals,expected", [
    (None, [12, 25], 25), (None, [0, 0], 40), (10, [12, 25], 25),
    (13, [12, 25], 26), (12, [12, 24], 24),
])
def test_cumulative_acp_usage_is_never_added_twice(monkeypatch, receipt, acp_totals, expected):
    async def run():
        manager = HermesClientManager()
        guard = ModelGuard("http://stub/v1", "fake")
        callbacks = HermesCallbacks()
        connection = AsyncMock()
        entry = HermesProcess(AsyncMock(), connection, callbacks, "d", guard=guard)
        monkeypatch.setattr(manager, "_open", AsyncMock(return_value=entry))
        totals = iter(acp_totals)

        async def prompt(**kwargs):
            turn = guard.turn
            reservation = turn.budget.reserve()
            if receipt is None:
                turn.unreported.append(reservation)
                turn.usage_complete = False
            else:
                turn.last_answer = (reservation, receipt)
                turn.tokens = receipt
            callbacks.messages.append("ok")
            usage = SimpleNamespace(total_tokens=next(totals))
            return SimpleNamespace(usage=usage, stop_reason="end_turn")

        connection.prompt.side_effect = prompt
        for _ in range(2):
            assert await manager.prompt("app", "d", "q", user_key="user") == ("ok", "d")
        assert values("dialog") == values("user") == values() == [expected]

    asyncio.run(run())


@pytest.mark.parametrize("status,expected", [(500, 0), (0, 40), (200, 12), (201, 20)])
def test_attempt_accounting(monkeypatch, status, expected):
    async def upstream(request):
        if not status:
            raise httpx.ReadTimeout("no response")
        result = {"choices": [{"message": {"content": "ok"}}]}
        if status == 200:
            result["usage"] = {"total_tokens": 12, "completion_tokens": 2}
        return httpx.Response(status, json=result)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(
        transport=httpx.MockTransport(upstream), **kw
    ))

    async def run():
        guard = ModelGuard("http://stub/v1", "fake")
        turn = guard.turn = Turn(TokenBudget("dialog", "user"))
        req = AsyncMock()
        req.headers = {"authorization": "Bearer " + guard.secret}
        req.json.return_value = {}
        await guard.complete(req)
        await turn.reconcile(None)
        assert values("dialog") == values("user") == values() == [expected]

    asyncio.run(run())


def test_telegram_new_keeps_chat_budget(monkeypatch):
    service = TelegramService()
    sent = AsyncMock()
    monkeypatch.setattr(service, "_send", sent)
    monkeypatch.setattr(hermes_manager, "start_session", AsyncMock(return_value="first"))
    monkeypatch.setattr(hermes_manager, "reset_session", AsyncMock(return_value="second"))
    monkeypatch.setattr(hermes_manager, "_open", AsyncMock(side_effect=AssertionError("opened")))
    for i in range(3):
        TokenBudget(f"old-{i}", "telegram:123").reserve().settle(20)

    async def run():
        await service._answer_user_message("fake", "123", "test")
        await service._new_chat("fake", "123")
        await service._answer_user_message("fake", "123", "test")

    asyncio.run(run())
    for call in (sent.await_args_list[0], sent.await_args_list[-1]):
        assert call.args[-1] == BUDGET_MESSAGES["budget_user"]
    assert values() == [60]


def test_direct_ip_cannot_be_spoofed(client, monkeypatch):
    monkeypatch.setattr(hermes_manager, "start_session", AsyncMock(return_value="sid"))
    prompt = AsyncMock(return_value=("ok", "sid"))
    monkeypatch.setattr(hermes_manager, "prompt", prompt)
    session = client.post("/chat/sessions", json={"source": "telegram", "external_id": "42"})
    sid = session.json()["id"]
    for ip in ("192.0.2.1", "192.0.2.2"):
        client.post(f"/chat/sessions/{sid}/messages", json={"content": "test"},
                    headers={"X-Real-IP": ip, "X-Forwarded-For": ip})
    keys = [call.kwargs["user_key"] for call in prompt.await_args_list]
    assert len(keys) == 2 and keys[0] == keys[1] and keys[0].startswith("web:")


def test_only_configured_proxy_may_forward_ip(monkeypatch):
    monkeypatch.setattr(get_settings(), "token_trusted_proxy", "127.0.0.1")
    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"x-real-ip": "192.0.2.1"})
    assert asyncio.run(web_user_key(req)) == "web:192.0.2.1"
    req.client.host = "192.0.2.2"
    assert asyncio.run(web_user_key(req)) == "web:192.0.2.2"
    req.client.host = "127.0.0.1"
    req.headers["x-real-ip"] = "invalid"
    assert asyncio.run(web_user_key(req)) == "web:127.0.0.1"


def test_budget_ends_between_tool_calls(monkeypatch):
    calls = []

    async def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={
            "choices": [{"message": {"tool_calls": [{"function": {
                "name": "todo", "arguments": str(len(calls))
            }}]}}],
            "usage": {"total_tokens": 20, "completion_tokens": 4},
        })

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(
        transport=httpx.MockTransport(upstream), **kw
    ))

    async def run():
        guard = ModelGuard("http://stub/v1", "fake")
        guard.turn = Turn(TokenBudget("d", "user"))
        request = AsyncMock()
        request.headers = {"authorization": "Bearer " + guard.secret}
        request.json.return_value = {}
        assert (await guard.complete(request)).status_code == 200
        assert (await guard.complete(request)).status_code == 200
        assert (await guard.complete(request)).status_code == 429
        assert guard.turn.fallback == BUDGET_MESSAGES["budget_dialog"]
        assert values() == [40] and len(calls) == 2

    asyncio.run(run())
