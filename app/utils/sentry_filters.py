"""
Sentry hygiene: what is reported, from which process, and without secrets.

* Only the server process reports (``python main.py`` / uvicorn), never an
  ad-hoc ``docker exec ... python -c`` probe or a script.
* Every event is scrubbed of bot tokens and presigned URL credentials and is
  tagged with the app trace ID that Loki and the other services use.
* Expected noise is dropped (HTTP 402, a shutdown-time lifespan cancel, a
  transient Bale long-poll connection error, the duplicate message copies of an
  unhandled request error). Everything else is kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import sys
import urllib.parse
from collections.abc import Generator, Sequence
from contextvars import ContextVar
from pathlib import Path

from sentry_sdk.types import Event, Hint

from utils.redaction import redact_value
from utils.tracing import get_trace_id, sanitize_trace_id
from utils.work_scope import APP_TRACE_TAG

_HTTP_402 = 402
_URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+")

# ``python main.py`` (Dockerfile CMD) or a uvicorn/gunicorn/fastapi CLI
# (also run as ``python -m <cli>``).
SERVER_ENTRYPOINTS = frozenset({"main.py", "uvicorn", "gunicorn", "fastapi"})


# ------------------------------------------------------------ process gating


def is_server_process(argv: Sequence[str] | None = None) -> bool:
    """Return True when this process runs the web server (not a probe/script)."""
    args = sys.argv if argv is None else argv
    if not args or not args[0]:
        return False  # interactive interpreter
    entry = Path(args[0])
    if entry.name == "__main__.py":  # ``python -m uvicorn main:app``
        return entry.parent.name in SERVER_ENTRYPOINTS
    return entry.name in SERVER_ENTRYPOINTS


def sentry_dsn_for_process(
    dsn: str | None, argv: Sequence[str] | None = None
) -> str | None:
    """Return ``dsn`` for the server process and None for anything else."""
    return dsn if dsn and is_server_process(argv) else None


# --------------------------------------------------------- secret scrubbing


def _remove_url_query(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        parsed = urllib.parse.urlsplit(match.group(0))
        return urllib.parse.urlunsplit((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            "",
            "",
        ))

    return _URL_PATTERN.sub(replace, value)


def scrub_sensitive_request_data(event: Event, hint: Hint) -> Event:
    """Remove query strings and request bodies before Sentry transport."""
    request = event.get("request")
    if isinstance(request, dict):
        url = request.get("url")
        if isinstance(url, str):
            request["url"] = _remove_url_query(url)
        request.pop("query_string", None)
        request.pop("data", None)
    exception = event.get("exception")
    if isinstance(exception, dict):
        for value in exception.get("values") or []:
            if isinstance(value, dict) and isinstance(value.get("value"), str):
                value["value"] = _remove_url_query(value["value"])
    return event


def scrub_secrets(event: Event, hint: Hint) -> Event:
    """
    Redact bot tokens and presigned URL credentials anywhere in the event.

    Covers message, log entry, exception values, stack-frame variables,
    breadcrumbs (httplib/httpx URLs), request, extra, contexts and spans.
    """
    return redact_value(event)  # type: ignore[return-value]


# ------------------------------------------------------------ trace tagging


def _header_trace_id(event: Event) -> str | None:
    request = event.get("request")
    headers = request.get("headers") if isinstance(request, dict) else None
    if not isinstance(headers, dict):
        return None
    for key, value in headers.items():
        if str(key).lower() == "x-trace-id":
            return sanitize_trace_id(value)
    return None


def tag_app_trace_id(event: Event, hint: Hint) -> Event:
    """
    Tag the event with the app trace ID (``trace_id`` in Loki).

    The active ID wins (it may have been adopted from a task after the unit of
    work started). An HTTP error captured after the trace middleware unwound
    still carries the ID in its ``X-Trace-ID`` request header.
    """
    trace_id = get_trace_id() or _header_trace_id(event)
    if trace_id:
        tags = event.get("tags")
        if not isinstance(tags, dict):
            tags = {}
            event["tags"] = tags
        tags[APP_TRACE_TAG] = trace_id
    return event


# --------------------------------------------------------------- HTTP 402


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


# ------------------------------------------------ expected user outcomes

# A user without credit, or a client that hangs up mid-request, is a normal
# outcome to tell or ignore, not a fault of ours. Matched by class name; the
# guard test checks every name still resolves to a real class.
EXPECTED_OUTCOME_EXCEPTIONS = frozenset({"InsufficientCreditsError", "ClientDisconnect"})


def event_is_expected_user_outcome(event: Event, hint: Hint | None) -> bool:
    """Return True when the event is a normal user outcome, not an error."""
    exc = _exception_from_hint(hint)
    if exc is not None and any(
        cls.__name__ in EXPECTED_OUTCOME_EXCEPTIONS for cls in type(exc).__mro__
    ):
        return True
    exception = event.get("exception") or {}
    values = exception.get("values") if isinstance(exception, dict) else None
    # Only the outermost exception (last value): earlier values are its
    # causes/contexts, and a real fault raised while handling a user outcome
    # must still be reported.
    last = values[-1] if values else None
    return isinstance(last, dict) and last.get("type") in EXPECTED_OUTCOME_EXCEPTIONS


def drop_expected_user_outcome(event: Event, hint: Hint) -> Event | None:
    """Pipeline step: drop normal user outcomes, keep everything else."""
    return None if event_is_expected_user_outcome(event, hint) else event


# ------------------------------------------------- lifespan shutdown cancel

_lifespan_started = False


def mark_lifespan_started(started: bool = True) -> None:
    """Record whether the app finished lifespan startup (set by the lifespan)."""
    global _lifespan_started
    _lifespan_started = started


def _event_text(event: Event) -> str:
    """Join an event's message, log entry, exceptions and frame names."""
    parts: list[str] = []
    message = event.get("message")
    if isinstance(message, str):
        parts.append(message)
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for key in ("message", "formatted"):
            if isinstance(logentry.get(key), str):
                parts.append(logentry[key])
    exception = event.get("exception")
    values = exception.get("values") if isinstance(exception, dict) else None
    for value in values or []:
        if not isinstance(value, dict):
            continue
        parts.append(f"{value.get('type') or ''} {value.get('value') or ''}")
        stacktrace = value.get("stacktrace")
        frames = stacktrace.get("frames") if isinstance(stacktrace, dict) else None
        parts.extend(
            str(frame.get("function") or "")
            for frame in frames or []
            if isinstance(frame, dict)
        )
    return " ".join(parts)


