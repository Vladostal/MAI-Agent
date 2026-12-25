"""Process-local outbound rate limits and circuit breakers, shared by channels."""

from collections import deque
from contextlib import contextmanager
from enum import StrEnum
from math import ceil
from threading import Lock
from time import monotonic

from app.config import get_settings
from app.events import Event, Reason, emit_event


class Service(StrEnum):
    FIS = "fis"
    OWN_DB = "own_db"
    TELEGRAM = "telegram"
    EMBEDDINGS = "embeddings"
    EPGU = "epgu"
    CRM = "crm"


SERVICE_NAMES = {
    Service.FIS: "ФИС ГИА",
    Service.OWN_DB: "база данных агента",
    Service.TELEGRAM: "Telegram",
    Service.EMBEDDINGS: "сервис эмбеддингов",
    Service.EPGU: "ЕПГУ",
    Service.CRM: "CRM",
}


class ServiceUnavailable(RuntimeError):
    def __init__(self, service: Service, reason: Reason, retry_after_seconds: int = 1):
        self.service = service
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Сервис «{SERVICE_NAMES[service]}» временно недоступен. "
            f"Повторите запрос через {retry_after_seconds} с."
        )


class ServiceGuard:
    """Permit one half-open probe and isolate late results from older generations."""

    def __init__(self, service: Service, calls_per_minute: int, max_concurrent: int, *,
                 clock=monotonic):
        self.service = service
        self.calls_per_minute = calls_per_minute
        self.max_concurrent = max_concurrent
        self._clock = clock
        self._lock = Lock()
        self._calls = deque()
        self._active = 0
        self._failures = 0
        self._open_until: float | None = None
        self._probing = False
        self._generation = 0

    def _reject(self, reason: Reason, retry: int, limit: int | None = None):
        emit_event(Event.REJECTED, reason, service=self.service.value, limit=limit,
                   retry_after_seconds=retry)
        raise ServiceUnavailable(self.service, reason, retry)

    def _acquire(self) -> int:
        with self._lock:
            now = self._clock()
            if self._open_until is not None:
                remaining = ceil(self._open_until - now)
                if remaining > 0 or self._probing:
                    self._reject(Reason.CIRCUIT_OPEN, max(1, remaining))
            while self._calls and self._calls[0] <= now - 60:
                self._calls.popleft()
            if len(self._calls) >= self.calls_per_minute:
                retry = max(1, ceil(self._calls[0] + 60 - now))
                self._reject(Reason.OUTBOUND_RATE_LIMIT, retry, self.calls_per_minute)
            if self._active >= self.max_concurrent:
                self._reject(Reason.OUTBOUND_CONCURRENCY_LIMIT, 1, self.max_concurrent)
            if self._open_until is not None:
                self._probing = True
            self._calls.append(now)
            self._active += 1
            return self._generation

    def _finish(self, generation: int, failed: bool | None):
        with self._lock:
            self._active -= 1
            if generation != self._generation:
                return
            if failed is None:
                self._probing = False
                return
            if failed:
                self._failures += 1
                emit_event(Event.SERVICE_FAILURE, Reason.SERVICE_UNAVAILABLE,
                           service=self.service.value, count=self._failures)
                if self._probing or self._failures >= 5:
                    self._open_until = self._clock() + 30
                    self._probing = False
                    self._generation += 1
                    emit_event(Event.CIRCUIT_OPENED, Reason.CIRCUIT_OPEN,
                               service=self.service.value, count=self._failures,
                               retry_after_seconds=30)
            else:
                if self._probing:
                    emit_event(Event.CIRCUIT_RECOVERED, Reason.SERVICE_RECOVERED,
                               service=self.service.value)
                self._failures = 0
                self._open_until = None
                self._probing = False

    @contextmanager
    def call(self, is_failure):
        """Wrap one actual outbound operation, including response validation."""
        generation = self._acquire()
        failed = None
        try:
            yield
        except Exception as exc:
            failed = is_failure(exc)
            raise
        else:
            failed = False
        finally:
            self._finish(generation, failed)


settings = get_settings()
service_guards = {
    service: ServiceGuard(service, getattr(settings, f"{service.value}_calls_per_minute"),
                          8 if service in {Service.FIS, Service.OWN_DB, Service.TELEGRAM,
                                           Service.EMBEDDINGS} else 4)
    for service in Service
}
