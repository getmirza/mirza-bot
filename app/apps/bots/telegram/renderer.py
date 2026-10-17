"""Kurigram outbound renderer for normalized bot handlers."""

from __future__ import annotations

from apps.bots.common.conversation import thread_kwargs

import inspect
import logging
from collections.abc import Callable
from io import BytesIO
from typing import TYPE_CHECKING

from pyrogram.enums import ChatAction, ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputRichMessage,
    InputTextMessageContent,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyParameters,
)

from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.keyboards import InlineKeyboard, ReplyKeyboard
from apps.bots.telegram.download_guard import download_media_with_idle_guard
from server.config import Settings

if TYPE_CHECKING:
    from pyrogram import Client

logger = logging.getLogger(__name__)


def _peer_id(chat_id: int | str) -> int | str:
    """Keep numeric Telegram chat IDs numeric; Pyrogram treats strings as phones."""
    if isinstance(chat_id, str) and chat_id.lstrip("-").isdigit():
        return int(chat_id)
    return chat_id


def _in_memory_bytes(data: object) -> bytes | None:
    """Normalize Kurigram ``download_media(..., in_memory=True)`` to bytes."""
    if data is None:
        return None
    if isinstance(data, bytes):
        return data
    if isinstance(data, BytesIO):
        return data.getvalue()
    if isinstance(data, list):
        parts: list[bytes] = []
        for item in data:
            converted = _in_memory_bytes(item)
            if converted:
                parts.append(converted)
        return b"".join(parts) if parts else None
    read = getattr(data, "read", None)
    if callable(read):
        chunk = read()
        if isinstance(chunk, bytes):
            return chunk
        if isinstance(chunk, str):
            return chunk.encode()
    return None


def _reply_markup(keyboard: ReplyKeyboard) -> ReplyKeyboardMarkup:
    rows: list[list[KeyboardButton | str]] = []
    for row in keyboard.rows:
        buttons: list[KeyboardButton | str] = []
        for item in row:
            if item.request_contact:
                buttons.append(KeyboardButton(item.label, request_contact=True))
            else:
                buttons.append(KeyboardButton(item.label))
        rows.append(buttons)
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        one_time_keyboard=keyboard.one_time,
    )


def _inline_markup(keyboard: InlineKeyboard) -> InlineKeyboardMarkup | None:
    if not keyboard.rows:
        return None
    rows: list[list[InlineKeyboardButton]] = []
    for row in keyboard.rows:
        buttons: list[InlineKeyboardButton] = []
        for item in row:
            if item.url:
                buttons.append(InlineKeyboardButton(item.label, url=item.url))
            else:
                buttons.append(
                    InlineKeyboardButton(item.label, callback_data=item.callback_data)
                )
        if buttons:
            rows.append(buttons)
    return InlineKeyboardMarkup(rows) if rows else None


def _kurigram_markup(
    keyboard: InlineKeyboard | ReplyKeyboard | None,
) -> InlineKeyboardMarkup | ReplyKeyboardMarkup | None:
    if keyboard is None:
        return None
    if isinstance(keyboard, ReplyKeyboard):
        return _reply_markup(keyboard)
    return _inline_markup(keyboard)


