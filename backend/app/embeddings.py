"""OpenAI-compatible embedding client for the shared semantic cache."""

import math
import ssl

import httpx

from app.config import get_settings
from app.events import Reason
from app.service_http import guarded_request, json_object
from app.service_limits import Service, ServiceUnavailable


async def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    settings = get_settings()
    base = settings.embedding_base_url or settings.llm_base_url
    if not base:
        raise ServiceUnavailable(Service.EMBEDDINGS, Reason.SERVICE_UNAVAILABLE)
    key = settings.embedding_api_key
    if not key and base.rstrip("/") == (settings.llm_base_url or "").rstrip("/"):
        key = settings.llm_api_key

    def decode(response):
        data = json_object(response).get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            raise ValueError("Invalid embedding response size")
        vectors = {}
        for item in data:
            if not isinstance(item, dict):
                raise ValueError("Invalid embedding response item")
            index, vector = item.get("index"), item.get("embedding")
            if (type(index) is not int or index in vectors or not 0 <= index < len(texts)
                    or not isinstance(vector, list) or len(vector) != settings.embedding_dimensions
                    or not all(type(value) in (int, float) and math.isfinite(value) for value in vector)):
                raise ValueError("Invalid embedding vector")
            vectors[index] = vector
        return [vectors[index] for index in range(len(texts))]

    context = ssl.create_default_context()
    if settings.ai_api_ca_bundle:
        context.load_verify_locations(cafile=settings.ai_api_ca_bundle)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(timeout=5, verify=context) as client:
        return await guarded_request(
            Service.EMBEDDINGS,
            lambda: client.post(f"{base.rstrip('/')}/embeddings", headers=headers,
                                json={"model": settings.embedding_model, "input": texts}),
            decode=decode,
        )
