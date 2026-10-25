"""Tests for docx extraction and Bale adapter modules."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.bale.markup import to_inline_markup, to_reply_markup
from apps.bots.bale.normalizer import normalize_bale_callback, normalize_bale_message
from apps.bots.bale.renderer import BaleEventRenderer
from apps.bots.common.keyboards import (
    InlineButton,
    InlineKeyboard,
    ReplyButton,
    ReplyKeyboard,
)


def test_bale_markup_converters() -> None:
    reply = to_reply_markup(ReplyKeyboard(rows=[[ReplyButton("Help")]], one_time=True))
    assert reply is not None
    inline = to_inline_markup(
        InlineKeyboard(rows=[[InlineButton("View", url="https://example.com")]])
    )
    assert inline is not None


def test_normalize_bale_document_message() -> None:
    event = normalize_bale_message(
        {
            "message_id": 3,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 1, "first_name": "Ali"},
            "document": {
                "file_id": "doc-1",
                "file_name": "notes.docx",
                "mime_type": (
                    "application/vnd.openxmlformats-officedocument"
                    ".wordprocessingml.document"
                ),
            },
        },
        "bale_bot",
    )
    assert event.platform == "bale"
    assert event.file is not None
    assert event.file.file_name == "notes.docx"
    assert event.content_type == "document"


def test_normalize_bale_bot_account_sender() -> None:
    event = normalize_bale_message(
        {
            "message_id": 7,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 88, "is_bot": True, "username": "other_bot"},
            "text": "hello",
        },
        "bale_bot",
    )

    assert event.sender is not None
    assert event.sender.id == 88
    assert event.sender.is_bot is True


def test_normalize_bale_audio_uses_unicode_title_and_mime_extension() -> None:
    event = normalize_bale_message(
        {
            "message_id": 4,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 1},
            "audio": {
                "file_id": "audio-1",
                "title": "دیدار با آقامرتضی سرهنگی - ۴ مهر ۴۰۴",
                "mime_type": "audio/aac",
            },
        },
        "bale_bot",
    )

    assert event.file is not None
    assert event.file.file_name == "دیدار با آقامرتضی سرهنگی - ۴ مهر ۴۰۴.aac"
    assert event.content_type == "audio"


def test_normalize_bale_voice_copies_duration() -> None:
    event = normalize_bale_message(
        {
            "message_id": 6,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 1},
            "voice": {
                "file_id": "voice-1",
                "duration": 305,
                "mime_type": "audio/ogg",
            },
        },
        "bale_bot",
    )

    assert event.content_type == "voice"
    assert event.file is not None
    assert event.file.metadata["audio_duration_seconds"] == 305


def test_normalize_bale_voice_duration_milliseconds() -> None:
    """Bale sometimes sends voice.duration in ms; normalize to seconds."""
    event = normalize_bale_message(
        {
            "message_id": 7,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 1},
            "voice": {
                "file_id": "voice-ms",
                "duration": 99654,
                "mime_type": "audio/ogg",
            },
        },
        "bale_bot",
    )

    assert event.file is not None
    assert event.file.metadata["audio_duration_seconds"] == pytest.approx(99.654)


def test_normalize_bale_aac_document_routes_to_audio() -> None:
    event = normalize_bale_message(
        {
            "message_id": 5,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 1},
            "document": {
                "file_id": "audio-2",
                "file_name": "دیدار.aac",
            },
        },
        "bale_bot",
    )

    assert event.content_type == "audio"


def test_bale_audio_media_dict_preserves_title() -> None:
    from apps.bots.runtime.poller import _media_dict

    media = SimpleNamespace(
        file_id="audio-3",
        file_size=123,
        title="دیدار با آقامرتضی سرهنگی",
    )

    entry = _media_dict(media, "audio")

    assert entry["title"] == "دیدار با آقامرتضی سرهنگی"


def test_normalize_bale_contact() -> None:
    from apps.bots.bale.normalizer import normalize_bale_contact

    event, phone, user_id = normalize_bale_contact(
        {
            "message_id": 4,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 1},
            "contact": {"phone_number": "+989121234567", "user_id": 1},
        },
        "bale_bot",
    )
    assert phone == "+989121234567"
    assert user_id == 1
    assert event.platform == "bale"


def test_normalize_bale_contact_missing_user_id_does_not_invent_sender() -> None:
    from apps.bots.bale.normalizer import normalize_bale_contact

    _event, phone, user_id = normalize_bale_contact(
        {
            "message_id": 5,
            "chat": {"id": 10, "type": "private"},
            "from": {"id": 99},
            "contact": {"phone_number": "+989121111111"},
        },
        "bale_bot",
    )
    assert phone == "+989121111111"
    assert user_id == 0


def test_normalize_bale_callback() -> None:
    event = normalize_bale_callback(
        {
            "id": "cb1",
            "data": "action:summarize",
            "message": {
                "message_id": 2,
                "chat": {"id": 10},
                "text": "result body",
            },
        },
        "bale_bot",
    )
    assert event.data == "action:summarize"
    assert event.message_text == "result body"


def test_normalize_bale_callback_carries_document_file_ref() -> None:
    """
    A callback on a file-delivered result carries the document's file_id.

    Needed so get_content() can re-download it directly when the cache is
    unavailable/expired -- Bale's Bot API has no way to fetch an arbitrary
    past message by id.
    """
    event = normalize_bale_callback(
        {
            "id": "cb2",
            "data": "action:summarize",
            "message": {
                "message_id": 3,
                "chat": {"id": 10},
                "caption": "📄 نتیجه پردازش",
                "document": {
                    "file_id": "file-abc",
                    "file_name": "result.md",
                    "mime_type": "text/markdown",
                    "file_size": 1234,
                },
            },
        },
        "bale_bot",
    )
    assert event.file is not None
    assert event.file.file_id == "file-abc"
    assert event.file.file_name == "result.md"


@pytest.mark.asyncio
async def test_process_bale_poll_updates() -> None:
    from apps.bots.runtime import bale_inbox
    from apps.bots.runtime.poller import _dispatch, _inbox_items

    bot = MagicMock()
    bot.me = "bale_bot"
    update = MagicMock()
    update.message = MagicMock(
        message_id=1,
        text="hi",
        chat=MagicMock(id=2, type="private"),
        from_user=MagicMock(id=3),
        caption=None,
        contact=None,
        voice=None,
        audio=None,
        video=None,
        document=None,
        sticker=None,
        animation=None,
        photo=None,
        reply_to_message=None,
        date=0,
    )
    update.callback_query = None
    update.update_id = 1
    with patch(
        "apps.bots.bale.handler.handle_bale_update",
        AsyncMock(),
    ) as handle_mock:
        await bale_inbox.accept(bot.me, _inbox_items([update]))
        _dispatch(await bale_inbox.claim_ready(bot.me))
        for _ in range(5):
            await asyncio.sleep(0)
    handle_mock.assert_awaited_once()


def test_bot_return_url_bale() -> None:
    from apps.bots.common.events import PlatformCapabilities
    from apps.bots.common.handler_context import BotRuntimeContext, bot_return_url

    ctx = BotRuntimeContext(
        bot_name="bot",
        platform="bale",
        renderer=MagicMock(),
        capabilities=PlatformCapabilities(),
        bot_username="mybale",
    )
    assert bot_return_url(ctx) == "https://ble.ir/mybale"


@pytest.mark.asyncio
async def test_bale_renderer_edit_and_download() -> None:
    bot = AsyncMock()
    bot.edit_message_text = AsyncMock()
    renderer = BaleEventRenderer(bot)

    from apps.bots.common.events import FileRef, MessageEvent

    await renderer.edit_message(1, 2, "done")
    bot.edit_message_text.assert_awaited_once()

    event = MessageEvent(
        platform="bale",
        file=FileRef(file_id="f1", file_name="a.docx"),
    )
    with patch.object(
        renderer, "_download_bale_file", AsyncMock(return_value=b"bytes")
    ):
        result = await renderer.download_attached_file(event)
    assert result == (b"bytes", "a.docx")


@pytest.mark.asyncio
async def test_bale_edit_message_keyboard_only_uses_reply_markup() -> None:
    """
    A keyboard-only edit (text=None) must not try to refetch the message.

    Bale's Bot API has no get_message -- the Convert submenu (and Back)
    call edit_message(text=None, ...) to swap only the keyboard; this must
    go through editMessageReplyMarkup, not attempt (and fail) to refetch
    and resend the current text.
    """
    bot = AsyncMock()
    bot.edit_message_reply_markup = AsyncMock()
    renderer = BaleEventRenderer(bot)

    keyboard = InlineKeyboard(
        rows=[[InlineButton(label="Word", callback_data="convert:docx")]]
    )
    await renderer.edit_message(1, 2, None, inline_keyboard=keyboard)

    bot.edit_message_reply_markup.assert_awaited_once()
    bot.edit_message_text.assert_not_awaited()
    assert not hasattr(bot, "get_message") or not bot.get_message.await_count


@pytest.mark.asyncio
async def test_bale_edit_message_keyboard_only_survives_api_failure() -> None:
    """A failed keyboard-only edit is logged, not raised into the caller."""
    bot = AsyncMock()
    bot.edit_message_reply_markup = AsyncMock(side_effect=RuntimeError("boom"))
    renderer = BaleEventRenderer(bot)

    await renderer.edit_message(1, 2, None, inline_keyboard=None)  # must not raise


@pytest.mark.asyncio
async def test_handle_bale_update_message() -> None:
    from apps.bots.bale.handler import handle_bale_update

    bot = AsyncMock()
    bot.me = "bale_bot"
    with (
        patch("apps.bots.bale.handler._get_bot", return_value=bot),
        patch(
            "apps.bots.bale.handler.handle_message_event",
            AsyncMock(),
        ) as message_mock,
    ):
        await handle_bale_update(
            {
                "message": {
                    "message_id": 1,
                    "text": "hello",
                    "chat": {"id": 10, "type": "private"},
                    "from": {"id": 2},
                }
            },
            "bale_bot",
        )
    message_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_bale_update_callback() -> None:
    from apps.bots.bale.handler import handle_bale_update

    bot = AsyncMock()
    bot.me = "bale_bot"
    with (
        patch("apps.bots.bale.handler._get_bot", return_value=bot),
        patch(
            "apps.bots.bale.handler.handle_callback_event",
            AsyncMock(),
        ) as callback_mock,
    ):
        await handle_bale_update(
            {
                "callback_query": {
                    "id": "cb1",
                    "data": "menu:purchase",
                    "message": {
                        "message_id": 2,
                        "chat": {"id": 10},
                        "text": "products",
                    },
                }
            },
            "bale_bot",
        )
    callback_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_bale_renderer_contact_and_upload() -> None:
    bot = AsyncMock()
    bot.send_message = AsyncMock()
    bot.send_chat_action = AsyncMock()
    renderer = BaleEventRenderer(bot)
    await renderer.send_contact_request(10, "share phone")
    await renderer.send_upload_action(10)
    bot.send_message.assert_awaited_once()
    bot.send_chat_action.assert_awaited_once()


@pytest.mark.asyncio
async def test_bale_renderer_send_text() -> None:
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=7))
    renderer = BaleEventRenderer(bot)
    await renderer.send_text(10, "hello", reply_to=3)
    bot.send_message.assert_awaited_once()
