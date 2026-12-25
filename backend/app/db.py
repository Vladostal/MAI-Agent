"""Database engines for the three-database architecture.

- ``engine`` / ``SessionLocal`` — the Backend's service database
  (operational data only: agent_sessions, telegram_checkpoints, token_usage, alembic).
- ``own_engine`` / ``OwnSessionLocal`` — the agent's own database
  (applicants, applications, ege_scores, ratings, knowledge_*); this is the
  database the ``sql_query`` MCP tool exposes to the agent.
- ``fis_engine`` / ``FisSessionLocal`` — the synthetic ФИС ГИА database
  (EGE results source); exposed to the agent read-only through the ФИС MCP
  tools.

Each PostgreSQL database has its own connection URL. For SQLite (unit tests)
all three point at the same file.
"""

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


settings = get_settings()
database_url = settings.database_url
engine_options = {"pool_pre_ping": True}
if database_url.startswith("sqlite"):
    engine_options["connect_args"] = {"check_same_thread": False}


def _runtime_url(url: str | None, database: str, username: str, password: str):
    if database_url.startswith("sqlite"):
        return database_url
    if url:
        return url
    # Local development uses the same server and independent runtime logins.
    return make_url(database_url).set(database=database, username=username, password=password)


def _make_engine(url):
    options = dict(engine_options)
    if make_url(url).get_backend_name() == "postgresql":
        options.update(connect_args={"connect_timeout": 5}, pool_timeout=5)
    return create_engine(url, **options)


# Service database (Backend operational data).
engine = _make_engine(database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

# The agent's own database (sql_query MCP target).
own_engine = _make_engine(_runtime_url(
    settings.own_database_url, "mai_agent", "mai_agent_runtime", settings.own_db_password.get_secret_value()
))
OwnSessionLocal = sessionmaker(bind=own_engine, autoflush=False, autocommit=False)

# Synthetic ФИС ГИА database (ФИС MCP tools target).
fis_engine = _make_engine(_runtime_url(
    settings.fis_database_url, "mai_fis_gia", "mai_fis_reader", settings.fis_db_password.get_secret_value()
))
FisSessionLocal = sessionmaker(bind=fis_engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
