"""Persistent admission control for all model attempts in a Hermes turn."""
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.config import get_settings
from app.db import SessionLocal
from app.models import TokenUsage


class BudgetExceeded(Exception):
    def __init__(self, scope: str):
        self.reason = "budget_" + scope
        super().__init__(self.reason)


@dataclass(frozen=True)
class Counter:
    scope: str
    subject: str
    period: date
    limit: int

    @property
    def key(self):
        return dict(scope=self.scope, subject=self.subject, period=self.period)


@dataclass(frozen=True)
class Reservation:
    counters: tuple[Counter, ...]
    amount: int

    def settle(self, actual: int) -> None:
        """Adjust the original day's counters, even across UTC midnight."""
        if actual < 0:
            raise ValueError("Negative token usage")
        if actual == self.amount:
            return
        with SessionLocal.begin() as db:
            for counter in self.counters:
                result = db.execute(
                    update(TokenUsage).filter_by(**counter.key)
                    .values(tokens=TokenUsage.tokens + (actual - self.amount))
                )
                if result.rowcount != 1:
                    raise RuntimeError("Missing token reservation")


def utc_day() -> date:
    return datetime.now(UTC).date()


class TokenBudget:
    def __init__(self, dialog: str, user_key: str):
        self.dialog = sha256(dialog.encode()).hexdigest()
        self.user = sha256(user_key.encode()).hexdigest()

    def _reservation(self) -> Reservation:
        settings = get_settings()
        day = utc_day()
        # Use the same row order for all writers. Dialog usage never resets.
        return Reservation((
            Counter("global", "*", day, settings.token_global_daily_limit),
            Counter("user", self.user, day, settings.token_user_daily_limit),
            Counter("dialog", self.dialog, date.min, settings.token_dialog_limit),
        ), settings.token_call_reserve)

    def check(self) -> None:
        """Cheap early denial before restarting Hermes. reserve() is authoritative."""
        reservation = self._reservation()
        with SessionLocal() as db:
            for counter in reservation.counters:
                value = db.scalar(select(TokenUsage.tokens).filter_by(**counter.key)) or 0
                if value + reservation.amount > counter.limit:
                    raise BudgetExceeded(counter.scope)

    def reserve(self) -> Reservation:
        reservation = self._reservation()
        with SessionLocal.begin() as db:
            insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
            for counter in reservation.counters:
                amount = reservation.amount
                if amount > counter.limit:
                    raise BudgetExceeded(counter.scope)
                # Conditional upsert locks the row even for concurrent first use.
                # Raising rolls back previous scopes. No DB locks during inference.
                stmt = insert(TokenUsage).values(**counter.key, tokens=amount)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["scope", "subject", "period"],
                    set_={"tokens": TokenUsage.tokens + amount},
                    where=TokenUsage.tokens <= counter.limit - amount,
                ).returning(TokenUsage.tokens)
                if db.scalar(stmt) is None:
                    raise BudgetExceeded(counter.scope)
        return reservation
