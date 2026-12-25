"""Idempotent bootstrap for the three-database architecture.

Runs before ``alembic upgrade head`` (see the backend entrypoint) and makes
sure the Postgres server holds the three independent databases:

- the Backend service database (name from ``DATABASE_URL``) — created by
  Postgres itself (``POSTGRES_DB``); alembic manages its schema;
- the agent's own database (``OWN_DATABASE_URL``) —
  applicants, applications, ege_scores, ratings, knowledge_*;
- the synthetic ФИС ГИА database (``FIS_DATABASE_URL``) —
  the EGE results source, seeded from ``fixtures/synthetic_ege_registry.json``.

SQLite (unit tests) is a single file: no separate databases are needed and
only the table layouts are ensured.
"""

import json
from pathlib import Path

from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import Base, engine, fis_engine, own_engine
from app.synthetic_ege_registry import SyntheticCandidateInput, SyntheticEgeInput, load_fixture
from pydantic import TypeAdapter

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "fixtures" / "synthetic_ege_registry.json"

OWN_BUSINESS_DDL = """
CREATE TABLE IF NOT EXISTS applicants (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    full_name TEXT NOT NULL,
    date_of_birth DATE,
    contact TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ege_scores (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    applicant_id UUID NOT NULL REFERENCES applicants(id) ON DELETE CASCADE,
    candidate_id TEXT,
    subject TEXT NOT NULL,
    year INTEGER NOT NULL,
    score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (applicant_id, subject, year)
);

CREATE TABLE IF NOT EXISTS applications (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    applicant_id UUID NOT NULL REFERENCES applicants(id) ON DELETE CASCADE,
    program_code TEXT NOT NULL,
    program_name TEXT,
    form TEXT NOT NULL CHECK (form IN ('budget', 'paid')),
    status TEXT NOT NULL DEFAULT 'new',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ratings (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    program_code TEXT NOT NULL,
    form TEXT NOT NULL,
    year INTEGER NOT NULL,
    applicant_id UUID NOT NULL REFERENCES applicants(id) ON DELETE CASCADE,
    place INTEGER,
    total_score NUMERIC(6, 2),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (program_code, form, year, applicant_id)
);
"""


def _ensure_server_databases(admin_url, targets) -> None:
    server_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with server_engine.connect() as conn:
            driver = conn.connection.driver_connection
            for target in targets:
                role = sql.Identifier(target.username)
                if not driver.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname = %s", (target.username,)
                ).fetchone():
                    driver.execute(sql.SQL("CREATE ROLE {}").format(role))
                driver.execute(
                    sql.SQL("ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                            "NOREPLICATION NOBYPASSRLS PASSWORD {}").format(
                        role, sql.Literal(target.password)
                    )
                )
            for target in targets:
                role = sql.Identifier(target.username)
                database = sql.Identifier(target.database)
                if not driver.execute(
                    "SELECT 1 FROM pg_database WHERE datname = %s", (target.database,)
                ).fetchone():
                    driver.execute(sql.SQL("CREATE DATABASE {}").format(database))
                driver.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC, {}").format(
                    database, sql.SQL(", ").join(sql.Identifier(item.username) for item in targets)
                ))
                if target == targets[-1]:
                    driver.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, role))
                else:
                    driver.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(database, role))
                    driver.execute(sql.SQL("GRANT ALL ON DATABASE {} TO {}").format(database, role))
    finally:
        server_engine.dispose()


def _seed_fis(admin_engine) -> None:
    """Ensure ФИС tables exist and hold the synthetic fixture (idempotent)."""
    tables = {
        "synthetic_ege_candidates": Base.metadata.tables["synthetic_ege_candidates"],
        "synthetic_ege_results": Base.metadata.tables["synthetic_ege_results"],
    }
    with admin_engine.begin() as conn:
        for table in tables.values():
            table.create(bind=conn, checkfirst=True)

    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    candidates = TypeAdapter(list[SyntheticCandidateInput]).validate_python(raw.get("candidates", []))
    results = TypeAdapter(list[SyntheticEgeInput]).validate_python(raw.get("results", []))
    if not candidates and not results:
        return
    with admin_engine.connect() as conn:
        existing = conn.execute(text("SELECT count(*) FROM synthetic_ege_candidates")).scalar()
    if existing:
        return  # registry already loaded; the fixture is the only supported writer
    with Session(admin_engine) as db:
        load_fixture(db, candidates, results)
    print(f"[init-databases] seeded ФИС ГИА: {len(candidates)} candidates, {len(results)} results")


