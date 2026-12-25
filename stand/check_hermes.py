"""Run from the repo root with backend dependencies and hermes-acp 0.19.0.

    python stand/check_hermes.py
    python stand/check_hermes.py hang slow
    python stand/check_hermes.py budget
    python stand/check_hermes.py input
    python stand/check_hermes.py --baseline ../team-master budget

Only the local stub receives model calls. Use a fresh process for this script.
"""
import argparse
import asyncio
import logging
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
from time import monotonic

import uvicorn
import httpx
from fastapi import FastAPI

import model_stub as stub

ROOT = Path(__file__).resolve().parents[1]

CASES = {
    "normal": 1, "500": 2, "repeat_tools": 3, "changing_tools": 4,
    "progress_tools": 10, "long": 1, "no_progress": 1, "slow": 2, "hang": 2,
}


class ProtocolErrors(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.count = 0

    def emit(self, record):
        if "Error parsing JSON-RPC message" in record.getMessage():
            self.count += 1


@stub.app.middleware("http")
async def record(request, call_next):
    if request.url.path == "/v1/chat/completions":
        body = await request.json()
        request.app.state.calls.append((monotonic(), body.get("max_tokens")))
        if len(request.app.state.calls) > 12:
            # External safety stop for the unprotected baseline.
            os.environ["MODEL_STUB_MODE"] = "normal"
    return await call_next(request)


async def check(manager, mode, sid, baseline):
    os.environ["MODEL_STUB_MODE"] = mode
    stub.app.state.calls = calls = []
    started = monotonic()
    previous = sid
    try:
        async with asyncio.timeout(65):
            answer, sid = await manager.prompt("stand", sid, "Test the local stub.")
    except (RuntimeError, TimeoutError) as exc:
        if not baseline:
            raise
        answer = type(exc).__name__
        await manager.close_session("stand")
    elapsed = monotonic() - started
    limits = {limit for _, limit in calls}
    print(f"RESULT {mode} requests={len(calls)} seconds={elapsed:.2f} max_tokens={limits} "
          f"chars={len(answer)} response={answer[:110]!r}", flush=True)
    if baseline:
        return sid
    from app.model_guard import STOPPED, UNAVAILABLE
    expected = UNAVAILABLE if mode in {"500", "hang", "slow"} else STOPPED
    if mode == "normal":
        expected = stub.STUB_TEXT
    assert sid == previous, "session changed"
    assert len(calls) == CASES[mode] and answer == expected, mode
    assert calls[0][1] == 4096 and all(0 < limit <= 4096 for _, limit in calls), mode
    if mode in {"hang", "slow"}:
        assert 24 <= calls[1][0] - calls[0][0] <= 28 and 49 <= elapsed < 60, mode
    return sid


async def check_web(baseline, input_only):
    from app.routers.chat import router

    api = FastAPI()
    api.include_router(router)
    os.environ["MODEL_STUB_MODE"] = "normal"
    if input_only:
        transport = httpx.ASGITransport(app=api, client=("192.0.2.1", 10000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            session = await client.post("/chat/sessions", json={})
            sid = session.raise_for_status().json()["id"]
            for chars in (4000, 4001):
                stub.app.state.calls = []
                response = await client.post(
                    f"/chat/sessions/{sid}/messages", json={"content": "A" * chars},
                )
                requests = len(stub.app.state.calls)
                print(f"RESULT input chars={chars} status={response.status_code} "
                      f"requests={requests}", flush=True)
                if not baseline:
                    assert (response.status_code, requests) == ((200, 1) if chars == 4000 else (422, 0))
        return
    for phase, ip, count, expected in (
        ("dialog", "192.0.2.1", 100, 10), ("user", "192.0.2.1", 3, 2),
        ("global", "192.0.2.2", 2, 1),
    ):
        transport = httpx.ASGITransport(app=api, client=(ip, 10000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            session = await client.post("/chat/sessions", json={})
            sid = session.raise_for_status().json()["id"]
            replies, requests = [], 0
            for i in range(count):
                stub.app.state.calls = []
                response = await client.post(
                    f"/chat/sessions/{sid}/messages", json={"content": f"{i:04}" + "A" * 3996},
                    headers={"X-Real-IP": f"192.0.2.{i + 10}"},
                )
                replies.append(response.raise_for_status().json()["content"])
                requests += len(stub.app.state.calls)
            print(f"RESULT {phase} sent={count} normal={replies.count(stub.STUB_TEXT)} "
                  f"requests={requests}", flush=True)
            if not baseline:
                from app.model_guard import BUDGET_MESSAGES
                assert requests == expected
                assert replies == ([stub.STUB_TEXT] * expected
                                   + [BUDGET_MESSAGES["budget_" + phase]] * (count - expected))
    if not baseline:
        from sqlalchemy import select
        from app.db import SessionLocal
        from app.models import TokenUsage
        with SessionLocal() as db:
            rows = db.scalars(select(TokenUsage)).all()
            for scope, expected in (("dialog", [20, 40, 200]), ("user", [20, 240]), ("global", [260])):
                values = sorted(row.tokens for row in rows if row.scope == scope)
                print(f"RESULT {scope} tokens={values}", flush=True)
                assert values == expected


async def run(modes, directory, command, baseline):
    backend = (baseline or ROOT) / "backend"
    sys.path.insert(0, str(backend))
    profile = shutil.copytree(backend / "hermes-profile", directory / "profile")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        for key in list(os.environ):
            if key.upper() not in {
                "SYSTEMROOT", "PATH", "WINDIR", "COMSPEC", "TEMP", "TMP", "PATHEXT",
                "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)", "LANG",
            }:
                del os.environ[key]
        os.environ.update(
            HOME=str(directory), USERPROFILE=str(directory), APPDATA=str(directory),
            LOCALAPPDATA=str(directory), HERMES_HOME=str(profile), HERMES_CWD=str(directory),
            HERMES_COMMAND=f'"{command.as_posix()}"', HERMES_MODEL="deepseek-v4.1-flash",
            HERMES_BASE_URL=url + "/v1", OPENAI_API_KEY="stub-only", MCP_PUBLIC_URL=url + "/mcp",
            HERMES_REASONING_EFFORT="low", PYTHONUTF8="1", NO_PROXY="127.0.0.1,localhost",
            HTTP_PROXY=url, HTTPS_PROXY=url,
            DATABASE_URL="sqlite:///stand.db", APP_ENV="test",
            TOKEN_DIALOG_LIMIT="2000000", TOKEN_USER_DAILY_LIMIT="4000000",
            TOKEN_GLOBAL_DAILY_LIMIT="8000000", TOKEN_CALL_RESERVE="128000",
        )
        if modes == ["budget"]:
            # Fixed usage reported by this stub: 12 input + 8 output.
            os.environ.update(TOKEN_CALL_RESERVE="20", TOKEN_DIALOG_LIMIT="200",
                              TOKEN_USER_DAILY_LIMIT="240", TOKEN_GLOBAL_DAILY_LIMIT="260")
        from app.db import Base, engine
        from app.hermes_client import hermes_manager
        from app import models  # noqa: F401
        Base.metadata.create_all(engine)
        server = uvicorn.Server(uvicorn.Config(
            stub.app, log_level="critical", timeout_graceful_shutdown=0
        ))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("stub startup failed")
                await asyncio.sleep(0.02)
            if modes in (["budget"], ["input"]):
                return await check_web(baseline, modes == ["input"])
            sid = await hermes_manager.start_session("stand")
            for mode in modes:
                sid = await check(hermes_manager, mode, sid, baseline)
                if mode != "normal" and not baseline:
                    # Verify the same session is usable after cancellation.
                    sid = await check(hermes_manager, "normal", sid, baseline)
        finally:
            await hermes_manager.close_all()
            engine.dispose()
            server.should_exit = True
            await task


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="trusted local checkout of team master")
    parser.add_argument("modes", nargs="*", default=list(CASES)[:-2])
    args = parser.parse_args()
    if args.modes not in (["budget"], ["input"]) and not set(args.modes) <= CASES.keys():
        parser.error(f"choose from {list(CASES)} or run budget or input separately")
    baseline = args.baseline.resolve() if args.baseline else None
    errors = ProtocolErrors()
    logging.getLogger().addHandler(errors)
    binary = shutil.which(os.getenv("HERMES_COMMAND", "hermes-acp"))
    if not binary:
        parser.error("Set HERMES_COMMAND to the path to hermes-acp 0.19.0")
    with tempfile.TemporaryDirectory() as tmp:
        old = Path.cwd()
        try:
            os.chdir(tmp)
            asyncio.run(run(args.modes, Path(tmp), Path(binary), baseline))
            print(f"RESULT acp_parse_errors={errors.count}")
            if not baseline:
                assert errors.count == 0
        finally:
            os.chdir(old)
