"""Exercise only 0016 and simultaneous admission on a disposable Postgres DB.

Set TOKEN_TEST_DATABASE_URL to a postgresql+psycopg:// test URL. A new,
isolated schema holds both alembic_version and token_usage for this run.
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, inspect, select, text
from sqlalchemy.schema import CreateSchema, DropSchema


def check(scope, capacity):
    from app.db import SessionLocal
    from app.token_budget import BudgetExceeded, TokenBudget, TokenUsage

    barrier = Barrier(24)

    def attempt(i):
        dialog = "same" if scope == "dialog" else str(i)
        user = str(i) if scope == "global" else "same"
        budget = TokenBudget(dialog, user)
        barrier.wait(timeout=15)
        try:
            return budget.reserve()
        except BudgetExceeded as exc:
            assert exc.reason == "budget_" + scope
            return None

    with ThreadPoolExecutor(max_workers=24) as workers:
        reservations = [r for r in workers.map(attempt, range(24)) if r]
        assert len(reservations) == capacity
        list(workers.map(lambda r: r.settle(7), reservations))
    with SessionLocal.begin() as db:
        rows = db.scalars(select(TokenUsage)).all()
        for name in ("dialog", "user", "global"):
            assert sum(row.tokens for row in rows if row.scope == name) == 7 * capacity
        db.execute(delete(TokenUsage))
    print(f"RESULT {scope} admitted={capacity}/24 tokens={7 * capacity}")


def run():
    url = os.environ.get("TOKEN_TEST_DATABASE_URL", "")
    if not url.startswith("postgresql+psycopg://"):
        raise SystemExit("Set TOKEN_TEST_DATABASE_URL to a dedicated PostgreSQL test database")
    backend = Path(__file__).resolve().parents[1] / "backend"
    os.chdir(backend)
    sys.path.insert(0, str(backend))
    schema = "test_tokens_" + uuid4().hex
    admin = create_engine(url)
    with admin.begin() as db:
        db.execute(CreateSchema(schema))
    try:
        os.environ.update(
            DATABASE_URL=url, PGOPTIONS=f"-c search_path={schema}",
            TOKEN_CALL_RESERVE="10", TOKEN_DIALOG_LIMIT="30",
            TOKEN_USER_DAILY_LIMIT="40", TOKEN_GLOBAL_DAILY_LIMIT="80",
        )
        from app.db import engine
        with engine.connect() as conn:
            if conn.scalar(text("select current_schema()")) != schema:
                raise RuntimeError("Test schema is not isolated")
        cfg = Config("alembic.ini")
        command.stamp(cfg, "0014_drop_external_data")
        command.upgrade(cfg, "0016_token_usage")
        assert inspect(engine).has_table("token_usage", schema=schema)
        command.downgrade(cfg, "0014_drop_external_data")
        assert not inspect(engine).has_table("token_usage", schema=schema)
        command.upgrade(cfg, "0016_token_usage")
        print(f"RESULT PostgreSQL {engine.dialect.server_version_info} migration OK")
        for scope, capacity in (("dialog", 3), ("user", 4), ("global", 8)):
            check(scope, capacity)
        engine.dispose()
    finally:
        with admin.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
        admin.dispose()


if __name__ == "__main__":
    run()