def event_is_lifespan_shutdown_cancel(event: Event, hint: Hint | None) -> bool:
    """
    Detect the CancelledError starlette reports when the app is torn down.

    All must hold: lifespan startup had completed, the error is a
    CancelledError, and it comes from the ASGI lifespan. A cancel during
    startup (e.g. a deploy stopping a container stuck connecting to Mongo) is a
    real failure and is kept, as is a CancelledError in a request handler.
    """
    if not _lifespan_started:
        return False
    cancelled = False
    seen: set[int] = set()
    exc = _exception_from_hint(hint)
    while isinstance(exc, BaseException) and id(exc) not in seen:
        seen.add(id(exc))
        cancelled = cancelled or isinstance(exc, asyncio.CancelledError)
        exc = exc.__cause__ or exc.__context__
    text = _event_text(event)
    cancelled = cancelled or "CancelledError" in text
    return cancelled and "lifespan" in text.lower()


def drop_lifespan_shutdown_event(event: Event, hint: Hint) -> Event | None:
    """Drop the shutdown-time lifespan cancel; keep everything else."""
    if event_is_lifespan_shutdown_cancel(event, hint):
        return None
    return event


# ------------------------------------------------ transient Bale long-polls

TELEBOT_LOGGER = "TeleBot"
TELEBOT_CONNECTION_ERROR = "Aiohttp ClientError"
_in_long_poll: ContextVar[bool] = ContextVar("mirza_bale_long_poll", default=False)


@contextlib.contextmanager
def long_poll_scope() -> Generator[None]:
    """
    Mark a Bale ``getUpdates`` long-poll.

    telebot logs every connection error at ERROR before raising. Inside a
    long-poll that line is dropped from Sentry because the poller reports a
    sustained outage itself. The same line from a send or download is kept.
    """
    token = _in_long_poll.set(True)
    try:
        yield
    finally:
        _in_long_poll.reset(token)


def _logentry_message(event: Event) -> str:
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for key in ("message", "formatted"):
            value = logentry.get(key)
            if isinstance(value, str):
                return value
    message = event.get("message")
    return message if isinstance(message, str) else ""


def drop_transient_poll_error(event: Event, hint: Hint) -> Event | None:
    """Drop telebot's connection-error line emitted during a Bale long-poll."""
    if (
        _in_long_poll.get()
        and event.get("logger") == TELEBOT_LOGGER
        and _logentry_message(event).startswith(TELEBOT_CONNECTION_ERROR)
    ):
        return None
    return event


