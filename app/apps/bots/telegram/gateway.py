"""
Kurigram gateway for Telegram-native message handling.

Provides a Kurigram (Pyrogram fork) client loop that normalizes inbound
updates into platform-independent types and dispatches them to shared
handlers.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Final

from pyrogram import Client, filters
from pyrogram.handlers import CallbackQueryHandler, InlineQueryHandler, MessageHandler
from pyrogram.types import CallbackQuery, InlineQuery, Message

from apps.bots.common.events import (
    CallbackEvent,
    InlineQueryEvent,
    MessageEvent,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler import BotRuntimeContext
from apps.bots.common.message_log import wrap_logging_renderer
from apps.bots.telegram.normalizer import (
    enrich_reply_metadata,
    normalize_kurigram_callback,
    normalize_kurigram_message,
)
from apps.bots.telegram.renderer import KurigramEventRenderer
from utils.work_scope import detach, work_scope

logger = logging.getLogger(__name__)
KURIGRAM_STARTUP_TIMEOUT_SECONDS: Final[float] = 60.0
_CALLBACK_ACTION_MAX = 64


def callback_action(data: object) -> str:
    """Return the action of callback data (``action:summarize``), not its arguments."""
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    if not isinstance(data, str) or not data:
        return "-"
    return ":".join(data.split(":", 2)[:2])[:_CALLBACK_ACTION_MAX]


def detach_pyrogram_sessions() -> None:
    """
    Start every pyrogram session outside the current unit of work (idempotent).

    A media session is started lazily by the first download inside a handler.
    Its receive, ping and reconnect tasks copy that context, so they logged
    under one user's trace ID (and Sentry scope) for hours.
    """
    from pyrogram.session import Session

    Session.start = detach(Session.start)  # type: ignore[method-assign]


detach_pyrogram_sessions()

MessageHandlerFn = Callable[[MessageEvent, Client], Awaitable[None]]
CallbackHandlerFn = Callable[[CallbackEvent, Client], Awaitable[None]]
InlineQueryHandlerFn = Callable[[InlineQueryEvent, Client], Awaitable[None]]
StartedHandlerFn = Callable[[Client], Awaitable[None]]

__all__ = [
    "KurigramEventRenderer",
    "KurigramGateway",
    "TelethonEventRenderer",
    "TelethonGateway",
    "download_with_kurigram",
    "download_with_telethon",
]


class KurigramGateway:
    """
    Kurigram-based gateway for a single Telegram bot.

    Usage::

        gateway = KurigramGateway(bot_name, api_id, api_hash, bot_token)
        gateway.on_message(handle_message)
        gateway.on_callback(handle_callback)
        await gateway.start()
    """

    def __init__(
        self,
        bot_name: str,
        api_id: int,
        api_hash: str,
        bot_token: str,
        session_dir: str = "sessions",
    ) -> None:
        """Initialize the gateway with Telegram API credentials."""
        self.bot_name = bot_name
        self.api_id = api_id
        self.api_hash = api_hash
        self.bot_token = bot_token
        self.session_dir = session_dir

        self._message_handler: MessageHandlerFn | None = None
        self._callback_handler: CallbackHandlerFn | None = None
        self._inline_query_handler: InlineQueryHandlerFn | None = None
        self._started_handler: StartedHandlerFn | None = None
        self._background_tasks: set[asyncio.Task] = set()
        self._running = False
        self._client: Client | None = None
        self._stop_event: asyncio.Event | None = None
        self._bot_user_id: int | str | None = None
        self._bot_username: str | None = None
        self.capabilities = PlatformCapabilities(
            supports_typing=True,
            supports_streaming=True,
            supports_inline_query=True,
            supports_callback_buttons=True,
            max_text_chars=4096,
        )

    def on_message(self, handler: MessageHandlerFn) -> None:
        """Register a handler for incoming messages."""
        self._message_handler = handler

    def on_callback(self, handler: CallbackHandlerFn) -> None:
        """Register a handler for callback queries."""
        self._callback_handler = handler

    def on_inline_query(self, handler: InlineQueryHandlerFn) -> None:
        """Register a handler for inline queries."""
        self._inline_query_handler = handler

    def on_started(self, handler: StartedHandlerFn) -> None:
        """Register a handler called when the gateway starts."""
        self._started_handler = handler

    def _runtime_context(self) -> BotRuntimeContext:
        """Build shared runtime context for Telegram handlers."""
        client = self._client
        if client is None:
            msg = "Kurigram client is not connected"
            raise RuntimeError(msg)
        return BotRuntimeContext(
            bot_name=self.bot_name,
            platform="telegram",
            renderer=wrap_logging_renderer(
                KurigramEventRenderer(client, self.bot_name),
                platform="telegram",
                bot_name=self.bot_name,
            ),
            capabilities=self.capabilities,
            bot_user_id=self._bot_user_id,
            bot_username=self._bot_username,
        )

    def _is_bot_authored_update(self, message: Message) -> bool:
        """Return True when this update is the bot's own send/echo."""
        if bool(getattr(message, "outgoing", False)):
            return True
        from_user = getattr(message, "from_user", None)
        if from_user is None:
            return False
        return self._bot_user_id is not None and str(
            getattr(from_user, "id", "")
        ) == str(self._bot_user_id)

    async def _dispatch_message(self, _client: Client, message: Message) -> None:
        handler = self._message_handler
        if not handler:
            return
        # One update = one unit of work (trace ID + Sentry scope). The handler
        # worker task lives as long as the client, so it must never lend its
        # context to an update. A failure is recorded here, inside the scope;
        # pyrogram would log it after the scope with no trace ID.
        with work_scope("telegram.message"):
            try:
                await self._handle_message(message, handler)
            except Exception:
                logger.exception(
                    "Kurigram message handler failed bot=%s chat_id=%s "
                    "message_id=%s",
                    self.bot_name,
                    message.chat.id if message.chat else None,
                    message.id,
                )

    async def _handle_message(
        self, message: Message, handler: MessageHandlerFn
    ) -> None:
        # Kurigram/Pyrogram can deliver the bot's own send_message back into
        # MessageHandler (outgoing=True). Treating that as inbound used to
        # re-run /start and other user flows after every proactive reply.
        if self._is_bot_authored_update(message):
            logger.info(
                "Ignoring bot-authored update bot=%s chat_id=%s message_id=%s "
                "outgoing=%s",
                self.bot_name,
                message.chat.id if message.chat else None,
                message.id,
                bool(getattr(message, "outgoing", False)),
            )
            return
        logger.info(
            "Kurigram message received bot=%s chat_id=%s message_id=%s",
            self.bot_name,
            message.chat.id if message.chat else None,
            message.id,
        )
        event = normalize_kurigram_message(message, self.bot_name)
        enrich_reply_metadata(message, event, self._bot_user_id)

        contact = getattr(message, "contact", None)
        if contact and getattr(contact, "phone_number", None):
            from apps.bots.common.handler import handle_contact_event

            await handle_contact_event(
                event,
                self._runtime_context(),
                phone_number=contact.phone_number,
                contact_user_id=contact.user_id or 0,
            )
            return

        client = self._client
        if client is None:
            return
        await handler(event, client)

    async def _dispatch_callback(
        self, _client: Client, callback_query: CallbackQuery
    ) -> None:
        handler = self._callback_handler
        if not handler:
            return
        message = callback_query.message
        chat_id = message.chat.id if message and message.chat else None
        message_id = message.id if message else None
        action = callback_action(callback_query.data)
        with work_scope("telegram.callback"):
            logger.info(
                "Kurigram callback received bot=%s chat_id=%s message_id=%s "
                "action=%s",
                self.bot_name,
                chat_id,
                message_id,
                action,
            )
            try:
                event = normalize_kurigram_callback(callback_query, self.bot_name)
                client = self._client
                if client is None:
                    return
                await handler(event, client)
            except Exception:
                logger.exception(
                    "Kurigram callback handler failed bot=%s chat_id=%s "
                    "message_id=%s action=%s",
                    self.bot_name,
                    chat_id,
                    message_id,
                    action,
                )

    async def _dispatch_inline_query(
        self, _client: Client, inline_query: InlineQuery
    ) -> None:
        handler = self._inline_query_handler
        if not handler:
            return
        with work_scope("telegram.inline_query"):
            try:
                await self._handle_inline_query(inline_query, handler)
            except Exception:
                logger.exception(
                    "Kurigram inline query handler failed bot=%s", self.bot_name
                )

    async def _handle_inline_query(
        self, inline_query: InlineQuery, handler: InlineQueryHandlerFn
    ) -> None:
        query = InlineQueryEvent(
            platform="telegram",
            query_id=str(inline_query.id),
            text=inline_query.query or "",
            sender=Sender(
                id=inline_query.from_user.id if inline_query.from_user else 0,
                is_bot=bool(
                    getattr(inline_query.from_user, "is_bot", False)
                ),
            ),
            metadata={"bot_name": self.bot_name},
            raw=inline_query,
        )
        client = self._client
        if client is None:
            return
        await handler(query, client)

    def _register_handlers(self, client: Client) -> None:
        # incoming only: bot sends must not re-enter the user message pipeline.
        client.add_handler(MessageHandler(self._dispatch_message, filters.incoming))
        client.add_handler(CallbackQueryHandler(self._dispatch_callback))
        client.add_handler(InlineQueryHandler(self._dispatch_inline_query))

    async def start(self) -> None:
        """Start the Kurigram client and begin listening for updates."""
        os.makedirs(self.session_dir, exist_ok=True)
        client = Client(
            name=f"kurigram_{self.bot_name}",
            api_id=self.api_id,
            api_hash=self.api_hash,
            bot_token=self.bot_token,
            workdir=self.session_dir,
        )
        self._client = client
        self._register_handlers(client)
        self._stop_event = asyncio.Event()

        logger.info("Starting Kurigram client for %s", self.bot_name)
        try:
            await asyncio.wait_for(
                client.start(),
                timeout=KURIGRAM_STARTUP_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Kurigram client startup timed out for %s after %ss",
                self.bot_name,
                KURIGRAM_STARTUP_TIMEOUT_SECONDS,
            )
            try:
                import sentry_sdk
            except ImportError:
                pass
            else:
                with sentry_sdk.new_scope() as scope:
                    scope.set_tag("bot_name", self.bot_name)
                    scope.set_tag("runtime", "kurigram")
                    sentry_sdk.capture_exception()
            with suppress(Exception):
                await client.stop()
            raise
        me = await client.get_me()
        self._bot_user_id = getattr(me, "id", None)
        self._bot_username = getattr(me, "username", None)

        from apps.bots.common.renderer_registry import register_renderer

        register_renderer(
            self.bot_name,
            KurigramEventRenderer(client, self.bot_name),
        )

        self._running = True
        logger.info("Kurigram gateway started for %s", self.bot_name)
        started = self._started_handler
        if started is not None:

            async def _run_started() -> None:
                await started(client)

            task: asyncio.Task[None] = asyncio.create_task(
                _run_started(),
                name=f"kurigram-started-{self.bot_name}",
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        if self._stop_event is None:
            msg = "Kurigram gateway stop event is not initialized"
            raise RuntimeError(msg)
        # stop() sets the event and disconnects the client itself; stopping it
        # here too raced with it ("Client is already terminated").
        await self._stop_event.wait()

    def _normalize_message(self, message: Message) -> MessageEvent:
        """Normalize a Kurigram Message into MessageEvent."""
        return normalize_kurigram_message(message, self.bot_name)

    def _normalize_callback(self, callback_query: CallbackQuery) -> CallbackEvent:
        """Normalize a Kurigram CallbackQuery into CallbackEvent."""
        return normalize_kurigram_callback(callback_query, self.bot_name)

    async def stop(self) -> None:
        """Stop the gateway and disconnect the Kurigram client."""
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        if self._client is not None:
            try:
                await self._client.stop()
            except Exception as exc:
                logger.warning(
                    "Kurigram client for %s did not stop cleanly: %s: %s",
                    self.bot_name,
                    type(exc).__name__,
                    exc,
                )


async def download_with_kurigram(
    chat_id: int,
    message_id: int,
    bot_token: str,
    session_name: str = "kurigram_temp_download",
) -> bytes | None:
    """
    Download a file from a Telegram message using Kurigram.

    Useful for large files that exceed the Bot API limit (20MB).
    """
    api_id = int(os.getenv("TELEGRAM_API_ID", "0"))
    api_hash = os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise RuntimeError("Missing TELEGRAM_API_ID/TELEGRAM_API_HASH")

    os.makedirs("sessions", exist_ok=True)
    async with Client(
        name=session_name,
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
        workdir="sessions",
    ) as client:
        message = await client.get_messages(chat_id, message_id)
        if message is None or not (
            message.document
            or message.photo
            or message.voice
            or message.audio
            or message.video
            or message.video_note
            or message.sticker
        ):
            return None
        data = await client.download_media(message, in_memory=True)
        return bytes(data) if data else None


TelethonGateway = KurigramGateway
TelethonEventRenderer = KurigramEventRenderer
download_with_telethon = download_with_kurigram
