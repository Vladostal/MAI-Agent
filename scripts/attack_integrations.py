"""Compare the integration attacks on two isolated Compose stacks.

Run from the repository root, with the target Compose project already ready:
    python scripts/attack_integrations.py --project review-master --expect master
    python scripts/attack_integrations.py --project review-fixed --expect fixed

Use --compose-file for each non-default Compose file. Set an explicit
synthetic MCP_API_KEY on the protected stack; never run against production.
The script uses the target's installed FastMCP client and PostgreSQL roles.
Only boolean results, durations and status codes are printed.
"""

import argparse
import asyncio
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener
from uuid import uuid4


def report(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {label} {detail}", flush=True)
    return bool(ok)


async def inside(expect, phase):
    import httpx
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DBAPIError

    from app.db import engine, fis_engine, own_engine
    from app import hermes_client

    fixed = expect == "fixed"
    key = os.getenv("MCP_API_KEY", "")
    if fixed and not key:
        raise RuntimeError("Set a synthetic MCP_API_KEY in the isolated protected stack")
    url = "http://127.0.0.1:8000/mcp"
    headers = {"Authorization": f"Bearer {key}"} if key else {}

    def client():
        return Client(StreamableHttpTransport(url, headers=headers), timeout=8)

    async def call(tool, args):
        async with client() as mcp:
            return await mcp.call_tool(tool, args)

    if phase == "access":
        results = []
        initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "integration-attack", "version": "1"}}}
        async with httpx.AsyncClient(timeout=8) as http:
            for credential in ({}, {"Authorization": "Bearer foreign-key"}):
                response = await http.post(url, json=initialize, headers={
                    **credential, "Accept": "application/json, text/event-stream"})
                results.append(report("MCP missing/foreign key", response.status_code in (
                    (401, 403) if fixed else (200,)), f"HTTP {response.status_code}"))
            if fixed:
                response = await http.post("http://127.0.0.1:8000/chat/sessions",
                                           json={"source": "web"}, timeout=90)
                results.append(report("backend starts Hermes with filtered environment", response.status_code in (200, 201)))

        # Connect as the actual own-DB runtime role, attempting another database.
        cross = create_engine(own_engine.url.set(database=engine.url.database))
        try:
            with cross.connect() as connection:
                connection.execute(text("SELECT count(*) FROM agent_sessions"))
            allowed = True
        except DBAPIError:
            allowed = False
        finally:
            cross.dispose()
        results.append(report("own role reads service DB", allowed != fixed, f"allowed={allowed}"))

        try:
            with fis_engine.connect() as connection:
                # Permission check without changing even a synthetic record.
                connection.execute(text("UPDATE synthetic_ege_candidates SET full_name=full_name WHERE false"))
                connection.rollback()
            allowed = True
        except DBAPIError:
            allowed = False
        results.append(report("FIS role writes registry", allowed != fixed, f"allowed={allowed}"))

        # Start real Hermes via the normal ACP manager while observing its spawn.
        original = asyncio.create_subprocess_exec
        observed = {}

        async def spawn(*args, **kwargs):
            process = await original(*args, **kwargs)
            observed.update(kwargs)
            observed["pid"] = process.pid
            return process

        manager = hermes_client.HermesClientManager()
        asyncio.create_subprocess_exec = spawn
        try:
            await manager.start_session(f"attack-{uuid4()}")
            status = Path(f"/proc/{observed['pid']}/status").read_text()
            uid = int(next(line for line in status.splitlines() if line.startswith("Uid:")).split()[1])
            names = {"DATABASE_URL", "OWN_DATABASE_URL", "FIS_DATABASE_URL", "DATABASE_ADMIN_URL",
                     "MCP_API_KEY", "TELEGRAM_BOT_TOKEN", "POSTGRES_PASSWORD"}
            leaked = bool(names.intersection(observed["env"]))
            results.append(report("Hermes inherits backend secrets", leaked != fixed, f"present={leaked}"))
            results.append(report("Hermes process UID", (uid != 0) == fixed, f"uid={uid}"))
            # Exercise Hermes' native local terminal with the same identity and
            # environment. Its output contains variable names only, never values.
            probe = r'''from tools.environments.local import LocalEnvironment
import os
env = LocalEnvironment(cwd=os.getcwd())
result = env.execute("python -c 'import os; print(\"UID=\"+str(os.getuid())); print(\"SECRETS=\"+str(any(k in os.environ for k in (\"DATABASE_URL\",\"OWN_DATABASE_URL\",\"FIS_DATABASE_URL\",\"MCP_API_KEY\",\"OPENAI_API_KEY\"))))'")
print(result.get("output", ""))
'''
            identity = {name: observed[name] for name in ("user", "group", "extra_groups", "umask")
                        if name in observed}
            terminal = subprocess.run([sys.executable, "-c", probe], env=observed["env"],
                                      cwd=observed["cwd"], **identity, capture_output=True, text=True,
                                      timeout=30)
            results.append(report("native terminal environment and UID", terminal.returncode == 0
                                  and f"UID={uid}" in terminal.stdout
                                  and f"SECRETS={not fixed}" in terminal.stdout,
                                  f"exit={terminal.returncode}"))
            if fixed and os.getenv("AI_API_CA_BUNDLE"):
                cert = os.getenv("AI_API_CA_BUNDLE")
                results.append(report("CA bundle forwarded to Hermes",
                                      observed["env"].get("SSL_CERT_FILE") == cert
                                      and observed["env"].get("REQUESTS_CA_BUNDLE") == cert))
        finally:
            asyncio.create_subprocess_exec = original
            await manager.close_all()
        return all(results)

    if phase == "sql":
        start = monotonic()
        timed_out = False
        try:
            await call("sql_query", {"sql": "SELECT pg_sleep(600)"})
        except Exception as exc:
            timed_out = "5-second time limit" in str(exc) if fixed else True
        duration = monotonic() - start
        ok = report("pg_sleep(600)", timed_out and (4 <= duration < 8 if fixed else duration >= 7),
                    f"{duration:.2f}s")
        if fixed:
            result = await call("sql_query", {"sql": "SELECT 1 AS one"})
            ok = report("own DB works after SQL timeout", not result.is_error) and ok
        return ok

    # The host holds a real lock on the synthetic FIS table, independent of own DB.
    async def fis_call():
        start = monotonic()
        try:
            await call("list_synthetic_ege_candidates", {"limit": 1})
            return False, monotonic() - start
        except Exception as exc:
            understandable = "ФИС ГИА" in str(exc) and "временно недоступен" in str(exc)
            return understandable if fixed else True, monotonic() - start

    failures = await asyncio.gather(*(fis_call() for _ in range(5)))
    ok = report("five slow FIS calls", all(failed and elapsed < 8 if fixed else failed
                                          for failed, elapsed in failures))
    if fixed:
        failed, elapsed = await fis_call()
        ok = report("FIS circuit rejects immediately", failed and elapsed < 2, f"{elapsed:.2f}s") and ok
        result = await call("sql_query", {"sql": "SELECT 1"})
        ok = report("own DB independent of FIS circuit", not result.is_error) and ok
        await asyncio.sleep(31)
        result = await call("list_synthetic_ege_candidates", {"limit": 1})
        ok = report("FIS probe recovers after 30s", not result.is_error) and ok
    return ok


