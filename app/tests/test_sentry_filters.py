"""Tests for dropping HTTP 402 events before they reach Sentry."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace

import asyncio

import httpx
import pytest

from utils import sentry_filters
from utils.sentry_filters import (
    drop_http_402_event,
    drop_lifespan_shutdown_event,
    event_is_http_402,
    event_is_lifespan_shutdown_cancel,
    mark_lifespan_started,
)


@pytest.fixture
def lifespan_started() -> Iterator[None]:
    mark_lifespan_started()
    try:
        yield
    finally:
        mark_lifespan_started(started=False)


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://saas.example/usages")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


def test_detects_httpx_402() -> None:
    exc = _http_status_error(402)
    assert event_is_http_402({}, {"exc_info": (type(exc), exc, None)}) is True


def test_ignores_httpx_500() -> None:
    exc = _http_status_error(500)
    assert event_is_http_402({}, {"exc_info": (type(exc), exc, None)}) is False


def test_detects_wrapped_402_cause() -> None:
    cause = _http_status_error(402)
    wrapped = RuntimeError("Failed to meter")
    wrapped.__cause__ = cause
    assert event_is_http_402({}, {"exc_info": (type(wrapped), wrapped, None)}) is True


def test_detects_log_record_exc_info() -> None:
    exc = _http_status_error(402)
    record = SimpleNamespace(exc_info=(type(exc), exc, None))
    assert event_is_http_402({}, {"log_record": record}) is True


def test_detects_event_payload_payment_required() -> None:
    event = {
        "exception": {
            "values": [
                {
                    "type": "HTTPStatusError",
                    "value": "Client error '402 Payment Required'",
                }
            ]
        }
    }
    assert event_is_http_402(event, None) is True


def test_drop_processor_returns_none_for_402() -> None:
    exc = _http_status_error(402)
    assert (
        drop_http_402_event({"ok": True}, {"exc_info": (type(exc), exc, None)}) is None
    )


def test_drop_processor_keeps_other_events() -> None:
    event = {"ok": True}
    assert drop_http_402_event(event, {}) is event


def test_before_send_runs_the_402_filter() -> None:
    exc = _http_status_error(402)
    hint = {"exc_info": (type(exc), exc, None)}
    assert sentry_filters.before_send({"message": "metering"}, hint) is None
    kept = sentry_filters.before_send({"message": "real"}, {})
    assert kept is not None
    assert kept["message"] == "real"


def test_status_code_reads_exception_attribute() -> None:
    from utils.sentry_filters import _status_code

    assert _status_code(None) is None
    assert _status_code(SimpleNamespace(status_code="402")) is None
    assert _status_code(SimpleNamespace(status_code=402)) == 402


def test_exception_from_hint_ignores_empty_and_non_exc() -> None:
    from utils.sentry_filters import _exception_from_hint

    assert _exception_from_hint(None) is None
    assert _exception_from_hint({"exc_info": ("x",)}) is None
    assert _exception_from_hint({"log_record": SimpleNamespace(exc_info=None)}) is None


def test_detects_non_dict_exception_values_and_httpstatus_text() -> None:
    event = {
        "exception": {
            "values": [
                "skip-me",
                {"type": "HTTPStatusError", "value": "402 from upstream"},
            ]
        }
    }
    assert event_is_http_402(event, None) is True


_LIFESPAN_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/usr/local/lib/python3.13/site-packages/starlette/routing.py", line 655, in lifespan\n'
    "    await receive()\n"
    "asyncio.exceptions.CancelledError\n"
)


def test_drops_lifespan_cancelled_error_logged_on_shutdown(
    lifespan_started: None,
) -> None:
    event = {"message": _LIFESPAN_TRACEBACK}
    assert event_is_lifespan_shutdown_cancel(event, {}) is True
    assert drop_lifespan_shutdown_event(event, {}) is None


def test_keeps_lifespan_cancel_during_startup() -> None:
    """A deploy stopping a container stuck in startup is a real failure."""
    mark_lifespan_started(started=False)
    event = {"message": _LIFESPAN_TRACEBACK}
    assert event_is_lifespan_shutdown_cancel(event, {}) is False
    assert drop_lifespan_shutdown_event(event, {}) is event
    assert sentry_filters.before_send(event, {}) is event


def test_drops_lifespan_cancel_from_logentry_and_exception_frames(
    lifespan_started: None,
) -> None:
    logentry_event = {"logentry": {"formatted": _LIFESPAN_TRACEBACK}}
    assert event_is_lifespan_shutdown_cancel(logentry_event, {}) is True
    frames_event = {
        "exception": {
            "values": [
                {
                    "type": "CancelledError",
                    "value": "",
                    "stacktrace": {"frames": [{"function": "lifespan"}]},
                }
            ]
        }
    }
    assert event_is_lifespan_shutdown_cancel(frames_event, {}) is True


def test_keeps_cancelled_error_outside_lifespan(lifespan_started: None) -> None:
    """A request cancelled mid-flight is not shutdown noise."""
    exc = asyncio.CancelledError()
    event = {"message": "Traceback ...\n  in handle_message\nCancelledError"}
    hint = {"exc_info": (type(exc), exc, None)}
    assert event_is_lifespan_shutdown_cancel(event, hint) is False
    assert drop_lifespan_shutdown_event(event, hint) is event


def test_keeps_real_errors_that_mention_lifespan(lifespan_started: None) -> None:
    event = {"message": "RuntimeError: lifespan startup failed: no database"}
    assert event_is_lifespan_shutdown_cancel(event, {}) is False
    assert drop_lifespan_shutdown_event(event, {}) is event


def test_expected_outcome_names_match_real_classes() -> None:
    """Renaming an exception must not silently re-open its alerts."""
    from starlette.requests import ClientDisconnect

    from apps.ai.clients import InsufficientCreditsError
    from utils.sentry_filters import EXPECTED_OUTCOME_EXCEPTIONS

    assert {InsufficientCreditsError.__name__, ClientDisconnect.__name__} == (
        EXPECTED_OUTCOME_EXCEPTIONS
    )


def test_user_outcomes_are_dropped_but_real_errors_are_kept() -> None:
    from apps.ai.clients import InsufficientCreditsError
    from utils.sentry_filters import before_send

    def hint(exc: BaseException) -> dict:
        return {"exc_info": (type(exc), exc, None)}

    assert before_send({}, hint(InsufficientCreditsError("no coins"))) is None
    assert before_send({"level": "error"}, hint(TimeoutError("redis"))) is not None


def test_real_fault_raised_while_handling_a_user_outcome_is_kept() -> None:
    """A chained cause/context that is a user outcome must not hide the fault."""
    from utils.sentry_filters import event_is_expected_user_outcome

    event = {
        "exception": {
            "values": [{"type": "InsufficientCreditsError"}, {"type": "ConnectionError"}]
        }
    }
    assert not event_is_expected_user_outcome(event, None)


def _logged(line: str) -> dict:
    return {"logger": "app", "logentry": {"message": "x %s", "formatted": line}}


def test_log_lines_that_differ_only_in_an_id_are_one_issue() -> None:
    lines = [
        "Realtime session failed session=9aa1578bd7004a1d reason=error_400",
        "Realtime session failed session=0bb1578bd7004a1e reason=error_400",
        "Realtime session failed session=0bb1578bd7004a1e reason=error_503",
        "Empty result for 01a2cc09-6dc1-7550-b1a4-5109bce68d9a",
        "Empty result for 01a2cc09-6dc1-7550-b1a4-5109bce68d9b",
    ]
    prints = [sentry_filters.before_send(_logged(line), {})["fingerprint"] for line in lines]
    assert prints[0] == prints[1] != prints[2]
    assert prints[3] == prints[4]


def test_grouping_leaves_other_events_alone() -> None:
    assert "fingerprint" not in sentry_filters.before_send(_logged("Mongo is down"), {})
    crash = {**_logged("task 9aa1578bd7004a1d"), "exception": {"values": []}}
    crash["exception"]["values"].append({"type": "KeyError", "value": "x"})
    assert "fingerprint" not in sentry_filters.before_send(crash, {})
