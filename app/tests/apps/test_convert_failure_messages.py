"""
A failed Word/PDF conversion tells the user what failed, with a reference.

MIRZA-BOT-H: six Word taps all failed with file_processing_error, which tells
the user to send another file although their file was fine (the converted
DOCX was simply not readable yet). The user now sees the failed step and the
last 8 hex digits of the trace ID, and the log line carries the same ref.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common.callbacks.convert import handle_convert_callback
from apps.bots.common.events import (
    CallbackEvent,
    PlatformCapabilities,
    Sender,
    callback_action_name,
)
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.telegram.gateway import KurigramGateway
from utils.clients.toolkit import MediaContentUnavailableError, ToolkitRequestError
from utils.i18n import text
from utils.tracing import trace_ref, trace_scope

TRACE_ID = "01a159b7-08f8-7211-bbe7-a1683990c908"
REF = "3990c908"
_LOGGERS = ("apps.bots.common.callbacks.convert", "apps.bots.telegram.gateway")


@pytest.fixture(autouse=True)
def _enabled_loggers() -> Iterator[None]:
    """Re-enable our loggers: dictConfig disabled those created before it ran."""
    previous = {name: logging.getLogger(name).disabled for name in _LOGGERS}
    for name in _LOGGERS:
        logging.getLogger(name).disabled = False
    yield
    for name, disabled in previous.items():
        logging.getLogger(name).disabled = disabled


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="bot",
        platform="bale",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _event(data: str) -> CallbackEvent:
    return CallbackEvent(
        platform="bale",
        callback_id="cb",
        chat_id=2029068767,
        message_id=1776,
        data=data,
        sender=Sender(id=9),
    )


async def _press(
    data: str,
    *,
    convert_error: BaseException | None = None,
    send_error: BaseException | None = None,
) -> AsyncMock:
    renderer = AsyncMock()
    if send_error is not None:
        renderer.send_document = AsyncMock(side_effect=send_error)
    convert = AsyncMock(return_value=b"converted", side_effect=convert_error)
    with (
        trace_scope(TRACE_ID),
        patch(
            "apps.bots.common.callbacks.convert._result_metadata",
            AsyncMock(return_value={"artifact_id": "a1"}),
        ),
        patch(
            "apps.bots.common.callbacks.convert._get_source_markdown",
            AsyncMock(return_value=("# md", "a1")),
        ),
        patch("utils.clients.toolkit.convert_markdown_to_format", convert),
    ):
        assert await handle_convert_callback(
            data, _event(data), _ctx(renderer), "fa", "u1"
        )
    return renderer


def _sent_text(renderer: AsyncMock) -> str:
    renderer.send_text.assert_awaited_once()
    return renderer.send_text.await_args.args[1]


@pytest.mark.asyncio
async def test_unreadable_converted_file_says_download_failed_with_ref(caplog) -> None:
    with caplog.at_level(logging.INFO):
        renderer = await _press(
            "convert:docx",
            convert_error=MediaContentUnavailableError("f1", 404, 5),
        )

    message = _sent_text(renderer)
    assert message == text(
        "messages.convert_failed_download", locale="fa", format="Word", ref=REF
    )
    assert message != text("messages.file_processing_error", locale="fa")
    assert REF in message
    renderer.send_document.assert_not_awaited()
    record = next(r for r in caplog.records if "convert_failed" in r.getMessage())
    assert record.levelno == logging.ERROR
    assert f"label=docx stage=download ref={REF}" in record.getMessage()
    assert "MediaContentUnavailableError" in record.getMessage()


@pytest.mark.asyncio
async def test_toolkit_rejection_says_service_failed() -> None:
    renderer = await _press(
        "convert:pdf",
        convert_error=ToolkitRequestError(
            "convert", 503, "artifact_content_unavailable"
        ),
    )

    assert _sent_text(renderer) == text(
        "messages.convert_failed_service", locale="fa", format="PDF", ref=REF
    )


@pytest.mark.asyncio
async def test_toolkit_unreachable_says_service_failed() -> None:
    renderer = await _press("convert:docx", convert_error=httpx.ConnectError("down"))

    assert _sent_text(renderer) == text(
        "messages.convert_failed_service", locale="fa", format="Word", ref=REF
    )


@pytest.mark.asyncio
async def test_unexpected_conversion_error_still_gets_a_ref() -> None:
    renderer = await _press("convert:pdf", convert_error=RuntimeError("boom"))

    assert _sent_text(renderer) == text(
        "messages.convert_failed_unknown", locale="fa", format="PDF", ref=REF
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "label"), [("convert:docx", "Word"), ("convert:pdf", "PDF")]
)
async def test_messenger_send_failure_is_reported_as_such(
    data: str, label: str
) -> None:
    renderer = await _press(data, send_error=RuntimeError("Bale 502"))

    renderer.send_document.assert_awaited_once()
    assert _sent_text(renderer) == text(
        "messages.convert_failed_send", locale="fa", format=label, ref=REF
    )


@pytest.mark.asyncio
async def test_successful_conversion_sends_no_error() -> None:
    renderer = await _press("convert:docx")

    renderer.send_document.assert_awaited_once()
    renderer.send_text.assert_not_awaited()


def test_english_copy_exists_for_every_stage() -> None:
    for stage in ("service", "download", "send", "unknown"):
        message = text(
            f"messages.convert_failed_{stage}", locale="en", format="Word", ref=REF
        )
        assert REF in message
        assert "Word" in message


# --- trace reference ----------------------------------------------------------


def test_trace_ref_is_last_eight_hex_digits() -> None:
    assert trace_ref(TRACE_ID) == REF
    assert trace_ref("0123") == "0123"
    with trace_scope(TRACE_ID):
        assert trace_ref() == REF


# --- callback action names ----------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("action:raw_transcript", "action:raw_transcript"),
        ("convert:menu:document", "convert:menu"),
        ("blog:approve:Zx8-q1_token", "blog:approve"),
        # token_urlsafe can come out all lowercase: still never logged.
        ("blog:approve:abcdefghijkl", "blog:approve"),
        ("team:switch:menu", "team:switch"),
        ("buy:01a159b7-08f8", "buy"),
        ("note:open:01a159b7-08f8", "note:open"),
        ("settings:model:codex/gpt-6.1-sol", "settings:model"),
        (b"convert:docx", "convert:docx"),
        ("", "-"),
        (None, "-"),
        ("1234", "-"),
    ],
)
def test_callback_action_name_drops_ids_and_tokens(data: object, expected: str) -> None:
    assert callback_action_name(data) == expected


@pytest.mark.asyncio
async def test_kurigram_callback_log_names_the_action(caplog) -> None:
    gateway = KurigramGateway("mirzabenevisbot", 1, "hash", "token")
    gateway._client = MagicMock()
    gateway.on_callback(AsyncMock())
    callback = SimpleNamespace(
        id="cb",
        data="action:raw_transcript",
        from_user=SimpleNamespace(id=9, is_bot=False),
        message=SimpleNamespace(id=8751, chat=SimpleNamespace(id=284582551)),
    )

    with (
        patch(
            "apps.bots.telegram.gateway.normalize_kurigram_callback",
            return_value=_event("action:raw_transcript"),
        ),
        caplog.at_level(logging.INFO),
    ):
        await gateway._dispatch_callback(MagicMock(), callback)

    assert (
        "Kurigram callback received bot=mirzabenevisbot chat_id=284582551 "
        "message_id=8751 action=action:raw_transcript"
    ) in caplog.text
