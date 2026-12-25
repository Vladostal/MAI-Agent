"""Guarded HTTP calls shared by Telegram and future external integrations."""

import httpx

from app.events import Reason
from app.service_limits import Service, ServiceUnavailable, service_guards


def _http_failure(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code in {401, 403, 429}
    return isinstance(exc, (httpx.RequestError, ValueError))


async def guarded_request(service: Service, send, *, decode):
    """Execute and decode one HTTP request within the service's shared budget.

    `send` is a zero-argument async callable. `decode` validates/decodes the
    response synchronously. Invalid responses count as service failures.
    """
    try:
        with service_guards[service].call(_http_failure):
            response = await send()
            response.raise_for_status()
            return decode(response)
    except (httpx.HTTPError, ValueError):
        # HTTP exceptions can contain the complete URL, including a bot token.
        raise ServiceUnavailable(service, Reason.SERVICE_UNAVAILABLE) from None


def json_object(response: httpx.Response) -> dict:
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


async def request_json(service: Service, client: httpx.AsyncClient, method: str, url: str,
                       **kwargs) -> dict:
    """Use for EPGU/CRM clients once their actual API contracts are available."""
    return await guarded_request(
        service, lambda: client.request(method, url, **kwargs), decode=json_object
    )
