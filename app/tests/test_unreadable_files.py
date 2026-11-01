"""Programs and archives are refused up front, not sent to page reading."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import files
from utils.i18n import text


def _event(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        file=SimpleNamespace(file_name=name, mime_type="application/octet-stream"),
        chat_id=42,
        message_id=10,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["mirza-qalam-v0.10.4.apk", "photos.ZIP", "setup.exe"])
async def test_unreadable_file_is_refused_without_a_task(name: str) -> None:
    renderer = AsyncMock()
    ctx = SimpleNamespace(renderer=renderer, bot_name="bot")
    with (
        patch.object(files, "_download_attached", AsyncMock()) as download,
        patch.object(files.media_flow, "submit_file_bytes", AsyncMock()) as submit,
    ):
        await files.handle_file_event(
            event=_event(name),
            ctx=ctx,
            user_id="u1",
            locale="fa",
            response_message_id=11,
        )

    download.assert_not_awaited()
    submit.assert_not_awaited()
    renderer.edit_message.assert_awaited_once_with(
        42, 11, text("messages.file_type_unreadable", locale="fa")
    )


@pytest.mark.asyncio
async def test_unreadable_file_without_status_message_gets_a_reply() -> None:
    renderer = AsyncMock()
    ctx = SimpleNamespace(renderer=renderer, bot_name="bot")
    await files.handle_file_event(
        event=_event("a.rar"),
        ctx=ctx,
        user_id="u1",
        locale="en",
        response_message_id=10,
    )
    renderer.send_text.assert_awaited_once_with(
        42, text("messages.file_type_unreadable", locale="en"), reply_to=10
    )


def test_refused_types_never_overlap_readable_documents() -> None:
    from apps.bots.common.document_parsers import SUPPORTED_EXTENSIONS

    assert not files.UNREADABLE_EXTENSIONS & SUPPORTED_EXTENSIONS
    assert "pdf" not in files.UNREADABLE_EXTENSIONS
