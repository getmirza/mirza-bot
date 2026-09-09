"""Drop expected HTTP 402 events so Sentry only records real failures."""

from __future__ import annotations

from sentry_sdk.types import Event, Hint

_INSTALLED = False
_HTTP_402 = 402


def _status_code(exc: BaseException | None) -> int | None:
    """Return an HTTP status code attached to an exception, if any."""
    if exc is None:
        return None
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    response = getattr(exc, "response", None)
    response_status = getattr(response, "status_code", None)
    if isinstance(response_status, int):
        return response_status
    return None


def _exception_from_hint(hint: Hint | None) -> BaseException | None:
    """Extract the original exception from a Sentry event hint."""
    if not hint:
        return None
    exc_info = hint.get("exc_info")
    if isinstance(exc_info, tuple) and len(exc_info) >= 2:
        exc = exc_info[1]
        if isinstance(exc, BaseException):
            return exc
    log_record = hint.get("log_record")
    log_exc_info = getattr(log_record, "exc_info", None)
    if isinstance(log_exc_info, tuple) and len(log_exc_info) >= 2:
        exc = log_exc_info[1]
        if isinstance(exc, BaseException):
            return exc
    return None


def event_is_http_402(event: Event, hint: Hint | None) -> bool:
    """Return True when this Sentry event is an HTTP 402 Payment Required."""
    seen: set[int] = set()
    exc = _exception_from_hint(hint)
    while isinstance(exc, BaseException) and id(exc) not in seen:
        seen.add(id(exc))
        if _status_code(exc) == _HTTP_402:
            return True
        exc = exc.__cause__ or exc.__context__
    exception = event.get("exception") or {}
    values = exception.get("values") if isinstance(exception, dict) else None
    for value in values or []:
        if not isinstance(value, dict):
            continue
        text = f"{value.get('type') or ''} {value.get('value') or ''}"
        if "HTTPStatusError" in text and "402" in text:
            return True
        if "Payment Required" in text:
            return True
    return False


def drop_http_402_event(event: Event, hint: Hint) -> Event | None:
    """Sentry event processor: drop HTTP 402, keep everything else."""
    if event_is_http_402(event, hint):
        return None
    return event


def install_http_402_filter() -> bool:
    """Attach the 402 filter to the process-wide Sentry scope if active."""
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        import sentry_sdk
    except ImportError:
        return False
    client = sentry_sdk.get_client()
    if not client.is_active():
        return False
    sentry_sdk.get_global_scope().add_event_processor(drop_http_402_event)
    _INSTALLED = True
    return True
