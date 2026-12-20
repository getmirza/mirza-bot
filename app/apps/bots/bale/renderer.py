"""Bale renderer backed by telegram-bale-bot."""


from __future__ import annotations

import asyncio
import html
import logging
import re
from collections.abc import Callable

import httpx
from telebot.asyncio_helper import ApiTelegramException

from apps.bots.bale.bot import BaleBot, BaleMarkup
from apps.bots.bale.markup import to_inline_markup, to_reply_markup
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.keyboards import InlineKeyboard, ReplyKeyboard
from apps.bots.common.text_limits import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    split_for_limit,
    utf16_len,
)
from utils.markdown_html import markdown_to_telegram_html

logger = logging.getLogger(__name__)

# telebot's own download_file() uses an aiohttp session with the library
# default of ClientTimeout(total=300), which is too short for Bale's file
# server on larger (multi-MB) attachments — observed a real 8.5MB audio
# file both time out at exactly 300s through telebot and complete in ~53s
# via a plain longer-timeout request. Downloading directly here (Bale's
# getFile is a no-op that just echoes file_id back as file_path, so no
# separate resolution call is needed) works around that fixed timeout.
BALE_FILE_DOWNLOAD_TIMEOUT = 240.0
BALE_FILE_DOWNLOAD_ATTEMPTS = 3


def _as_int_id(value: int | str) -> int:
    """Convert a chat/message id to int for telebot APIs that require it."""
    if isinstance(value, int):
        return value
    return int(value)


def _wrap_html_match(wrapper: str) -> Callable[[re.Match[str]], str]:
    def _replace(match: re.Match[str]) -> str:
        return f"{wrapper}{match.group(2)}{wrapper}"

    return _replace


def _code_block_match(match: re.Match[str]) -> str:
    return f"```\n{match.group(1).strip()}\n```"


