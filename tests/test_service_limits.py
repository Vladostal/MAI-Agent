import asyncio
import json
from threading import Event as ThreadEvent, Thread

import httpx
import pytest
from fastmcp.exceptions import ToolError
from sqlalchemy.exc import OperationalError

from app import mcp_tools
from app.events import Reason
from app.service_http import request_json
from app.service_limits import Service, ServiceGuard, ServiceUnavailable, service_guards


def test_breaker_rejects_until_single_probe_and_recovers(caplog):
    now = [0.0]
    guard = ServiceGuard(Service.FIS, 100, 8, clock=lambda: now[0])
    for _ in range(5):
        with pytest.raises(OSError), guard.call(lambda exc: True):
            raise OSError("offline")
    with pytest.raises(ServiceUnavailable) as error, guard.call(lambda exc: True):
        pytest.fail("outage should short-circuit")
    assert error.value.retry_after_seconds == 30
    now[0] = 30
    with guard.call(lambda exc: True):
        with pytest.raises(ServiceUnavailable), guard.call(lambda exc: True):
            pytest.fail("only one probe is allowed")
    with guard.call(lambda exc: True):
        pass
    events = [json.loads(record.message) for record in caplog.records if record.name == "app.events"]
    assert any(event["event"] == "circuit_opened" for event in events)


def test_late_success_cannot_close_open_circuit():
    guard = ServiceGuard(Service.FIS, 100, 8)
    started, release = ThreadEvent(), ThreadEvent()

    def late_success():
        with guard.call(lambda exc: True):
            started.set()
            assert release.wait(5)

    worker = Thread(target=late_success)
    worker.start()
    assert started.wait(5)
    try:
        for _ in range(5):
            with pytest.raises(OSError), guard.call(lambda exc: True):
                raise OSError()
    finally:
        release.set()
        worker.join()
    with pytest.raises(ServiceUnavailable), guard.call(lambda exc: True):
        pytest.fail("stale result closed the circuit")


def test_rate_and_concurrency_limits_are_independent():
    now = [0.0]
    guard = ServiceGuard(Service.CRM, 2, 1, clock=lambda: now[0])
    with guard.call(lambda exc: True):
        with pytest.raises(ServiceUnavailable) as error, guard.call(lambda exc: True):
            pass
        assert error.value.reason == Reason.OUTBOUND_CONCURRENCY_LIMIT
    with guard.call(lambda exc: True):
        pass
    with pytest.raises(ServiceUnavailable) as error, guard.call(lambda exc: True):
        pass
    assert error.value.reason == Reason.OUTBOUND_RATE_LIMIT
    now[0] = 60
    with guard.call(lambda exc: True):
        pass


def test_fis_unavailable_does_not_block_own_db(monkeypatch):
    now = [0.0]
    monkeypatch.setitem(service_guards, Service.FIS, ServiceGuard(Service.FIS, 100, 8,
                                                               clock=lambda: now[0]))
    original = mcp_tools.FisSessionLocal
    calls = []

    def offline():
        calls.append(1)
        raise OperationalError(None, None, OSError("offline"))

    monkeypatch.setattr(mcp_tools, "FisSessionLocal", offline)
    for _ in range(6):
        with pytest.raises(ToolError, match="ФИС ГИА.*временно недоступен"):
            asyncio.run(mcp_tools.list_synthetic_ege_candidates.fn())
    assert len(calls) == 5
    assert asyncio.run(mcp_tools.sql_query.fn("SELECT 1 AS one"))["rows"] == [{"one": 1}]
    now[0] = 30
    monkeypatch.setattr(mcp_tools, "FisSessionLocal", original)
    assert asyncio.run(mcp_tools.list_synthetic_ege_candidates.fn())["total"] == 0


@pytest.mark.parametrize("service", [Service.TELEGRAM, Service.EMBEDDINGS, Service.EPGU, Service.CRM])
def test_http_service_breaker_and_recovery(monkeypatch, service):
    now = [0.0]
    monkeypatch.setitem(service_guards, service, ServiceGuard(service, 100, 4, clock=lambda: now[0]))
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(500 if now[0] == 0 else 200, json={"ok": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for _ in range(6):
                with pytest.raises(ServiceUnavailable) as error:
                    await request_json(service, client, "GET", "https://example.test/secret")
                assert "secret" not in str(error.value)
            assert len(calls) == 5
            now[0] = 30
            assert await request_json(service, client, "GET", "https://example.test/") == {"ok": True}
            assert len(calls) == 6

    asyncio.run(scenario())
