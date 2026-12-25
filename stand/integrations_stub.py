"""Deterministic HTTP stubs for the shared load stand only.

Each service supports normal, slow, and 500 modes. Set <SERVICE>_STUB_MODE
in the environment or X-Stub-Mode on an individual request. These routes
are synthetic fixtures, not official EPGU/CRM/FIS API contracts.
"""

import asyncio
import hashlib
import os

from fastapi import FastAPI, HTTPException, Request

app = FastAPI()
MODES = ("normal", "slow", "500")
SERVICES = ("epgu", "crm", "fis", "embeddings")
counts = dict.fromkeys(SERVICES, 0)


async def simulate(service: str, request: Request):
    mode = request.headers.get("x-stub-mode") or os.getenv(f"{service.upper()}_STUB_MODE", "normal")
    if mode not in MODES:
        raise HTTPException(400, "Unknown stub mode")
    counts[service] += 1
    if mode == "slow":
        await asyncio.sleep(float(os.getenv("INTEGRATION_STUB_SLOW_SECONDS", "8")))
    elif mode == "500":
        raise HTTPException(500, f"Simulated {service} outage")


@app.get("/")
async def health():
    return {"status": "ok", "requests_served": counts, "modes": MODES}


@app.get("/epgu/applications/{application_id}")
async def epgu(application_id: str, request: Request):
    await simulate("epgu", request)
    return {"application_id": application_id, "status": "received", "synthetic": True}


@app.get("/crm/applicants/{candidate_id}")
async def crm(candidate_id: str, request: Request):
    await simulate("crm", request)
    return {"candidate_id": candidate_id, "status": "registered", "synthetic": True}


@app.get("/fis/results/{candidate_id}")
async def fis(candidate_id: str, request: Request):
    await simulate("fis", request)
    return {"candidate_id": candidate_id, "results": [{"subject": "Mathematics", "score": 90,
            "year": 2026}], "synthetic": True}


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    await simulate("embeddings", request)
    body = await request.json()
    texts = body.get("input", [])
    if isinstance(texts, str):
        texts = [texts]
    # Repeatable vectors for transport/load testing only.
    data = []
    for index, value in enumerate(texts):
        digest = hashlib.sha256(value.encode()).digest()
        vector = [(digest[i % len(digest)] - 127.5) / 127.5 for i in range(1024)]
        data.append({"object": "embedding", "index": index, "embedding": vector})
    return {"object": "list", "model": body.get("model", "bge-m3"), "data": data}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("INTEGRATION_STUB_PORT", "8318")))
