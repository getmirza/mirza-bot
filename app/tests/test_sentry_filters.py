"""Tests for dropping HTTP 402 events before they reach Sentry."""

from __future__ import annotations

from types import SimpleNamespace

import asyncio

import httpx

from utils.sentry_filters import (
    drop_http_402_event,
    drop_lifespan_shutdown_event,
    event_is_http_402,
    event_is_lifespan_shutdown_cancel,
    install_http_402_filter,
)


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


def test_install_is_noop_without_active_sentry(monkeypatch: object) -> None:
    import utils.sentry_filters as sentry_filters

    class _Inactive:
        def is_active(self) -> bool:
            return False

    sentry_filters._INSTALLED = False
    monkeypatch.setattr("sentry_sdk.get_client", lambda: _Inactive())
    assert install_http_402_filter() is False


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


def test_install_returns_true_when_already_installed() -> None:
    import utils.sentry_filters as sentry_filters

    sentry_filters._INSTALLED = True
    try:
        assert install_http_402_filter() is True
    finally:
        sentry_filters._INSTALLED = False


def test_install_returns_false_when_sentry_missing(monkeypatch: object) -> None:
    import builtins

    import utils.sentry_filters as sentry_filters

    sentry_filters._INSTALLED = False
    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "sentry_sdk":
            raise ImportError
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    assert install_http_402_filter() is False


def test_install_attaches_processor_when_sentry_active(monkeypatch: object) -> None:
    import utils.sentry_filters as sentry_filters

    class _Active:
        def is_active(self) -> bool:
            return True

    added: list[object] = []

    class _Scope:
        def add_event_processor(self, processor: object) -> None:
            added.append(processor)

    sentry_filters._INSTALLED = False
    monkeypatch.setattr("sentry_sdk.get_client", lambda: _Active())
    monkeypatch.setattr("sentry_sdk.get_global_scope", lambda: _Scope())
    try:
        assert install_http_402_filter() is True
        assert added == [
            sentry_filters.scrub_sensitive_request_data,
            sentry_filters.drop_http_402_event,
            sentry_filters.drop_lifespan_shutdown_event,
        ]
    finally:
        sentry_filters._INSTALLED = False


_LIFESPAN_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/usr/local/lib/python3.13/site-packages/starlette/routing.py", line 655, in lifespan\n'
    "    await receive()\n"
    "asyncio.exceptions.CancelledError\n"
)


def test_drops_lifespan_cancelled_error_logged_on_shutdown() -> None:
    event = {"message": _LIFESPAN_TRACEBACK}
    assert event_is_lifespan_shutdown_cancel(event, {}) is True
    assert drop_lifespan_shutdown_event(event, {}) is None


def test_drops_lifespan_cancel_from_logentry_and_exception_frames() -> None:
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


def test_keeps_cancelled_error_outside_lifespan() -> None:
    """A request cancelled mid-flight is not shutdown noise."""
    exc = asyncio.CancelledError()
    event = {"message": "Traceback ...\n  in handle_message\nCancelledError"}
    hint = {"exc_info": (type(exc), exc, None)}
    assert event_is_lifespan_shutdown_cancel(event, hint) is False
    assert drop_lifespan_shutdown_event(event, hint) is event


def test_keeps_real_errors_that_mention_lifespan() -> None:
    event = {"message": "RuntimeError: lifespan startup failed: no database"}
    assert event_is_lifespan_shutdown_cancel(event, {}) is False
    assert drop_lifespan_shutdown_event(event, {}) is event