def _ensure_own() -> None:
    """Ensure the agent's own database layout (knowledge_* + business tables)."""
    is_postgres = own_engine.dialect.name == "postgresql"
    knowledge_tables = [
        Base.metadata.tables["knowledge_sources"],
        Base.metadata.tables["knowledge_chunks"],
    ]
    with own_engine.begin() as conn:
        for table in knowledge_tables:
            table.create(bind=conn, checkfirst=True)
    with own_engine.begin() as conn:
        for statement in [s.strip() for s in OWN_BUSINESS_DDL.split(";") if s.strip()]:
            if is_postgres:
                conn.execute(text(statement))


def _configure_database(admin_url, target, readonly: bool) -> None:
    admin_engine = create_engine(admin_url.set(database=target.database))
    role = sql.Identifier(target.username)
    try:
        if readonly:
            _seed_fis(admin_engine)
        with admin_engine.begin() as conn:
            driver = conn.connection.driver_connection
            driver.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            if readonly:
                driver.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
                driver.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(role))
                return
            driver.execute("CREATE EXTENSION IF NOT EXISTS vector")
            driver.execute(sql.SQL("ALTER SCHEMA public OWNER TO {}").format(role))
            # Existing installations created these tables under the bootstrap login.
            tables = driver.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
            for (name,) in tables:
                driver.execute(sql.SQL("ALTER TABLE {} OWNER TO {}").format(
                    sql.Identifier("public", name), role
                ))
    finally:
        admin_engine.dispose()


def main() -> None:
    if get_settings().database_url.startswith("sqlite"):
        with engine.begin() as conn:
            for table in (
                Base.metadata.tables["knowledge_sources"],
                Base.metadata.tables["knowledge_chunks"],
                Base.metadata.tables["synthetic_ege_candidates"],
                Base.metadata.tables["synthetic_ege_results"],
            ):
                table.create(bind=conn, checkfirst=True)
        _seed_fis_sqlite()
        print("[init-databases] sqlite: single-file layout ensured")
        return
    settings = get_settings()
    if not settings.database_admin_url:
        raise RuntimeError("DATABASE_ADMIN_URL is required for PostgreSQL bootstrap")
    admin_url = make_url(settings.database_admin_url)
    targets = (engine.url, own_engine.url, fis_engine.url)
    if (
        any(not target.username or not target.password or not target.database for target in targets)
        or len({target.username for target in targets} | {admin_url.username}) != 4
        or len({target.database for target in targets}) != 3
    ):
        raise RuntimeError("Configure three distinct database names and four distinct database logins")
    _ensure_server_databases(admin_url, targets)
    for target in targets:
        _configure_database(admin_url, target, readonly=target == fis_engine.url)
    _ensure_own()
    print("[init-databases] three-database layout ready")


def _seed_fis_sqlite() -> None:
    """Seed the ФИС fixture into the shared SQLite file (unit-test layout)."""
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    candidates = TypeAdapter(list[SyntheticCandidateInput]).validate_python(raw.get("candidates", []))
    results = TypeAdapter(list[SyntheticEgeInput]).validate_python(raw.get("results", []))
    if not candidates and not results:
        return
    from app.db import FisSessionLocal

    with FisSessionLocal() as db:
        from sqlalchemy import text

        existing = db.execute(text("SELECT count(*) FROM synthetic_ege_candidates")).scalar()
        if not existing:
            load_fixture(db, candidates, results)


if __name__ == "__main__":
    main()