def _bale_safe_html(text_value: str) -> str:
    """Convert the small Telegram-HTML subset used by UI copy to Bale Markdown."""
    value = re.sub(r"<br\s*/?>", "\n", text_value, flags=re.IGNORECASE)
    value = re.sub(
        r"<pre(?:\s[^>]*)?>\s*<code(?:\s[^>]*)?>(.*?)</code>\s*</pre>",
        _code_block_match,
        value,
        flags=re.IGNORECASE | re.DOTALL,
    )
    value = re.sub(
        r'<a\s+href=["\']([^"\']+)["\']\s*>(.*?)</a>',
        r"[\2](\1)",
        value,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for tags, marker in (
        (("pre",), "```"),
        (("code",), "`"),
        (("b", "strong"), "*"),
        (("i", "em"), "_"),
        (("s", "strike", "del"), "~"),
    ):
        names = "|".join(tags)
        value = re.sub(
            rf"<({names})(?:\s[^>]*)?>(.*?)</\1>",
            _wrap_html_match(marker),
            value,
            flags=re.IGNORECASE | re.DOTALL,
        )
    return html.unescape(value)


class BaleEventRenderer:
    """Send and edit Bale messages through AsyncTeleBot."""

    platform = "bale"

    def __init__(self, bot: BaleBot) -> None:
        """Bind the renderer to a running Bale bot client."""
        self.bot = bot

    @staticmethod
    def render_markdown(text_value: str) -> str:
        """Convert CommonMark-like AI output to Bale's legacy Markdown."""
        return _bale_safe_html(markdown_to_telegram_html(text_value))

    async def send_typing(self, chat_id: int | str) -> None:
        """Show a typing indicator in the chat."""
        try:
            await self.bot.send_chat_action(chat_id, "typing")
        except Exception:
            logger.debug("Bale typing action failed for chat_id=%s", chat_id)

    async def forward_message(
        self,
        from_chat_id: int | str,
        message_id: int | str,
        to_chat_id: int | str,
    ) -> object | None:
        """Best-effort forward; Bale client may not expose forwardMessage."""
        forward = getattr(self.bot, "forward_message", None)
        if forward is None:
            return None
        return await forward(
            chat_id=to_chat_id,
            from_chat_id=from_chat_id,
            message_id=int(message_id),
        )

    async def send_text(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
        reply_keyboard: ReplyKeyboard | None = None,
    ) -> object | None:
        """Send a plain text message."""
        return await self._send_rendered(
            chat_id,
            _bale_safe_html(text_value),
            reply_to=reply_to,
            reply_markup=to_reply_markup(reply_keyboard),
        )

    async def send_inline_text(
        self,
        chat_id: int | str,
        text_value: str,
        inline_keyboard: InlineKeyboard,
        reply_to: int | str | None = None,
    ) -> object | None:
        """Send text with an inline keyboard."""
        return await self._send_rendered(
            chat_id,
            _bale_safe_html(text_value),
            reply_to=reply_to,
            reply_markup=to_inline_markup(inline_keyboard),
        )

    async def _send_rendered(
        self,
        chat_id: int | str,
        rendered: str,
        *,
        reply_to: int | str | None,
        reply_markup: BaleMarkup | None,
    ) -> object | None:
        """
        Send Bale-ready text, splitting it below the platform limit.

        The limit is checked on the rendered text, in UTF-16 units. The
        keyboard goes on the last part only, so it is not repeated.
        """
        if utf16_len(rendered) <= TEXT_LIMIT:
            return await self.bot.send_message(
                chat_id,
                rendered,
                reply_to_message_id=reply_to,
                reply_markup=reply_markup,
            )
        chunks = split_for_limit(rendered, TEXT_LIMIT)
        logger.warning(
            "bale.message_split chat_id=%s length=%s limit=%s chunks=%s",
            chat_id,
            utf16_len(rendered),
            TEXT_LIMIT,
            len(chunks),
        )
        sent: object | None = None
        for index, chunk in enumerate(chunks):
            sent = await self.bot.send_message(
                chat_id,
                chunk,
                reply_to_message_id=reply_to,
                reply_markup=reply_markup if index == len(chunks) - 1 else None,
            )
        return sent

    async def edit_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        text: str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> None:
        """Edit an existing message text and optional keyboard."""
        if text is None:
            # Bale's Bot API has no way to fetch an arbitrary past message
            # by id (there is no get_message) -- re-deriving the current
            # text to resend it is impossible here. A keyboard-only update
            # (e.g. opening the Convert submenu) doesn't need the text at
            # all: editMessageReplyMarkup changes just the keyboard and
            # leaves the existing message text untouched.
            try:
                await self.bot.edit_message_reply_markup(
                    chat_id,
                    _as_int_id(message_id),
                    reply_markup=to_inline_markup(inline_keyboard),
                )
            except Exception:
                logger.warning(
                    "edit_message_reply_markup failed for chat=%s msg=%s",
                    chat_id,
                    message_id,
                )
            return
        safe_text = _bale_safe_html(text)
        markup = to_inline_markup(inline_keyboard)
        if utf16_len(safe_text) > TEXT_LIMIT:
            # One message cannot hold it: send it in parts instead of letting
            # the edit cut the text at 4096 characters.
            logger.warning(
                "bale.edit_over_limit chat=%s msg=%s length=%s limit=%s; "
                "sending new messages",
                chat_id,
                message_id,
                utf16_len(safe_text),
                TEXT_LIMIT,
            )
            await self._send_rendered(
                chat_id, safe_text, reply_to=None, reply_markup=markup
            )
            return
        try:
            await self.bot.edit_message_text(
                safe_text,
                chat_id,
                message_id,
                reply_markup=markup,
            )
        except Exception:
            logger.warning(
                "edit_message failed, sending new message for chat=%s", chat_id
            )
            await self._send_rendered(
                chat_id, safe_text, reply_to=None, reply_markup=markup
            )

    async def answer_callback(
        self,
        callback_id: int | str,
        text_value: str = "",
        raw_event: object | None = None,
    ) -> None:
        """Answer a callback query."""
        if not callback_id:
            return  # a command the agent ran for the user: no button was tapped
        try:
            await self.bot.answer_callback_query(
                callback_id,
                text=text_value or None,
                show_alert=False,
            )
        except ApiTelegramException as exc:
            error_text = f"{exc.description} {exc}".casefold()
            if any(
                indicator in error_text
                for indicator in ("query is too old", "query id is invalid")
            ):
                logger.debug(
                    "Bale callback query expired for callback_id=%s", callback_id
                )
                return
            raise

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

    async def _download_bale_file(self, file_id: str) -> bytes | None:
        """
        Download a file by ID directly against Bale's file server.

        Bypasses telebot's fixed 300s aiohttp timeout (see module docstring
        comment above BALE_FILE_DOWNLOAD_TIMEOUT). Retries when Bale closes
        the connection before the full body arrives (common on ~10MB+ files).
        """
        url = f"https://tapi.bale.ai/file/bot{self.bot.token}/{file_id}"
        last_error: Exception | None = None
        for attempt in range(1, BALE_FILE_DOWNLOAD_ATTEMPTS + 1):
            try:
                async with httpx.AsyncClient(
                    timeout=BALE_FILE_DOWNLOAD_TIMEOUT
                ) as client, client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    chunks: list[bytes] = []
                    async for chunk in resp.aiter_bytes():
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    expected = resp.headers.get("content-length")
                    if expected and len(data) < int(expected):
                        raise httpx.RemoteProtocolError(
                            f"incomplete bale download: got {len(data)} "
                            f"of {expected} bytes"
                        )
                    return data
            except (httpx.RemoteProtocolError, httpx.TransportError) as exc:
                last_error = exc
                logger.warning(
                    "Bale file download attempt %s/%s failed for file_id=%s: %s",
                    attempt,
                    BALE_FILE_DOWNLOAD_ATTEMPTS,
                    file_id[:24],
                    exc,
                )
                if attempt < BALE_FILE_DOWNLOAD_ATTEMPTS:
                    await asyncio.sleep(0.5 * attempt)
        if last_error is not None:
            raise last_error
        return None

    async def download_attached_file(
        self, event: MessageEvent | CallbackEvent
    ) -> tuple[bytes, str] | None:
        """Download the file attached to an inbound message or callback."""
        if not event.file or not event.file.file_id:
            return None
        data = await self._download_bale_file(event.file.file_id)
        if data is None:
            return None
        name = event.file.file_name or "file.bin"
        return data, name

    async def delete_message(
        self, chat_id: int | str, message_id: int | str
    ) -> None:
        """Delete a chat message."""
        try:
            await self.bot.delete_message(chat_id, _as_int_id(message_id))
        except Exception:
            logger.debug(
                "Bale delete_message failed for chat_id=%s msg_id=%s",
                chat_id,
                message_id,
            )

    async def download_document(
        self, chat_id: int | str, message_id: int | str
    ) -> bytes | None:
        """Download document bytes for a message id."""
        try:
            msg = await self.bot.get_message(chat_id, message_id)
            if not msg:
                return None
            document = getattr(msg, "document", None) or getattr(msg, "audio", None)
            if not document:
                text = getattr(msg, "text", None) or getattr(msg, "caption", None)
                return text.encode("utf-8") if text else None
            file_id = getattr(document, "file_id", None)
            if not file_id:
                return None
            return await self._download_bale_file(file_id)
        except Exception:
            logger.exception(
                "Failed to download document from chat_id=%s msg_id=%s",
                chat_id,
                message_id,
            )
            return None

    async def send_document(
        self,
        chat_id: int | str,
        file_data: bytes,
        file_name: str,
        caption: str | None = None,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> object | None:
        """
        Send a document file to the chat.

        A caption over Bale's 1024 limit is not cut: the file goes out without
        it and the caption follows as a reply to the file.
        """
        caption_text = caption or ""
        if utf16_len(caption_text) <= CAPTION_LIMIT:
            return await self._send_document(
                chat_id, file_data, file_name, caption_text, reply_to, inline_keyboard
            )
        logger.warning(
            "bale.caption_split chat_id=%s file=%s length=%s limit=%s",
            chat_id,
            file_name,
            utf16_len(caption_text),
            CAPTION_LIMIT,
        )
        sent = await self._send_document(
            chat_id, file_data, file_name, "", reply_to, inline_keyboard
        )
        await self._send_rendered(
            chat_id,
            _bale_safe_html(caption_text),
            reply_to=getattr(sent, "message_id", None) or reply_to,
            reply_markup=None,
        )
        return sent

    async def _send_document(
        self,
        chat_id: int | str,
        file_data: bytes,
        file_name: str,
        caption: str,
        reply_to: int | str | None,
        inline_keyboard: InlineKeyboard | None,
    ) -> object | None:
        from io import BytesIO

        from apps.bots.bale.markup import to_inline_markup

        markup = to_inline_markup(inline_keyboard)
        if reply_to:
            # telegram-bale-bot routes by token length (50/51 → tapi.bale.ai).
            # Raw Bale tokens are often shorter, so wrap with BaleToken or the
            # request goes to api.telegram.org and returns 401 Unauthorized.
            from telebot import asyncio_helper, types

            from apps.bots.bale.bot import BaleToken, mark_visible_send

            # The only raw Bale API send (bypasses BaleBot): mark it too, or a
            # re-run after a cut would send the document twice.
            await mark_visible_send()
            params: dict[str, object] = {
                "chat_id": chat_id,
                "caption": caption or "",
                "reply_to_message_id": reply_to,
            }
            if markup is not None:
                params["reply_markup"] = markup.to_json()
            result = await asyncio_helper._process_request(
                BaleToken(str(self.bot.token)),
                "sendDocument",
                method="post",
                params=params,
                files={"document": (file_name, BytesIO(file_data))},
            )
            sent = types.Message.de_json(result)
            actual_reply = getattr(
                getattr(sent, "reply_to_message", None), "message_id", None
            )
            logger.info(
                "bale_document_reply sent chat_id=%s message_id=%s "
                "requested_reply_to=%s actual_reply_to=%s",
                chat_id,
                getattr(sent, "message_id", None),
                reply_to,
                actual_reply,
            )
            return sent
        return await self.bot.send_document(
            chat_id,
            BytesIO(file_data),
            visible_file_name=file_name,
            caption=caption or "",
            reply_markup=markup,
        )

    async def send_voice(
        self,
        chat_id: int | str,
        file_data: bytes,
        caption: str | None = None,
        reply_to: int | str | None = None,
        duration: int = 0,
    ) -> object | None:
        """Send an ogg/opus voice message through Bale's sendVoice."""
        from io import BytesIO

        from telebot import asyncio_helper, types

        from apps.bots.bale.bot import BaleToken, mark_visible_send

        await mark_visible_send()
        params: dict[str, object] = {
            "chat_id": chat_id,
            "caption": caption or "",
            "duration": int(duration or 0),
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
        result = await asyncio_helper._process_request(
            BaleToken(str(self.bot.token)),
            "sendVoice",
            method="post",
            params=params,
            files={"voice": ("voice.ogg", BytesIO(file_data))},
        )
        return types.Message.de_json(result)

    async def send_photo(
        self,
        chat_id: int | str,
        file_data: bytes,
        caption: str | None = None,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> object | None:
        """Send a picture through Bale's sendPhoto (reply and buttons kept)."""
        from io import BytesIO

        from telebot import asyncio_helper, types

        from apps.bots.bale.bot import BaleToken, mark_visible_send

        await mark_visible_send()
        params: dict[str, object] = {
            "chat_id": chat_id,
            "caption": (caption or "")[:1000],
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
        if (markup := to_inline_markup(inline_keyboard)) is not None:
            params["reply_markup"] = markup.to_json()
        result = await asyncio_helper._process_request(
            BaleToken(str(self.bot.token)),
            "sendPhoto",
            method="post",
            params=params,
            files={"photo": ("tree.png", BytesIO(file_data))},
        )
        return types.Message.de_json(result)

    async def send_upload_action(self, chat_id: int | str) -> None:
        """Show an upload-document chat action."""
        try:
            await self.bot.send_chat_action(chat_id, "upload_document")
        except Exception:
            logger.debug("Bale upload action failed for chat_id=%s", chat_id)

    async def answer_inline_query(
        self,
        query_id: str,
        text_value: str,
        *,
        raw_event: object | None = None,
    ) -> None:
        """Answer an inline query."""
        logger.debug("Bale inline query not supported query_id=%s", query_id)
