import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from secrets import compare_digest

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db import engine
from app.events import Event, Reason, emit_event
from app.hermes_client import hermes_manager
from app.mcp_tools import mcp
from app.routers import chat
from app.telegram_service import telegram_service

# uvicorn's default logging config covers only "uvicorn*" loggers; without an
# explicit root handler the app's INFO logs (Telegram polling, agent calls)
# are silently dropped. basicConfig is a no-op when handlers already exist.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Telegram's Bot API embeds the token in the URL, which HTTPX logs at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)

settings = get_settings()
mcp_app = mcp.http_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.app_env == "test":
        yield
        return
    async with mcp_app.lifespan(app):
        await telegram_service.start()
        reaper = asyncio.create_task(hermes_manager.reap_idle(), name="mai-agent-hermes-reaper")
        try:
            yield
        finally:
            await telegram_service.stop()
            reaper.cancel()
            with suppress(asyncio.CancelledError):
                await reaper
            await hermes_manager.close_all()


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.middleware("http")
async def authenticate_mcp(request: Request, call_next):
    path = request.scope["path"]
    if path == "/mcp" or path.startswith("/mcp/"):
        key = settings.mcp_api_key.get_secret_value()
        expected = f"Bearer {key}".encode()
        provided = request.headers.get("authorization", "").encode()
        if not key or not compare_digest(provided, expected):
            emit_event(Event.REJECTED, Reason.MCP_ACCESS_DENIED, service="mcp", status_code=401)
            return JSONResponse(
                {"detail": "Invalid MCP credentials"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
    return await call_next(request)


app.include_router(chat.router)


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready", tags=["system"])
def readiness() -> dict[str, str]:
    migrations = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    expected = set(migrations.get_heads())
    try:
        with engine.connect() as connection:
            current = set(MigrationContext.configure(connection).get_current_heads())
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Database is unavailable") from exc
    if current != expected:
        raise HTTPException(status_code=503, detail="Database migrations are pending")
    return {"status": "ready"}


try:
    app.mount("/", mcp_app)
except AttributeError:
    # FastMCP versions without HTTP mounting can still run the registered tools separately.
    pass
