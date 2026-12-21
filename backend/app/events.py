"""Shared structured security and capacity events for the team."""

import json
import logging
from datetime import UTC, datetime
from enum import StrEnum


class Event(StrEnum):
    REJECTED = "request_rejected"
    CANCELLED = "request_cancelled"
    SERVICE_FAILURE = "service_failure"
    CIRCUIT_OPENED = "circuit_opened"
    CIRCUIT_RECOVERED = "circuit_recovered"
    DEGRADED = "service_degraded"
    SECURITY_BOUNDARY = "security_boundary"


class Reason(StrEnum):
    MCP_ACCESS_DENIED = "mcp_access_denied"
    MCP_SQL_TIMEOUT = "mcp_sql_timeout"
    DATABASE_ACCESS_DENIED = "database_access_denied"
    HERMES_ENV_FILTERED = "hermes_env_filtered"
    SERVICE_UNAVAILABLE = "service_unavailable"
    CIRCUIT_OPEN = "circuit_open"
    OUTBOUND_RATE_LIMIT = "outbound_rate_limit"
    OUTBOUND_CONCURRENCY_LIMIT = "outbound_concurrency_limit"
    SESSION_BUSY = "session_busy"
    SESSION_RATE_LIMIT = "session_rate_limit"
    MESSAGE_RATE_LIMIT = "message_rate_limit"
    QUEUE_FULL = "queue_full"
    QUEUE_TIMEOUT = "queue_timeout"
    APPLICATION_QUOTA = "application_quota"
    INPUT_LIMIT = "input_limit"
    TOKEN_BUDGET = "token_budget"
    STEP_LIMIT = "step_limit"
    REPEATED_TOOL_CALL = "repeated_tool_call"
    MODEL_TIMEOUT = "model_timeout"
    MODEL_UNAVAILABLE = "model_unavailable"
    INVALID_IMAGE = "invalid_image"
    IMAGE_SIZE_LIMIT = "image_size_limit"
    IMAGE_QUOTA = "image_quota"
    OVERLOAD = "overload"
    SERVICE_RECOVERED = "service_recovered"


logger = logging.getLogger("app.events")


def emit_event(
    event: Event,
    reason: Reason,
    *,
    service: str | None = None,
    limit: int | None = None,
    count: int | None = None,
    retry_after_seconds: int | None = None,
    status_code: int | None = None,
) -> None:
    """Write one JSON event using only fixed codes and numeric metadata.

    Service names must be constant identifiers. Never pass credentials,
    request content, SQL, URLs or personal identifiers as event fields.
    """
    record = {
        "timestamp": datetime.now(UTC).isoformat(),
        "event": event.value,
        "reason": reason.value,
        "service": service,
        "limit": limit,
        "count": count,
        "retry_after_seconds": retry_after_seconds,
        "status_code": status_code,
    }
    logger.log(
        logging.INFO if event in {Event.CIRCUIT_RECOVERED, Event.SECURITY_BOUNDARY} else logging.WARNING,
        json.dumps({key: value for key, value in record.items() if value is not None}),
    )
