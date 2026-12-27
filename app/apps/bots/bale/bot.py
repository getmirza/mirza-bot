"""Bale bot singleton using telegram-bale-bot / AsyncTeleBot via composition."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import IO, cast

import singleton
from telebot.async_telebot import AsyncTeleBot
from telebot.asyncio_helper import ApiTelegramException
from telebot.types import (
    ForceReply,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)

from apps.bots.common.unreachable import log_send_failure
from utils.texttools import split_text

logger = logging.getLogger(__name__)

BaleMarkup = (
    InlineKeyboardMarkup | ReplyKeyboardMarkup | ReplyKeyboardRemove | ForceReply
)


async def close_http_sessions() -> int:
    """
    Close telebot's shared aiohttp sessions; return how many were open.

    telebot keeps one ``aiohttp.ClientSession`` per session manager (Bale
    tokens use ``session_manager_bale``) and never closes it, so every stop
    logged "Unclosed client session" / "Unclosed connector" at ERROR.
    """
    from telebot import asyncio_helper

    closed = 0
    for name in ("session_manager_bale", "session_manager"):
        manager = getattr(asyncio_helper, name, None)
        session = getattr(manager, "session", None)
        if session is not None and not session.closed:
            await session.close()
            closed += 1
    return closed


async def mark_visible_send() -> None:
    """
    Mark the Bale update being handled as having reached the user.

    Called before every user-visible Bale API call (send, edit, delete), so
    an update cut later is not re-run into a second reply. Typing actions and
    callback answers are not user-visible messages and do not count.
    """
    from apps.bots.runtime.inbox import note_side_effect

    await note_side_effect("reply")


def raw_bale_token(token: str | None = None) -> str:
    """Return the configured Bale token from args or environment."""
    return (token or os.getenv("BALE_BOT_TOKEN", "") or "").strip()


def _as_optional_int(value: int | str | None) -> int | None:
    """Convert a platform id to int when telebot requires it."""
    if value is None:
        return None
    if isinstance(value, int):
        return value
    return int(value)


class BaleToken(str):
    """Route variable-length Bale tokens through telegram-bale-bot."""

    def __len__(self) -> int:
        """Return the token length expected by telegram-bale-bot routing."""
        return 51


class BaleBot(metaclass=singleton.Singleton):
    """Singleton Bale bot (telebot transport — required for Bale)."""

    last_update_id: int | None = None
    bot_user_id: int | None = None
    _me_resolved = False
    _client_ready = False
    _client: AsyncTeleBot | None = None

    @classmethod
    def is_configured(cls) -> bool:
        """Return whether a real Bale token is available."""
        return bool(raw_bale_token())

    def __init__(self, token: str | None = None) -> None:
        """Initialize the Bale bot client when a token is configured."""
        raw = raw_bale_token(token)
        self.lock = asyncio.Lock()
        self.me = (os.getenv("BALE_BOT_NAME") or "mirza_bale_bot").strip()
        self.webhook_route = self.me
        self._client = None
        if not raw:
            self.token = ""
            self._client_ready = False
            return

        self.token = raw
        self._client = AsyncTeleBot(
            BaleToken(raw),
            parse_mode="Markdown",
        )
        self._client_ready = True

    def _require_client(self) -> AsyncTeleBot:
        """Return the wrapped AsyncTeleBot, or raise if unconfigured."""
        if self._client is None:
            msg = "Bale bot is not configured"
            raise RuntimeError(msg)
        return self._client

    @property
    def bot_type(self) -> str:
        """Platform identifier for this bot."""
        return "bale"

    @property
    def needs_polling(self) -> bool:
        """Bale uses polling as a reliability fallback."""
        return True

    @property
    def link(self) -> str:
        """Bot's public deep-link URL."""
        return f"https://ble.ir/{self.me}"

    def __str__(self) -> str:
        """Return the bot's public deep-link URL."""
        return self.link

    async def resolve_me(self) -> None:
        """Fetch and cache the bot username from the Bale API."""
        if self._me_resolved or not self._client_ready:
            return
        try:
            bot_info = await self.get_me()
            if bot_info and bot_info.username:
                self.me = bot_info.username
                self.webhook_route = bot_info.username
                self.bot_user_id = getattr(bot_info, "id", None)
                self._me_resolved = True
        except Exception:
            logger.exception("Failed to resolve Bale bot name via getMe")

    async def get_me(self) -> User:
        """Return the bot account from the Bale API."""
        return await self._require_client().get_me()

    async def get_updates(
        self,
        offset: int | None = None,
        limit: int | None = None,
        timeout: int | None = 20,  # ruff: ignore[async-function-with-timeout]
        allowed_updates: list[str] | None = None,
        request_timeout: int | None = None,
    ) -> list[Update]:
        """Fetch new updates via long polling."""
        return await self._require_client().get_updates(
            offset=offset,
            limit=limit,
            timeout=timeout,
            allowed_updates=allowed_updates,
            request_timeout=request_timeout,
        )

    async def process_new_updates(self, updates: list[Update]) -> None:
        """Dispatch a batch of updates through the wrapped client."""
        await self._require_client().process_new_updates(updates)

    async def send_chat_action(self, chat_id: int | str, action: str) -> bool:
        """Show a chat action such as typing or upload_document."""
        return await self._require_client().send_chat_action(chat_id, action)

    async def delete_message(self, chat_id: int | str, message_id: int | str) -> bool:
        """Delete a chat message."""
        await mark_visible_send()
        return await self._require_client().delete_message(
            chat_id, _as_optional_int(message_id) or 0
        )

    async def answer_callback_query(
        self,
        callback_query_id: int | str,
        text: str | None = None,
        show_alert: bool | None = None,
    ) -> bool:
        """Acknowledge a callback query."""
        query_id: int
        if isinstance(callback_query_id, int):
            query_id = callback_query_id
        else:
            try:
                query_id = int(callback_query_id)
            except ValueError:
                query_id = cast(int, callback_query_id)
        return await self._require_client().answer_callback_query(
            query_id,
            text=text,
            show_alert=show_alert,
        )

    async def edit_message_reply_markup(
        self,
        chat_id: int | str | None = None,
        message_id: int | str | None = None,
        inline_message_id: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> object:
        """Edit only the inline keyboard of an existing message."""
        await mark_visible_send()
        return await self._require_client().edit_message_reply_markup(
            chat_id=chat_id,
            message_id=_as_optional_int(message_id),
            inline_message_id=inline_message_id,
            reply_markup=reply_markup,
        )

    async def get_message(
        self, chat_id: int | str, message_id: int | str
    ) -> object | None:
        """Bale has no getMessage API; always return None."""
        return None

    async def send_document(
        self,
        chat_id: int | str,
        document: str | IO[bytes],
        visible_file_name: str | None = None,
        caption: str | None = None,
        reply_to_message_id: int | str | None = None,
        reply_markup: BaleMarkup | None = None,
    ) -> object:
        """Send a document file."""
        await mark_visible_send()
        return await self._require_client().send_document(
            chat_id,
            document,
            visible_file_name=visible_file_name,
            caption=caption,
            reply_to_message_id=_as_optional_int(reply_to_message_id),
            reply_markup=reply_markup,
        )

    async def edit_message_text(
        self,
        text: str,
        chat_id: int | str | None = None,
        message_id: int | str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = None,
        inline_message_id: str | None = None,
    ) -> None:
        """Edit a message with safe error handling for common API exceptions."""
        await mark_visible_send()
        client = self._require_client()
        msg_id = _as_optional_int(message_id)
        try:
            await client.edit_message_text(
                text[:4096],
                chat_id,
                msg_id,
                inline_message_id=inline_message_id,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
        except ApiTelegramException as e:
            err = str(e)
            if (
                "message is not modified:" in err
                or "message text is empty" in err
                or "MESSAGE_TOO_LONG" in err
            ):
                logging.warning("edit_message_text error: %s", e)
            elif "can't parse entities" in err:
                await self.edit_message_text(
                    text,
                    chat_id,
                    message_id,
                    reply_markup=reply_markup,
                    parse_mode="",
                    inline_message_id=inline_message_id,
                )
            else:
                raise

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_to_message_id: int | str | None = None,
        reply_markup: BaleMarkup | None = None,
        parse_mode: str | None = None,
    ) -> object | None:
        """Send a message, splitting long text and handling parse errors."""
        await mark_visible_send()
        client = self._require_client()
        reply_id = _as_optional_int(reply_to_message_id)
        sent: object | None = None
        try:
            messages = split_text(text)
            if not messages:
                return None
            for msg in messages:
                sent = await client.send_message(
                    chat_id,
                    msg,
                    reply_to_message_id=reply_id,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
        except ApiTelegramException as e:
            if "MESSAGE_TOO_LONG" in str(e):
                logging.warning("send_message error: %s", e)
            elif "can't parse entities" in str(e):
                # Return the plain resend's receipt: callers treat None as
                # "not delivered" and stop sending the remaining parts.
                sent = await self.send_message(
                    chat_id,
                    text,
                    reply_to_message_id=reply_to_message_id,
                    reply_markup=reply_markup,
                    parse_mode="",
                )
                logging.warning("send_message error: %s", e)
            else:
                log_send_failure(logging.getLogger(__name__), "send_message error", e)
                raise
        return sent