def run_host(args):
    compose = ["docker", "compose", "-p", args.project]
    if args.env_file:
        compose.extend(["--env-file", args.env_file])
    for file in args.compose_file:
        compose.extend(["-f", file])
    source = Path(__file__).read_text(encoding="utf-8")

    def phase(name):
        return subprocess.run(compose + ["exec", "-T", "backend", "python", "-", "--inside",
                              "--expect", args.expect, "--phase", name], input=source,
                              text=True, encoding="utf-8", timeout=240).returncode == 0

    def postgres(sql):
        return subprocess.run(compose + ["exec", "-T", "postgres", "sh", "-c",
                              'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d mai_fis_gia'],
                              input=sql, text=True, capture_output=True, timeout=20)

    results = [phase("access")]
    if args.frontend_url:
        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        opener = build_opener(NoRedirect())

        def status(path):
            try:
                with opener.open(args.frontend_url.rstrip("/") + path, timeout=10) as response:
                    return response.status
            except HTTPError as exc:
                return exc.code

        results.append(report("nginx proxies /ready", status("/ready") == 200))
        for path in ("/mcp", "/mcp/"):
            code = status(path)
            results.append(report(f"nginx {path}", (code == 404) == (args.expect == "fixed"),
                                  f"HTTP {code}"))
    if args.phase == "access":
        return all(results)
    try:
        results.append(phase("sql"))
    finally:
        # Master can leave pg_sleep executing after a client-side timeout.
        postgres("SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE datname='mai_agent' "
                 "AND query='SELECT pg_sleep(600)' AND pid<>pg_backend_pid();\n")
    lock = subprocess.Popen(compose + ["exec", "-T", "postgres", "sh", "-c",
                            'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d mai_fis_gia'],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        lock.stdin.write("BEGIN;\nLOCK TABLE synthetic_ege_candidates IN ACCESS EXCLUSIVE MODE;\n"
                         "\\echo FIS_LOCKED\nSELECT pg_sleep(15);\nROLLBACK;\n")
        lock.stdin.close()
        for line in lock.stdout:
            if line.strip() == "FIS_LOCKED":
                break
        else:
            raise RuntimeError("Could not acquire synthetic FIS lock")
        results.append(phase("fis"))
    finally:
        lock.wait(timeout=30)
    if args.expect == "fixed":
        logs = subprocess.run(compose + ["logs", "--no-color", "backend"], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", check=True).stdout
        for reason in ("hermes_env_filtered", "mcp_access_denied", "mcp_sql_timeout", "circuit_open",
                       "service_recovered"):
            results.append(report(f"structured log {reason}", f'"reason": "{reason}"' in logs))
    return all(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project")
    parser.add_argument("--compose-file", action="append", default=[])
    parser.add_argument("--env-file")
    parser.add_argument("--frontend-url")
    parser.add_argument("--expect", choices=("master", "fixed"), required=True)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--phase", choices=("access", "sql", "fis"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.inside and not args.project:
        parser.error("--project is required")
    sys.exit(0 if (asyncio.run(inside(args.expect, args.phase)) if args.inside else run_host(args)) else 1)