class KurigramEventRenderer:
    """Renderer adapter for normalized handlers running on Kurigram."""

    platform = "telegram"

    def __init__(self, client: Client, bot_name: str = "") -> None:
        """Bind the renderer to a Kurigram client."""
        self.client = client
        self.bot_name = bot_name

    async def _send_message_html(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
        reply_markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None,
    ) -> object | None:
        chat_id = _peer_id(chat_id)
        try:
            return await self.client.send_message(
                chat_id,
                text_value,
                parse_mode=ParseMode.HTML,
                reply_to_message_id=int(reply_to) if reply_to else None,
                reply_markup=reply_markup,
                **thread_kwargs(chat_id),
            )
        except Exception as exc:
            if "parse" not in str(exc).lower() and "entities" not in str(exc).lower():
                raise
            logger.warning("HTML parse failed; sending plain text: %s", exc)
            return await self.client.send_message(
                chat_id,
                text_value,
                reply_to_message_id=int(reply_to) if reply_to else None,
                reply_markup=reply_markup,
                **thread_kwargs(chat_id),
            )

    async def send_rich_text(
        self,
        chat_id: int | str,
        markdown: str,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
        *,
        is_rtl: bool = False,
    ) -> object | None:
        """Send Markdown as a Telegram rich message (Bot API 10.1 sendRichMessage).

        Raises on any failure so the caller can fall back to the HTML/file path.
        """
        return await self.client.send_rich_message(
            _peer_id(chat_id),
            InputRichMessage(markdown=markdown, is_rtl=is_rtl or None),
            reply_parameters=(
                ReplyParameters(message_id=int(reply_to)) if reply_to else None
            ),
            reply_markup=(
                _inline_markup(inline_keyboard) if inline_keyboard is not None else None
            ),
            **thread_kwargs(chat_id),
        )

    async def send_text(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
        reply_keyboard: ReplyKeyboard | None = None,
    ) -> object | None:
        """Send a plain text message."""
        return await self._send_message_html(
            chat_id,
            text_value,
            reply_to=reply_to,
            reply_markup=_kurigram_markup(reply_keyboard),
        )

    async def edit_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        text: str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> None:
        """Edit an existing message text and optional keyboard."""
        chat_id = _peer_id(chat_id)
        markup = (
            _inline_markup(inline_keyboard) if inline_keyboard is not None else None
        )
        try:
            if text is not None:
                await self.client.edit_message_text(
                    chat_id,
                    int(message_id),
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            elif markup is not None:
                await self.client.edit_message_reply_markup(
                    chat_id,
                    int(message_id),
                    reply_markup=markup,
                )
            else:
                # Neither text nor markup provided, or clearing markup on existing message
                await self.client.edit_message_reply_markup(
                    chat_id,
                    int(message_id),
                    reply_markup=None,
                )
        except MessageNotModified:
            return
        except Exception as exc:
            if text is None or (
                "parse" not in str(exc).lower() and "entities" not in str(exc).lower()
            ):
                raise
            logger.warning("HTML edit failed; editing as plain text: %s", exc)
            if markup is not None:
                await self.client.edit_message_text(
                    chat_id,
                    int(message_id),
                    text,
                    reply_markup=markup,
                )
            else:
                await self.client.edit_message_text(
                    chat_id,
                    int(message_id),
                    text,
                )

    async def send_typing(self, chat_id: int | str) -> None:
        """Show a typing indicator in the chat."""
        await self.client.send_chat_action(_peer_id(chat_id), ChatAction.TYPING)

    async def send_inline_text(
        self,
        chat_id: int | str,
        text_value: str,
        inline_keyboard: InlineKeyboard,
        reply_to: int | str | None = None,
    ) -> object | None:
        """Send text with an inline keyboard."""
        return await self._send_message_html(
            chat_id,
            text_value,
            reply_to=reply_to,
            reply_markup=_kurigram_markup(inline_keyboard),
        )

    async def send_upload_action(self, chat_id: int | str) -> None:
        """Show an upload-document chat action."""
        await self.client.send_chat_action(
            _peer_id(chat_id), ChatAction.UPLOAD_DOCUMENT
        )

    async def send_contact_request(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
    ) -> None:
        """Ask the user to share a contact."""
        from apps.bots.common.keyboards import contact_request_keyboard

        await self.send_text(
            chat_id,
            text_value,
            reply_to=reply_to,
            reply_keyboard=contact_request_keyboard(),
        )

    async def delete_message(self, chat_id: int | str, message_id: int | str) -> None:
        """Delete a chat message."""
        await self.client.delete_messages(_peer_id(chat_id), int(message_id))

    async def forward_message(
        self,
        from_chat_id: int | str,
        message_id: int | str,
        to_chat_id: int | str,
    ) -> object | None:
        """Forward one user message to another chat (e.g. admin DM)."""
        return await self.client.forward_messages(
            chat_id=_peer_id(to_chat_id),
            from_chat_id=_peer_id(from_chat_id),
            message_ids=int(message_id),
        )

    async def download_document(
        self, chat_id: int | str, message_id: int | str
    ) -> bytes | None:
        """Download document bytes for a message id."""
        message = await self.client.get_messages(_peer_id(chat_id), int(message_id))
        if message is None:
            return None
        if not (
            message.document
            or message.photo
            or message.voice
            or message.audio
            or message.video
            or message.video_note
            or message.sticker
        ):
            return message.text.encode("utf-8") if message.text else None
        data = await self.client.download_media(message, in_memory=True)
        return _in_memory_bytes(data)

    async def send_document(
        self,
        chat_id: int | str,
        file_data: bytes,
        file_name: str,
        caption: str | None = None,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> object | None:
        """Send a document file to the chat."""
        chat_id = _peer_id(chat_id)
        document = BytesIO(file_data)
        caption_text = caption or ""
        parse_mode = ParseMode.HTML if caption else None
        reply_to_id = int(reply_to) if reply_to else None
        markup = _kurigram_markup(inline_keyboard)
        if reply_to_id is not None and markup is not None:
            return await self.client.send_document(
                chat_id,
                document=document,
                file_name=file_name,
                caption=caption_text,
                parse_mode=parse_mode,
                reply_to_message_id=reply_to_id,
                reply_markup=markup,
            )
        if reply_to_id is not None:
            return await self.client.send_document(
                chat_id,
                document=document,
                file_name=file_name,
                caption=caption_text,
                parse_mode=parse_mode,
                reply_to_message_id=reply_to_id,
            )
        if markup is not None:
            return await self.client.send_document(
                chat_id,
                document=document,
                file_name=file_name,
                caption=caption_text,
                parse_mode=parse_mode,
                reply_markup=markup,
            )
        return await self.client.send_document(
            chat_id,
            document=document,
            file_name=file_name,
            caption=caption_text,
            parse_mode=parse_mode,
        )

    async def answer_callback(
        self,
        callback_id: int | str,
        text_value: str = "",
        raw_event: object | None = None,
    ) -> None:
        """Answer a callback query."""
        answer = getattr(raw_event, "answer", None)
        if callable(answer):
            result = answer(text_value or None)
            if inspect.isawaitable(result):
                await result
            return
        logger.debug("Callback answer requested id=%s text=%s", callback_id, text_value)

    async def answer_inline_query(
        self,
        query_id: str,
        text_value: str,
        *,
        raw_event: object | None = None,
    ) -> None:
        """Answer an inline query."""
        del raw_event
        results = [
            InlineQueryResultArticle(
                title="AI",
                input_message_content=InputTextMessageContent(text_value[:4096]),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Open", url=f"https://t.me/{self.bot_name}")]
                ]),
            )
        ]
        await self.client.answer_inline_query(query_id, results, cache_time=10)

    async def download_attached_file(
        self, event: MessageEvent | CallbackEvent
    ) -> tuple[bytes, str] | None:
        """Download the file attached to an inbound message or callback."""
        target: Message | str | None
        if event.file and (event.file.metadata or {}).get("download_by_file_id"):
            # An earlier voice in a group reply chain: it is not part of this
            # update, so fetch it by its Telegram file id.
            target = event.file.file_id
        else:
            target = _attached_message(event)
        if target is None:
            return None

        async def _download(
            progress_callback: Callable[[int, int], None],
        ) -> bytes | None:
            return _in_memory_bytes(
                await self.client.download_media(
                    target,
                    in_memory=True,
                    progress=progress_callback,
                )
            )

        data = await download_media_with_idle_guard(
            _download,
            idle_timeout_seconds=float(
                Settings.file_download_idle_timeout_seconds or 90
            ),
            max_attempts=int(Settings.file_download_max_attempts or 3),
        )
        if event.file and event.file.file_name:
            file_name = event.file.file_name
        else:
            ct_raw = (
                (event.file.metadata or {}).get("content_type", "")
                if event.file
                else ""
            )
            ct = ct_raw if isinstance(ct_raw, str) else ""
            file_name = f"file.{_guess_ext(ct)}" if ct else "file.bin"
        return data, file_name