# ------------------------------- duplicate copies of an unhandled HTTP error

REQUEST_ERROR_LOGGER = "fastapi_mongo_base.errors.handlers"
# general_exception_handler logs the traceback as text and then the URL. The
# unhandled exception itself is captured once, with frames, by the ASGI
# integration; these two message copies would open two more issues.
DUPLICATE_REQUEST_ERROR_TEMPLATES = frozenset({
    "Exception: %s %s",
    "Exception on request: %s",
})


def drop_duplicate_request_error(event: Event, hint: Hint) -> Event | None:
    """Drop the handler's message copies; keep its MongoDB/Redis error lines."""
    if event.get("logger") != REQUEST_ERROR_LOGGER:
        return event
    logentry = event.get("logentry")
    template = logentry.get("message") if isinstance(logentry, dict) else None
    if template in DUPLICATE_REQUEST_ERROR_TEMPLATES:
        return None
    return event


# ---------------------------------------------------------------- grouping

# UUIDs and long hex ids: they differ in every line about the same problem.
_ID = re.compile(
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\b(?=[a-f]*\d)[0-9a-f]{12,}\b",
    re.IGNORECASE,
)


def group_without_ids(event: Event, hint: Hint) -> Event:
    """
    Group a log line by its words, not by the ids in it.

    GlitchTip groups by the finished message, so a session or task id made
    every occurrence a new error and a new message to the owner. Reasons and
    codes stay, so a different failure is still a new error.
    """
    logentry = event.get("logentry")
    if event.get("exception") or not isinstance(logentry, dict):
        return event
    line = logentry.get("formatted") or logentry.get("message")
    if isinstance(line, str) and _ID.search(line):
        event["fingerprint"] = [str(event.get("logger") or ""), _ID.sub("<id>", line)]
    return event


# ------------------------------------------------------------------- hooks

# Run as ``before_send``: after every scope processor, including the ASGI one
# that attaches request data, so nothing is added after scrubbing.
EVENT_PIPELINE = (
    drop_http_402_event,
    drop_expected_user_outcome,
    drop_lifespan_shutdown_event,
    drop_transient_poll_error,
    drop_duplicate_request_error,
    tag_app_trace_id,
    scrub_sensitive_request_data,
    scrub_secrets,
    group_without_ids,
)


def before_send(event: Event, hint: Hint) -> Event | None:
    """Drop noise, tag the app trace ID and scrub secrets (last step before sending)."""
    for step in EVENT_PIPELINE:
        result = step(event, hint)
        if result is None:
            return None
        event = result
    return event


def before_send_transaction(event: Event, hint: Hint) -> Event:
    """Scrub secrets from performance events (span URLs carry bot tokens)."""
    return scrub_secrets(event, hint)


def before_breadcrumb(crumb: dict, hint: Hint | None) -> dict:
    """Scrub secrets from a breadcrumb before it is stored on the scope."""
    return redact_value(crumb)  # type: ignore[return-value]


def init_sentry(argv: Sequence[str] | None = None) -> str | None:
    """
    Initialise Sentry for the server process; return the release, else None.

    Replaces ``fastapi_mongo_base.monitoring.sentry.setup_sentry`` (the bot's
    Settings leaves ``sentry_dsn`` empty so the library skips it): the
    library cannot set ``before_send``/``before_breadcrumb`` and takes the
    release from a hand-edited env value. Must run before the FastAPI app is
    created so its routes are instrumented.
    """
    from fastapi_mongo_base.core.config import project_settings

    dsn = sentry_dsn_for_process(project_settings.sentry_dsn, argv)
    if not dsn:
        return None

    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration

    from utils.version import release_label

    release = release_label()
    sentry_sdk.init(
        dsn=dsn,
        integrations=[
            StarletteIntegration(transaction_style="endpoint"),
            FastApiIntegration(transaction_style="endpoint"),
        ],
        environment=project_settings.sentry_environment or None,
        release=release,
        traces_sample_rate=project_settings.sentry_traces_sample_rate,
        profiles_sample_rate=project_settings.sentry_profiles_sample_rate,
        send_default_pii=bool(project_settings.sentry_send_default_pii),
        debug=bool(project_settings.debug),
        before_send=before_send,
        before_send_transaction=before_send_transaction,
        before_breadcrumb=before_breadcrumb,
    )
    return release
