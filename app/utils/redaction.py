"""
Remove credentials from log lines and error-tracking payloads.

Two kinds of secret reach logs and Sentry through URLs:

* messenger bot tokens: ``https://tapi.bale.ai/bot<id>:<secret>/getUpdates``
  and ``/file/bot<id>:<secret>/...`` (also the bare ``<id>:<secret>`` value
  in stack-frame variables);
* presigned S3 URLs: ``?AWSAccessKeyId=...&Signature=...`` or the SigV4
  ``X-Amz-Credential`` / ``X-Amz-Signature`` / ``X-Amz-Security-Token``
  parameters, valid for an hour, in a full URL or in a bare query string
  (the ``http.query`` field of Sentry's HTTP breadcrumbs).

Only the secret part is replaced, so the bot id, host, path and object key
stay readable for debugging.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

from fastapi_mongo_base.logging.formatters import JsonFormatter

REDACTED = "<redacted>"

# ``<bot id>:<secret>``; Telegram and Bale secrets are 35 url-safe characters.
_BOT_TOKEN = re.compile(r"(?<![0-9])([0-9]{5,}):[A-Za-z0-9_-]{30,}")
# A credential parameter anywhere in a query: after ``?``/``&`` in a full URL
# or first in a bare query string (Sentry's httpx/stdlib breadcrumbs keep the
# query apart, in ``data["http.query"]``). It must not be the tail of a longer
# name (``x_signature=``); ``X-Amz-Signature`` matches as its own alternative.
_PRESIGNED_PARAM = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])((?:AWSAccessKeyId|Signature|X-Amz-Credential"
    r"|X-Amz-Signature|X-Amz-Security-Token)=)[^&#\s'\"<>\\]+"
)
_MAX_DEPTH = 32

# Loggers whose lines carry request URLs (with the token or the signature).
# uvicorn.error has its own handler and formatter, so it is filtered here too
# ("Exception in ASGI application" tracebacks embed HTTP error URLs).
URL_LOGGERS = ("httpx", "httpcore", "TeleBot", "aiohttp.client", "uvicorn.error")
_TRACEBACK_FORMATTER = logging.Formatter()


def redact_secrets(text: str) -> str:
    """Return ``text`` with bot-token secrets and presigned URL credentials replaced."""
    if ":" not in text and "=" not in text:
        return text
    text = _BOT_TOKEN.sub(rf"\1:{REDACTED}", text)
    return _PRESIGNED_PARAM.sub(rf"\1{REDACTED}", text)


def redact_value(value: object, _depth: int = 0) -> object:
    """Redact every string in nested dicts, lists (in place) and tuples (copied)."""
    if isinstance(value, str):
        return redact_secrets(value)
    if _depth >= _MAX_DEPTH:
        return value
    if isinstance(value, dict):
        for key, item in value.items():
            value[key] = redact_value(item, _depth + 1)
        return value
    if isinstance(value, list):
        value[:] = [redact_value(item, _depth + 1) for item in value]
        return value
    if isinstance(value, tuple):
        return tuple(redact_value(item, _depth + 1) for item in value)
    return value


def _redact_arg(arg: object) -> object:
    if arg is None or isinstance(arg, (bool, int, float)):
        return arg
    text = arg if isinstance(arg, str) else str(arg)
    redacted = redact_secrets(text)
    return arg if redacted == text else redacted


class SecretRedactingFilter(logging.Filter):
    """
    Redact secrets in a record's message and arguments before any handler.

    Attached to the loggers that print request URLs (httpx, telebot), it runs
    before the console/file handlers and before Sentry turns the record into a
    breadcrumb. The message template is kept when only an argument changes, so
    error grouping is unaffected. A traceback is pre-rendered redacted into
    ``exc_text``, which standard formatters print instead of re-formatting.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite ``record`` in place; never drops it."""
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if isinstance(record.args, Mapping):
            record.args = {key: _redact_arg(val) for key, val in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(arg) for arg in record.args)
        if record.exc_info and not record.exc_text:
            record.exc_text = _TRACEBACK_FORMATTER.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        return True


class RedactingJsonFormatter(JsonFormatter):
    """Structured JSON lines with secrets removed (message and traceback)."""

    def format(self, record: logging.LogRecord) -> str:
        """Format, then redact the whole line."""
        return redact_secrets(super().format(record))


class RedactingTextFormatter(logging.Formatter):
    """Plain-text lines with secrets removed (message and traceback)."""

    def format(self, record: logging.LogRecord) -> str:
        """Format, then redact the whole line."""
        return redact_secrets(super().format(record))


def install_url_logger_redaction(names: tuple[str, ...] = URL_LOGGERS) -> None:
    """Attach ``SecretRedactingFilter`` to the URL-printing loggers (idempotent)."""
    for name in names:
        log = logging.getLogger(name)
        if not any(isinstance(f, SecretRedactingFilter) for f in log.filters):
            log.addFilter(SecretRedactingFilter())