def _attached_message(event: MessageEvent | CallbackEvent) -> Message | None:
    """Return the message whose media an event refers to, if any."""
    raw = event.raw
    if raw is None:
        return None
    message: Message | None = None
    nested = getattr(raw, "message", None)
    if isinstance(nested, Message):
        message = nested
    elif isinstance(raw, Message):
        message = raw
    if message is None:
        return None
    if not (
        message.document
        or message.photo
        or message.voice
        or message.audio
        or message.video
        or message.video_note
        or message.sticker
    ):
        # Group reply-to-media: the normalizer borrowed the replied
        # message's FileRef, so download the bytes from that message.
        reply = getattr(message, "reply_to_message", None)
        borrowed_id = (
            (event.file.metadata or {}).get("telegram_message_id")
            if event.file
            else None
        )
        if reply is None or borrowed_id is None or borrowed_id != reply.id:
            return None
        message = reply
    return message


_CONTENT_EXT: dict[str, str] = {
    "voice": "ogg",
    "audio": "mp3",
    "video": "mp4",
    "photo": "jpg",
    "sticker": "webp",
    "document": "bin",
    "animation": "gif",
}


def _guess_ext(content_type: str) -> str:
    return _CONTENT_EXT.get(content_type, "bin")


TelethonEventRenderer = KurigramEventRenderer
_telethon_buttons = _kurigram_markup
