"""Unit tests for Kurigram gateway normalization and renderer."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram.enums import ChatAction
from pyrogram.errors import MessageNotModified

from apps.bots.common.keyboards import (
    InlineButton,
    InlineKeyboard,
    ReplyButton,
    ReplyKeyboard,
)
from apps.bots.telegram.gateway import KurigramEventRenderer, KurigramGateway
from apps.bots.telegram.normalizer import (
    kurigram_chat_type,
    normalize_kurigram_callback,
    normalize_kurigram_message,
)
from apps.bots.telegram.renderer import _kurigram_markup


def _empty_media() -> dict[str, None]:
    return {
        "document": None,
        "photo": None,
        "voice": None,
        "audio": None,
        "video": None,
        "video_note": None,
        "sticker": None,
        "contact": None,
        "caption": None,
    }


class TestKurigramMarkup:
    def test_inline_keyboard_markup(self) -> None:
        keyboard = InlineKeyboard(
            rows=[[InlineButton("Go", callback_data="action:go")]]
        )
        markup = _kurigram_markup(keyboard)
        assert markup is not None
        assert len(markup.inline_keyboard) == 1

    def test_reply_keyboard_contact_button(self) -> None:
        keyboard = ReplyKeyboard(
            rows=[[ReplyButton("Share", request_contact=True)]],
            one_time=True,
        )
        markup = _kurigram_markup(keyboard)
        assert markup is not None


class TestKurigramNormalizer:
    def test_normalize_bot_account_sender(self) -> None:
        bot_sender = SimpleNamespace(id=88, is_bot=True, username="other_bot")
        message = SimpleNamespace(
            id=11,
            text="hello",
            sender=bot_sender,
            from_user=bot_sender,
            chat=SimpleNamespace(id=100, type=SimpleNamespace(name="PRIVATE")),
            reply_to_message=None,
            **_empty_media(),
        )

        normalized = normalize_kurigram_message(message, "mirza")

        assert normalized.sender is not None
        assert normalized.sender.id == 88
        assert normalized.sender.is_bot is True

    def test_normalize_message_text(self) -> None:
        sender = SimpleNamespace(
            id=5,
            is_bot=False,
            username="u",
            first_name="A",
            last_name="B",
        )
        chat = SimpleNamespace(id=100, type=SimpleNamespace(name="SUPERGROUP"))
        message = SimpleNamespace(
            id=11,
            text="hello",
            sender=sender,
            from_user=sender,
            chat=chat,
            reply_to_message=None,
            **_empty_media(),
        )

        normalized = normalize_kurigram_message(message, "bot")
        assert normalized.text == "hello"
        assert normalized.chat_id == 100
        assert normalized.message_id == 11
        assert normalized.chat_type == "supergroup"
        assert normalized.sender is not None
        assert normalized.sender.id == 5

    def test_normalize_voice_copies_duration(self) -> None:
        sender = SimpleNamespace(
            id=5,
            is_bot=False,
            username="u",
            first_name="A",
            last_name="B",
        )
        chat = SimpleNamespace(id=100, type=SimpleNamespace(name="PRIVATE"))
        voice = SimpleNamespace(
            file_id="voice-1", file_size=12, duration=321, mime_type="audio/ogg"
        )
        message = SimpleNamespace(
            id=11,
            text=None,
            sender=sender,
            from_user=sender,
            chat=chat,
            reply_to_message=None,
            **{**_empty_media(), "voice": voice},
        )

        normalized = normalize_kurigram_message(message, "bot")
        assert normalized.content_type == "voice"
        assert normalized.file is not None
        assert normalized.file.metadata["audio_duration_seconds"] == pytest.approx(321)

    def test_normalize_basic_group_chat_type(self) -> None:
        chat = SimpleNamespace(
            id=200, title="Friends", type=SimpleNamespace(name="GROUP")
        )
        assert kurigram_chat_type(chat) == "group"

    def test_normalize_callback_data(self) -> None:
        message = SimpleNamespace(
            id=22,
            text="result text",
            chat=SimpleNamespace(id=100),
            **_empty_media(),
        )
        callback = SimpleNamespace(
            id="cb1",
            data="settings:lang:fa",
            from_user=SimpleNamespace(id=5),
            message=message,
        )

        normalized = normalize_kurigram_callback(callback, "bot")
        assert normalized.data == "settings:lang:fa"
        assert normalized.message_text == "result text"
        assert normalized.chat_id == 100


class TestKurigramEventRenderer:
    @pytest.mark.asyncio
    async def test_send_contact_request_shows_share_contact_button(self) -> None:
        client = AsyncMock()
        renderer = KurigramEventRenderer(client, "bot")

        await renderer.send_contact_request(100, "Use the keyboard below")

        client.send_message.assert_awaited_once()
        keyboard = client.send_message.await_args.kwargs["reply_markup"]
        assert keyboard.keyboard[0][0].request_contact is True

    @pytest.mark.asyncio
    async def test_send_text_with_reply_keyboard(self) -> None:
        client = AsyncMock()
        client.send_message = AsyncMock(return_value=MagicMock(id=1))
        renderer = KurigramEventRenderer(client, "bot")
        keyboard = ReplyKeyboard(rows=[[ReplyButton("Help")]])

        await renderer.send_text(100, "hi", reply_keyboard=keyboard)

        client.send_message.assert_awaited_once()
        assert client.send_message.await_args.kwargs["reply_markup"] is not None

    @pytest.mark.asyncio
    async def test_send_inline_text(self) -> None:
        client = AsyncMock()
        client.send_message = AsyncMock(return_value=MagicMock(id=2))
        renderer = KurigramEventRenderer(client, "bot")
        keyboard = InlineKeyboard(rows=[[InlineButton("Pay", callback_data="buy:1")]])

        await renderer.send_inline_text(100, "products", keyboard, reply_to=9)

        client.send_message.assert_awaited_once()
        kwargs = client.send_message.await_args.kwargs
        assert kwargs["reply_to_message_id"] == 9
        assert kwargs["reply_markup"] is not None

    @pytest.mark.asyncio
    async def test_edit_message(self) -> None:
        client = AsyncMock()
        renderer = KurigramEventRenderer(client, "bot")
        keyboard = InlineKeyboard(rows=[[InlineButton("OK", callback_data="ok")]])

        await renderer.edit_message(100, 5, "done", inline_keyboard=keyboard)

        client.edit_message_text.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_edit_message_ignores_not_modified(self) -> None:
        client = AsyncMock()
        client.edit_message_text = AsyncMock(side_effect=MessageNotModified())
        renderer = KurigramEventRenderer(client, "bot")

        await renderer.edit_message(100, 5, "same text")

    @pytest.mark.asyncio
    async def test_send_typing(self) -> None:
        client = AsyncMock()
        renderer = KurigramEventRenderer(client, "bot")

        await renderer.send_typing(100)

        client.send_chat_action.assert_awaited_once_with(100, ChatAction.TYPING)

    @pytest.mark.asyncio
    async def test_answer_callback_with_raw_event(self) -> None:
        client = AsyncMock()
        renderer = KurigramEventRenderer(client, "bot")
        raw = AsyncMock()
        await renderer.answer_callback("cb", "ok", raw_event=raw)
        raw.answer.assert_awaited_once_with("ok")


class TestKurigramGateway:
    def test_gateway_construct(self) -> None:
        gateway = KurigramGateway("bot", 1, "hash", "token")
        assert gateway.bot_name == "bot"

    def test_runtime_context_wraps_renderer_for_message_audit(self) -> None:
        gateway = KurigramGateway("bot", 1, "hash", "token")
        gateway._client = AsyncMock()
        ctx = gateway._runtime_context()
        assert getattr(ctx.renderer, "_message_log_wrapped", False) is True
