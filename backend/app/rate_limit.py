"""Small process-local sliding-window limits for the single Backend instance."""

from collections import defaultdict, deque
from time import monotonic


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._events: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        self._events.clear()

    def allow(self, scope: str, key: str, limit: int, period_seconds: int = 60) -> bool:
        now = monotonic()
        if len(self._events) >= 2048:
            expired_before = now - period_seconds
            for event_key, old_events in list(self._events.items()):
                while old_events and old_events[0] <= expired_before:
                    old_events.popleft()
                if not old_events:
                    del self._events[event_key]
        events = self._events[(scope, key)]
        cutoff = now - period_seconds
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= limit:
            return False
        events.append(now)
        return True


rate_limiter = SlidingWindowLimiter()
