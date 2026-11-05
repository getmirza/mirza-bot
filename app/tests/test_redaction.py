"""Bot tokens and presigned URL credentials never reach Loki or GlitchTip."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from utils.redaction import (
    REDACTED,
    RedactingJsonFormatter,
    RedactingTextFormatter,
    SecretRedactingFilter,
    install_url_logger_redaction,
    redact_secrets,
    redact_value,
)

# Fake values with the real shapes (Bale: 10-digit id, 35-char secret).
BOT_ID = "2124395980"
SECRET = "Os9fakeTokenAbcdefghijklmnopqrstuv1"
TOKEN = f"{BOT_ID}:{SECRET}"
SIGNATURE = "Zm9vYmFyYmF6cXV4c2lnbmF0dXJl%2Bx%3D"
ACCESS_KEY = "AKIAFAKEACCESSKEY01"
GETUPDATES = f"https://tapi.bale.ai/bot{TOKEN}/getUpdates"
FILE_URL = f"https://tapi.bale.ai/file/bot{TOKEN}/documents/file_42.docx"
PRESIGNED = (
    "https://rfs.uln.me/test/media/760ff5b7/789ebce1?"
    f"AWSAccessKeyId={ACCESS_KEY}&Signature={SIGNATURE}&Expires=1792510130"
)
SIGV4 = (
    "https://rfs.uln.me/test/media/a/b?X-Amz-Algorithm=AWS4-HMAC-SHA256"
    f"&X-Amz-Credential={ACCESS_KEY}%2F20261020%2Fus-east-1%2Fs3%2Faws4_request"
    "&X-Amz-Date=20261020T122623Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=host"
    f"&X-Amz-Signature={SIGNATURE}"
)


def _assert_clean(text: str) -> None:
    assert SECRET not in text
    assert SIGNATURE not in text
    assert ACCESS_KEY not in text


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        (GETUPDATES, f"https://tapi.bale.ai/bot{BOT_ID}:{REDACTED}/getUpdates"),
        (FILE_URL, f"/file/bot{BOT_ID}:{REDACTED}/documents/file_42.docx"),
        (f"token='{TOKEN}'", f"token='{BOT_ID}:{REDACTED}'"),
        (PRESIGNED, "/test/media/760ff5b7/789ebce1?AWSAccessKeyId=<redacted>"),
        (PRESIGNED, "&Expires=1792510130"),
        (SIGV4, "X-Amz-Credential=<redacted>&X-Amz-Date=20261020T122623Z"),
    ],
)
def test_redacts_secret_and_keeps_debuggable_parts(raw: str, kept: str) -> None:
    redacted = redact_secrets(raw)
    _assert_clean(redacted)
    assert kept in redacted


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            f"AWSAccessKeyId={ACCESS_KEY}&Signature={SIGNATURE}&Expires=1792510130",
            "AWSAccessKeyId=<redacted>&Signature=<redacted>&Expires=1792510130",
        ),
        (
            f"Signature={SIGNATURE}&AWSAccessKeyId={ACCESS_KEY}&Expires=1792510130",
            "Signature=<redacted>&AWSAccessKeyId=<redacted>&Expires=1792510130",
        ),
        (
            f"X-Amz-Signature={SIGNATURE}&X-Amz-Credential={ACCESS_KEY}%2F20261020",
            "X-Amz-Signature=<redacted>&X-Amz-Credential=<redacted>",
        ),
    ],
)
def test_redacts_a_bare_query_string(query: str, expected: str) -> None:
    """Sentry's HTTP breadcrumbs store the query apart, as ``http.query``."""
    assert redact_secrets(query) == expected


@pytest.mark.parametrize(
    "text",
    [
        "2026-10-20 12:26:23,599 GET https://getmirza.ir/api/media/v1/f/abc 200",
        "trace 01a15441-6b25-7298-9090-43a7133b0d26 chat_id=284582551",
        "http://ai-toolkit:8000/api/ai/v1/openai/v1/chat/completions?x=1",
        "webhook x_signature=abc123&resignature=def456&my-signature=ghi789",
    ],
)
def test_leaves_ordinary_text_alone(text: str) -> None:
    assert redact_secrets(text) == text


