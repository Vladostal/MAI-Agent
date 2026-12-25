import json
from datetime import datetime

from app.events import Event, Reason, emit_event


def test_rejection_event_has_shared_json_schema(caplog):
    emit_event(Event.REJECTED, Reason.MESSAGE_RATE_LIMIT, service="web", limit=1,
               retry_after_seconds=3, status_code=429)
    event = json.loads(caplog.records[-1].message)
    assert datetime.fromisoformat(event.pop("timestamp")).utcoffset().total_seconds() == 0
    assert event == {
        "event": "request_rejected", "reason": "message_rate_limit", "service": "web",
        "limit": 1, "retry_after_seconds": 3, "status_code": 429,
    }
