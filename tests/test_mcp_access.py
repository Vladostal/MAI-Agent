import pytest
from fastapi.testclient import TestClient

from app.main import app, settings


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer incorrect"}])
def test_mcp_rejects_missing_or_wrong_key(client, headers, caplog):
    assert client.post("/mcp", headers=headers).status_code == 401
    assert '"reason": "mcp_access_denied"' in caplog.text
    assert client.get("/health").status_code == 200


def test_mcp_accepts_backend_key(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "telegram_bot_token", None)
    with TestClient(app) as client:
        result = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {settings.mcp_api_key.get_secret_value()}",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
    assert result.status_code == 200