def test_redact_value_walks_nested_event_parts() -> None:
    event = {
        "breadcrumbs": {
            "values": [
                {"category": "httplib", "data": {"url": GETUPDATES}},
                {"category": "httpx", "message": f"HTTP Request: GET {PRESIGNED}"},
            ]
        },
        "exception": {"values": [{"value": f"Client error for url '{SIGV4}'"}]},
        "frames": [{"vars": {"token": repr(TOKEN), "pair": (FILE_URL, 1)}}],
    }
    redacted = redact_value(event)
    assert redacted is event
    _assert_clean(json.dumps(event))
    assert event["frames"][0]["vars"]["pair"][1] == 1


def _record(
    msg: str, *args: object, exc: BaseException | None = None
) -> logging.LogRecord:
    exc_info = (type(exc), exc, exc.__traceback__) if exc else None
    return logging.LogRecord("httpx", logging.INFO, __file__, 1, msg, args, exc_info)


def test_filter_redacts_args_and_keeps_the_template() -> None:
    record = _record(
        'HTTP Request: %s %s "%s %d %s"',
        "GET",
        httpx.URL(FILE_URL),
        "HTTP/1.1",
        200,
        "OK",
    )
    assert SecretRedactingFilter().filter(record) is True
    assert record.msg == 'HTTP Request: %s %s "%s %d %s"'
    message = record.getMessage()
    _assert_clean(message)
    assert message.endswith('"HTTP/1.1 200 OK"')


def test_filter_redacts_message_and_mapping_args() -> None:
    record = _record(f"GET {GETUPDATES}")
    SecretRedactingFilter().filter(record)
    _assert_clean(record.getMessage())
    mapped = logging.LogRecord(
        "TeleBot", logging.ERROR, __file__, 1, "url=%(url)s", None, None
    )
    mapped.args = {"url": PRESIGNED}
    SecretRedactingFilter().filter(mapped)
    _assert_clean(mapped.getMessage())


def _http_error() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", PRESIGNED)
    response = httpx.Response(404, request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError  # pragma: no cover


@pytest.mark.parametrize(
    "formatter",
    [RedactingJsonFormatter(), RedactingTextFormatter("{message}", style="{")],
)
def test_formatters_redact_tracebacks_of_url_errors(
    formatter: logging.Formatter,
) -> None:
    """The 2026-10-20 'DOCX generation failed' line carried a presigned URL."""
    exc = _http_error()
    record = logging.LogRecord(
        "apps.bots.common.callbacks.convert",
        logging.ERROR,
        __file__,
        1,
        "DOCX generation failed for %s",
        (GETUPDATES,),
        (type(exc), exc, exc.__traceback__),
    )
    line = formatter.format(record)
    assert "DOCX generation failed" in line
    assert "rfs.uln.me/test/media/760ff5b7/789ebce1" in line
    _assert_clean(line)


def test_filter_redacts_tracebacks_for_plain_formatters() -> None:
    """uvicorn.error prints 'Exception in ASGI application' with its own formatter."""
    exc = _http_error()
    record = logging.LogRecord(
        "uvicorn.error",
        logging.ERROR,
        __file__,
        1,
        "Exception in ASGI application\n",
        None,
        (type(exc), exc, exc.__traceback__),
    )
    SecretRedactingFilter().filter(record)
    line = logging.Formatter("%(levelname)s %(message)s").format(record)
    assert "HTTPStatusError" in line
    _assert_clean(line)


def test_install_attaches_one_filter_per_url_logger() -> None:
    install_url_logger_redaction(("httpx", "TeleBot"))
    install_url_logger_redaction(("httpx", "TeleBot"))
    for name in ("httpx", "TeleBot"):
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, SecretRedactingFilter) for f in filters) == 1


def test_server_log_config_uses_redacting_formatters() -> None:
    from server.config import Settings

    json_config = Settings.get_log_config(log_format="json")
    assert json_config["formatters"]["standard"]["()"] is RedactingJsonFormatter
    text_config = Settings.get_log_config(log_format="text")
    assert (
        text_config["formatters"]["standard"]["class"]
        == "utils.redaction.RedactingTextFormatter"
    )


def test_httpx_log_line_reaches_handlers_redacted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """End to end through the real httpx logger with the filter installed."""
    install_url_logger_redaction()
    log = logging.getLogger("httpx")
    log.disabled = False
    with caplog.at_level(logging.INFO, logger="httpx"):
        log.info("HTTP Request: %s %s", "POST", httpx.URL(GETUPDATES))
    assert caplog.records
    _assert_clean(caplog.text)
    assert f"bot{BOT_ID}:{REDACTED}/getUpdates" in caplog.text
