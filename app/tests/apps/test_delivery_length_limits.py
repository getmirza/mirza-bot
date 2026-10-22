"""
Every text send stays under the messenger limit (MIRZA-BOT-7).

The raw-transcript button used to send the whole stored transcript as one
HTML message: anything over 4096 characters failed with MESSAGE_TOO_LONG and
the user got nothing. These tests pin the escaped chunked delivery and the
renderer-level guard that splits (or refuses) any text over the limit.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import ParseMode
from pyrogram.errors import MediaCaptionTooLong, MessageTooLong

from apps.bots.bale.renderer import BaleEventRenderer
from apps.bots.common import delivery
from apps.bots.common.callbacks.chat import handle_action_callback
from apps.bots.common.events import CallbackEvent, PlatformCapabilities, Sender
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.text_limits import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    MessageTooLongError,
    html_visible_text,
    split_for_limit,
    utf16_len,
)
from apps.bots.telegram.renderer import KurigramEventRenderer
from utils.clients.toolkit import ToolkitRequestError

# 10,000+ characters of Persian with markup-like text that must reach the
# user literally, never be interpreted as HTML.
TRANSCRIPT = ("سلام <b>دنیا</b> & این یک متن آزمایشی است.\n" * 260).strip()
KEYBOARD = InlineKeyboard(rows=[[InlineButton("ok", callback_data="ok")]])
_LOGGERS = (
    "apps.bots.telegram.renderer",
    "apps.bots.bale.renderer",
    "apps.bots.common.delivery",
)


@pytest.fixture(autouse=True)
def _enabled_loggers() -> Iterator[None]:
    """Re-enable our loggers: dictConfig disabled those created before it ran."""
    previous = {name: logging.getLogger(name).disabled for name in _LOGGERS}
    for name in _LOGGERS:
        logging.getLogger(name).disabled = False
    yield
    for name, disabled in previous.items():
        logging.getLogger(name).disabled = disabled


# --- text_limits ------------------------------------------------------------


def test_utf16_len_counts_astral_characters_twice() -> None:
    assert utf16_len("abc") == 3
    assert utf16_len("سلام") == 4
    assert utf16_len("😀😀") == 4
    assert len("😀😀") == 2


def test_html_visible_text_strips_tags_and_unescapes() -> None:
    assert html_visible_text("<b>a</b> &lt;b&gt; &amp;") == "a <b> &"


def test_split_for_limit_keeps_every_chunk_under_limit_and_loses_nothing() -> None:
    value = ("word " * 30 + "\n") * 40
    chunks = split_for_limit(value, 500)
    assert len(chunks) > 1
    assert all(utf16_len(chunk) <= 500 for chunk in chunks)
    assert "".join(chunks) == value
    # Paragraph boundaries are preferred over cutting words.
    assert all(chunk.endswith("\n") for chunk in chunks[:-1])


def test_split_for_limit_never_splits_an_astral_character() -> None:
    value = "😀" * 10
    chunks = split_for_limit(value, 5)
    assert all(utf16_len(chunk) <= 5 for chunk in chunks)
    assert "".join(chunks) == value


def test_split_for_limit_hard_cuts_text_without_spaces_and_drops_blank_parts() -> None:
    assert split_for_limit("x" * 10, 4) == ["xxxx", "xxxx", "xx"]
    assert split_for_limit("   ", 2) == []
    assert split_for_limit("", 10) == []


def test_message_too_long_error_names_the_send() -> None:
    error = MessageTooLongError(
        platform="telegram", kind="edit", length=5000, limit=4096
    )
    assert "telegram edit text is 5000" in str(error)
    assert (error.length, error.limit) == (5000, 4096)


# --- raw transcript callback --------------------------------------------------


class RecordingRenderer:
    platform = "telegram"

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def send_text(self, chat_id, text_value, reply_to=None, reply_keyboard=None):
        self.texts.append(text_value)
        return SimpleNamespace(id=100 + len(self.texts))

    async def send_inline_text(
        self, chat_id, text_value, inline_keyboard, reply_to=None
    ):
        return await self.send_text(chat_id, text_value, reply_to=reply_to)

    async def delete_message(self, chat_id, message_id) -> None:
        pass


def _ctx(renderer: object) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _raw_transcript_event() -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        callback_id="cb",
        chat_id=284582551,
        message_id=8751,
        data="action:raw_transcript",
        sender=Sender(id=9),
    )


async def _press_raw_transcript(renderer: object, content: str) -> None:
    bot_user = SimpleNamespace(preferred_language="fa")
    with (
        patch(
            "apps.bots.common.callbacks.chat.require_verified_callback",
            AsyncMock(return_value=("usso-1", bot_user)),
        ),
        patch(
            "apps.bots.common.callbacks.chat.get_content",
            AsyncMock(return_value=content),
        ),
    ):
        handled = await handle_action_callback(
            "action:raw_transcript",
            _raw_transcript_event(),
            _ctx(renderer),
            "fa",
            "usso-1",
        )
    assert handled is True


@pytest.mark.asyncio
async def test_raw_transcript_is_sent_escaped_in_parts_under_the_limit() -> None:
    assert len(TRANSCRIPT) > 10_000
    renderer = RecordingRenderer()

    await _press_raw_transcript(renderer, TRANSCRIPT)

    assert len(renderer.texts) > 1
    for body in renderer.texts:
        assert utf16_len(html_visible_text(body)) <= TEXT_LIMIT
        assert "<b>" not in body
    assert "&lt;b&gt;" in renderer.texts[0]
    assert "".join(html.unescape(body) for body in renderer.texts) == TRANSCRIPT


@pytest.mark.asyncio
async def test_raw_transcript_without_content_says_so() -> None:
    renderer = RecordingRenderer()

    await _press_raw_transcript(renderer, "")

    assert len(renderer.texts) == 1
    assert "<b>" not in renderer.texts[0]


def _telegram_like_client() -> tuple[AsyncMock, list[SimpleNamespace]]:
    """Fake Kurigram client that rejects text over 4096 like Telegram does."""
    sent: list[SimpleNamespace] = []

    async def send_message(chat_id, text_value, parse_mode=None, **kwargs):
        visible = (
            html_visible_text(text_value)
            if parse_mode == ParseMode.HTML
            else text_value
        )
        if utf16_len(visible) > TEXT_LIMIT:
            raise MessageTooLong()
        sent.append(SimpleNamespace(text=text_value, parse_mode=parse_mode, **kwargs))
        return SimpleNamespace(id=len(sent))

    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=send_message)
    return client, sent


@pytest.mark.asyncio
async def test_raw_transcript_reaches_telegram_in_full() -> None:
    client, sent = _telegram_like_client()

    await _press_raw_transcript(KurigramEventRenderer(client, "bot"), TRANSCRIPT)

    assert len(sent) > 1
    visible = "".join(html_visible_text(item.text) for item in sent)
    assert visible == TRANSCRIPT


# --- Telegram renderer guard ------------------------------------------------


@pytest.mark.asyncio
async def test_telegram_send_text_over_limit_is_split_as_plain_text(caplog) -> None:
    client, sent = _telegram_like_client()
    renderer = KurigramEventRenderer(client, "bot")
    long_html = "<b>" + ("ب" * 5000) + "</b>"

    with caplog.at_level(logging.WARNING):
        result = await renderer.send_inline_text(1, long_html, KEYBOARD, reply_to=7)

    assert len(sent) == 2
    assert all(item.parse_mode == ParseMode.DISABLED for item in sent)
    assert all(utf16_len(item.text) <= TEXT_LIMIT for item in sent)
    assert "".join(item.text for item in sent) == "ب" * 5000
    assert sent[0].reply_markup is None
    assert sent[1].reply_markup is not None
    assert sent[0].reply_to_message_id == 7
    assert result.id == 2
    assert "telegram.message_split reason=over_limit" in caplog.text


@pytest.mark.asyncio
async def test_telegram_counts_emoji_as_two_units() -> None:
    client, sent = _telegram_like_client()
    renderer = KurigramEventRenderer(client, "bot")

    # 3000 code points, 6000 UTF-16 units: a len() check would let it through.
    await renderer.send_text(1, "😀" * 3000)

    assert len(sent) == 2


@pytest.mark.asyncio
async def test_telegram_message_too_long_from_api_falls_back_to_chunks(caplog) -> None:
    calls: list[dict] = []

    async def send_message(chat_id, text_value, **kwargs):
        calls.append({"text": text_value, **kwargs})
        if kwargs.get("parse_mode") == ParseMode.HTML:
            raise MessageTooLong()
        return SimpleNamespace(id=len(calls))

    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=send_message)
    renderer = KurigramEventRenderer(client, "bot")

    with caplog.at_level(logging.WARNING):
        result = await renderer.send_text(1, "<i>short</i>")

    assert result.id == 2
    assert calls[1]["text"] == "short"
    assert calls[1]["parse_mode"] == ParseMode.DISABLED
    assert "reason=rejected" in caplog.text


@pytest.mark.asyncio
async def test_telegram_unparsable_html_over_limit_is_split_raw() -> None:
    calls: list[dict] = []

    async def send_message(chat_id, text_value, **kwargs):
        calls.append({"text": text_value, **kwargs})
        if kwargs.get("parse_mode") == ParseMode.HTML:
            raise ValueError("Can't parse entities")
        return SimpleNamespace(id=len(calls))

    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=send_message)
    renderer = KurigramEventRenderer(client, "bot")
    # Visible length is under the limit only if the stray "<...>" is a tag.
    raw = "<" + "x" * 4000 + ">" + "y" * 200

    await renderer.send_text(1, raw)

    plain = [call for call in calls if call.get("parse_mode") == ParseMode.DISABLED]
    assert len(plain) == 2
    assert "".join(call["text"] for call in plain) == raw


@pytest.mark.asyncio
async def test_telegram_unparsable_short_html_keeps_plain_resend() -> None:
    client = AsyncMock()
    client.send_message = AsyncMock(
        side_effect=[ValueError("can't parse entities"), SimpleNamespace(id=3)]
    )
    renderer = KurigramEventRenderer(client, "bot")

    result = await renderer.send_text(1, "a <b")

    assert result.id == 3
    assert "parse_mode" not in client.send_message.await_args.kwargs


@pytest.mark.asyncio
async def test_telegram_other_send_errors_still_raise() -> None:
    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=RuntimeError("FLOOD_WAIT"))
    renderer = KurigramEventRenderer(client, "bot")

    with pytest.raises(RuntimeError, match="FLOOD_WAIT"):
        await renderer.send_text(1, "hi")


@pytest.mark.asyncio
async def test_telegram_edit_over_limit_is_refused_with_a_typed_error() -> None:
    client = AsyncMock()
    renderer = KurigramEventRenderer(client, "bot")

    with pytest.raises(MessageTooLongError) as excinfo:
        await renderer.edit_message(1, 2, "ک" * 5000)

    assert excinfo.value.kind == "edit"
    assert excinfo.value.length == 5000
    client.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_long_caption_follows_the_document(caplog) -> None:
    client = AsyncMock()
    client.send_document = AsyncMock(return_value=SimpleNamespace(id=41))
    client.send_message = AsyncMock(return_value=SimpleNamespace(id=42))
    renderer = KurigramEventRenderer(client, "bot")
    caption = "ت" * (CAPTION_LIMIT + 1)

    with caplog.at_level(logging.WARNING):
        sent = await renderer.send_document(
            1, b"d", "a.md", caption=caption, reply_to=5
        )

    assert sent.id == 41
    doc_kwargs = client.send_document.await_args.kwargs
    assert doc_kwargs["caption"] == ""
    assert doc_kwargs["parse_mode"] is None
    assert doc_kwargs["reply_to_message_id"] == 5
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[1] == caption
    assert client.send_message.await_args.kwargs["reply_to_message_id"] == 41
    assert "telegram.caption_split" in caplog.text


@pytest.mark.asyncio
async def test_telegram_caption_rejected_by_api_is_resent_after_the_file() -> None:
    client = AsyncMock()
    client.send_document = AsyncMock(
        side_effect=[MediaCaptionTooLong(), SimpleNamespace(id=50)]
    )
    client.send_message = AsyncMock(return_value=SimpleNamespace(id=51))
    renderer = KurigramEventRenderer(client, "bot")

    sent = await renderer.send_document(1, b"d", "a.md", caption="<b>c</b>")

    assert sent.id == 50
    assert client.send_document.await_count == 2
    assert client.send_document.await_args.kwargs["caption"] == ""
    assert client.send_message.await_args.args[1] == "<b>c</b>"


@pytest.mark.asyncio
async def test_telegram_short_caption_is_sent_as_html() -> None:
    client = AsyncMock()
    client.send_document = AsyncMock(return_value=SimpleNamespace(id=60))
    renderer = KurigramEventRenderer(client, "bot")

    await renderer.send_document(
        1, b"d", "a.md", caption="📄 فایل", inline_keyboard=KEYBOARD
    )

    kwargs = client.send_document.await_args.kwargs
    assert kwargs["caption"] == "📄 فایل"
    assert kwargs["parse_mode"] == ParseMode.HTML
    assert kwargs["reply_markup"] is not None
    assert "reply_to_message_id" not in kwargs
    client.send_message.assert_not_awaited()


# --- Bale renderer guard ----------------------------------------------------


def _bale_bot() -> AsyncMock:
    bot = AsyncMock()
    counter = iter(range(1, 100))
    bot.send_message = AsyncMock(
        side_effect=lambda *a, **k: SimpleNamespace(message_id=next(counter))
    )
    bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=90))
    return bot


@pytest.mark.asyncio
async def test_bale_send_text_over_limit_is_split_with_keyboard_last(caplog) -> None:
    bot = _bale_bot()
    renderer = BaleEventRenderer(bot)
    long_text = ("خط " * 300 + "\n") * 8

    with caplog.at_level(logging.WARNING):
        await renderer.send_inline_text(1, long_text, KEYBOARD, reply_to=3)

    calls = bot.send_message.await_args_list
    assert len(calls) > 1
    assert all(utf16_len(call.args[1]) <= TEXT_LIMIT for call in calls)
    assert all(call.kwargs["reply_markup"] is None for call in calls[:-1])
    assert calls[-1].kwargs["reply_markup"] is not None
    assert "bale.message_split" in caplog.text


@pytest.mark.asyncio
async def test_bale_short_text_is_one_message() -> None:
    bot = _bale_bot()

    await BaleEventRenderer(bot).send_text(1, "<b>hi</b>", reply_to=2)

    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[1] == "*hi*"


@pytest.mark.asyncio
async def test_bale_edit_over_limit_sends_new_messages_instead_of_cutting() -> None:
    bot = _bale_bot()
    renderer = BaleEventRenderer(bot)

    await renderer.edit_message(1, 2, "م" * 5000)

    bot.edit_message_text.assert_not_awaited()
    sent = "".join(call.args[1] for call in bot.send_message.await_args_list)
    assert sent == "م" * 5000


@pytest.mark.asyncio
async def test_bale_failed_edit_resends_the_full_text() -> None:
    bot = _bale_bot()
    bot.edit_message_text = AsyncMock(side_effect=RuntimeError("no edit"))
    renderer = BaleEventRenderer(bot)

    await renderer.edit_message(1, 2, "done", inline_keyboard=KEYBOARD)

    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[1] == "done"
    assert bot.send_message.await_args.kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_bale_long_caption_follows_the_document() -> None:
    bot = _bale_bot()
    renderer = BaleEventRenderer(bot)
    caption = "ف" * (CAPTION_LIMIT + 5)

    sent = await renderer.send_document(1, b"d", "a.md", caption=caption)

    assert sent.message_id == 90
    assert bot.send_document.await_args.kwargs["caption"] == ""
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[1] == caption
    assert bot.send_message.await_args.kwargs["reply_to_message_id"] == 90


# --- deliver_result length checks -------------------------------------------


@pytest.mark.asyncio
async def test_deliver_result_measures_utf16_not_code_points() -> None:
    renderer = MagicMock()
    renderer.platform = "other"
    renderer.send_text = AsyncMock(return_value=SimpleNamespace(id=1))
    renderer.send_document = AsyncMock(return_value=SimpleNamespace(id=2))
    renderer.delete_message = AsyncMock()
    result = "😀" * 3000  # 3000 code points, 6000 UTF-16 units

    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://media/x", "uid")),
    ):
        outcome = await delivery.deliver_result(
            renderer,
            chat_id=1,
            message_id=2,
            result=result,
            content_type="chat",
            user_id="u1",
            include_actions=False,
        )

    renderer.send_text.assert_not_awaited()
    renderer.send_document.assert_awaited_once()
    assert outcome.message_id == 2


@pytest.mark.asyncio
async def test_docx_first_fallback_is_a_warning_with_the_cause(caplog) -> None:
    with (
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx",
            AsyncMock(
                side_effect=ToolkitRequestError("convert", 500, "internal_error")
            ),
        ),
        patch(
            "apps.bots.common.delivery.deliver_result",
            AsyncMock(return_value=delivery.DeliveryOutcome(message_id=9)),
        ) as fallback,
        caplog.at_level(logging.WARNING, logger="apps.bots.common.delivery"),
    ):
        outcome = await delivery.deliver_docx_first_result(
            MagicMock(),
            chat_id=1,
            message_id=2,
            result="# long",
            content_type="voice",
        )

    assert outcome.message_id == 9
    fallback.assert_awaited_once()
    records = [r for r in caplog.records if r.name == "apps.bots.common.delivery"]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert "cause=ToolkitRequestError" in records[0].getMessage()
    assert "status=500 error_code=internal_error" in records[0].getMessage()
