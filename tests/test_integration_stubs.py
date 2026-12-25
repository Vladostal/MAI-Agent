import asyncio
import importlib.util
from pathlib import Path

import httpx

from app import embeddings
from app.config import get_settings
from app.service_http import request_json
from app.service_limits import Service


def test_stand_stubs_and_embedding_client(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "stand" / "integrations_stub.py"
    spec = importlib.util.spec_from_file_location("integrations_stub", path)
    stub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stub)
    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_base_url", "http://stub/v1")
    monkeypatch.setattr(settings, "embedding_api_key", "synthetic-key")
    monkeypatch.setattr(settings, "ai_api_ca_bundle", None)
    real_client = httpx.AsyncClient
    authorization = []
    original_simulate = stub.simulate

    async def capture_auth(service, request):
        if service == "embeddings":
            authorization.append(request.headers.get("authorization"))
        await original_simulate(service, request)

    monkeypatch.setattr(stub, "simulate", capture_auth)

    def stub_client(**kwargs):
        return real_client(transport=httpx.ASGITransport(app=stub.app), **kwargs)

    monkeypatch.setattr(embeddings.httpx, "AsyncClient", stub_client)

    async def scenario():
        async with stub_client() as client:
            for service, path in ((Service.EPGU, "/epgu/applications/SYN-1"),
                                  (Service.CRM, "/crm/applicants/SYN-1"),
                                  (Service.FIS, "/fis/results/SYN-1")):
                data = await request_json(service, client, "GET", "http://stub" + path)
                assert data["synthetic"] is True
        vectors = await embeddings.embed_texts(["test one", "test two"])
        assert len(vectors) == 2 and len(vectors[0]) == settings.embedding_dimensions
        assert vectors[0] != vectors[1]
        monkeypatch.setattr(settings, "embedding_api_key", None)
        monkeypatch.setattr(settings, "llm_base_url", "http://relay/v1")
        monkeypatch.setattr(settings, "llm_api_key", "synthetic-relay-key")
        await embeddings.embed_texts(["test three"])
        assert authorization == ["Bearer synthetic-key", None]

    asyncio.run(scenario())
