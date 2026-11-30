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
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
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
    callback_action_name,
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


def callback_action(data: object) -> str:
    """
    Return the action of callback data (``action:summarize``), not its arguments.

    Delegates to :func:`callback_action_name`, which also drops a segment
    that is an id or token (``buy:<uid>`` gives ``buy``).
    """
    return callback_action_name(data)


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

# Raw messages.* calls the user can see: a message sent, edited, deleted,
# forwarded or pinned. Typing (SetTyping) and callback answers
# (SetBotCallbackAnswer) are not answers and do not count.
_VISIBLE_PREFIXES: Final[tuple[str, ...]] = (
    "Send",
    "Edit",
    "Delete",
    "Forward",
    "UpdatePinned",
)
# channels.* calls that change what members see (bots in supergroups).
_VISIBLE_CHANNEL_CALLS: Final[frozenset[str]] = frozenset({"DeleteMessages"})
RESUME_INTERVAL_SECONDS: Final[float] = 5.0
METRICS_INTERVAL_SECONDS: Final[float] = 15.0
# Catch-up of updates missed while down: bounded, retried, never fatal.
CATCHUP_TIMEOUT_SECONDS: Final[float] = 120.0
CATCHUP_RETRY_DELAYS: Final[tuple[float, ...]] = (5.0, 30.0, 120.0)
CATCHUP_CANCEL_WAIT_SECONDS: Final[float] = 1.0


def _is_user_visible(query: object) -> bool:
    cls = type(query)
    module = cls.__module__
    if module.startswith("pyrogram.raw.functions.messages"):
        return cls.__name__.startswith(_VISIBLE_PREFIXES)
    if module.startswith("pyrogram.raw.functions.channels"):
        return cls.__name__ in _VISIBLE_CHANNEL_CALLS
    return False


def _read_session_update_state(path: str) -> list | None:
    """
    Read the saved update positions straight from the session file.

    Runs before ``Client.start()`` opens it, so nothing has moved them yet.
    None when there is no readable session (first start, new format): the
    caller then falls back to the client's storage after start.
    """
    import sqlite3

    from pyrogram.storage import UpdateState

    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            rows = conn.execute(
                "SELECT id, pts, qts, date, seq FROM update_state"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning(
            "Telegram catch-up: could not read %s before start: %s: %s",
            path,
            type(exc).__name__,
            exc,
        )
        return None
    return [UpdateState(*row) for row in rows]


async def _update_state_snapshot(client: Client) -> list | None:
    """Return the session's saved update positions (None if unreadable)."""
    try:
        return list(await client.storage.get_update_states())
    except Exception as exc:
        logger.warning(
            "Telegram catch-up: could not read the saved update state: %s: %s",
            type(exc).__name__,
            exc,
        )
        return None


def _mark_visible_sends(client: Client) -> None:
    """
    Mark the inbox update being handled before any user-visible send.

    Every high-level send of pyrogram goes through ``Client.invoke``, so a
    message or callback cut after this point is never re-run into a second
    reply (see ``apps.bots.runtime.inbox``).
    """
    original = client.invoke

    async def invoke(query: object, *args: object, **kwargs: object) -> object:
        if _is_user_visible(query):
            from apps.bots.runtime.inbox import note_side_effect

            await note_side_effect("reply")
        return await original(query, *args, **kwargs)

    client.invoke = invoke  # type: ignore[method-assign]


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
        # Handler runs of resumed messages; drained at shutdown like Bale's.
        self.resume_tasks: set[asyncio.Task] = set()
        self._resume_task: asyncio.Task | None = None
        self._catchup_task: asyncio.Task | None = None
        self._started_at = time.time()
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
            admitted, claim = await self._admit_message(message)
            if not admitted:
                return
            await self._run_message(message, handler, claim)

    async def _admit_message(self, message: Message) -> tuple[bool, object]:
        """
        Admit a message to the inbox: ``(handle it?, claim or None)``.

        A replayed or stale message is not handled. Without usable ids, or if
        the inbox cannot be written, it is handled without one (the update is
        already acknowledged to Telegram, so dropping it would lose it).
        """
        from apps.bots.runtime import telegram_inbox

        chat_id = message.chat.id if getattr(message, "chat", None) else None
        message_id = getattr(message, "id", None)
        if self._is_bot_authored_update(message) or not (
            isinstance(chat_id, int) and isinstance(message_id, int)
        ):
            return True, None
        sent = getattr(message, "date", None)
        try:
            claim = await telegram_inbox.admit_message(
                self.bot_name,
                chat_id,
                message_id,
                sent.timestamp() if isinstance(sent, datetime) else None,
                started_at=self._started_at,
            )
        except Exception:
            logger.exception(
                "Telegram inbox: admission failed; handling without it bot=%s "
                "chat_id=%s message_id=%s",
                self.bot_name,
                chat_id,
                message_id,
            )
            return True, None
        return claim is not None, claim

    async def _run_message(
        self, message: Message, handler: MessageHandlerFn, claim: object
    ) -> None:
        """Handle a message, recording the outcome on its inbox row if any."""
        from apps.bots.runtime import inbox

        async def handle(_payload: dict | None = None) -> None:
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
                raise

        if isinstance(claim, inbox.Claim):
            await inbox.run(claim, handle)
            return
        with suppress(Exception):
            await handle()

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
        action = callback_action(getattr(callback_query, "data", None))
        with work_scope("telegram.callback"):
            logger.info(
                "Kurigram callback received bot=%s chat_id=%s message_id=%s "
                "action=%s",
                self.bot_name,
                chat_id,
                message_id,
                action,
            )
            from apps.bots.runtime import inbox, telegram_inbox

            claim: inbox.Claim | None = None
            callback_id = getattr(callback_query, "id", None)
            if callback_id is not None:
                try:
                    claim = await telegram_inbox.admit_callback(
                        self.bot_name, str(callback_id)
                    )
                except Exception:
                    logger.exception(
                        "Telegram inbox: callback admission failed; handling "
                        "without it bot=%s action=%s",
                        self.bot_name,
                        action,
                    )
                else:
                    if claim is None:
                        return  # replayed: already handled once

            async def handle(_payload: dict | None = None) -> None:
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
                    raise

            if claim is not None:
                await inbox.run(claim, handle)
                return
            with suppress(Exception):
                await handle()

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

    async def _catch_up(self, client: Client, snapshot: list | None) -> None:
        """
        Fetch the updates missed while the bot was down; never stop the bot.

        Runs ``recover_gaps`` (getDifference from the saved position) with a
        timeout, retried with backoff (at least as long as a FloodWait asks).
        Recovered updates go through the normal handlers, so the inbox
        deduplicates them and skips stale ones.
        """
        from apps.bots.runtime import telegram_inbox

        delays = (*CATCHUP_RETRY_DELAYS, None)
        for attempt, delay in enumerate(delays, start=1):
            try:
                recovered = await asyncio.wait_for(
                    self._recover_once(client, snapshot),
                    timeout=CATCHUP_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if delay is None:
                    telegram_inbox.count_catchup("failed")
                    logger.exception(
                        "Telegram catch-up failed for %s after %d attempts; "
                        "updates sent while the bot was down are not recovered",
                        self.bot_name,
                        attempt,
                    )
                    return
                flood = getattr(exc, "value", None)
                wait = delay
                if isinstance(flood, int | float) and not isinstance(flood, bool):
                    wait = max(delay, float(flood))
                logger.warning(
                    "Telegram catch-up attempt %d for %s failed (%s: %s); "
                    "retrying in %.1fs",
                    attempt,
                    self.bot_name,
                    type(exc).__name__,
                    exc,
                    wait,
                )
                await asyncio.sleep(wait)
                continue
            telegram_inbox.count_catchup("ok")
            logger.info(
                "Telegram catch-up for %s: recovered %s (messages, other updates)",
                self.bot_name,
                recovered,
            )
            return

    async def _recover_once(self, client: Client, snapshot: list | None) -> object:
        """
        Run one gap recovery from ``snapshot`` without committing its position.

        Live updates that arrived before this ran may have moved the saved
        position past the gap; it is reset to the snapshot first (anything
        seen twice is deduplicated). Kurigram commits the position at the end
        of ``recover_gaps``, before the recovered updates were handled; that
        commit is deferred to the clean stop (``Client.stop``), after the
        queued updates were dispatched and admitted to the inbox. After a
        crash the next start replays from the last clean stop instead.
        """
        storage = client.storage
        if snapshot:
            await storage.set_update_state(snapshot)
        commit = storage.save

        async def deferred() -> None:  # ruff: ignore[unused-async] - replaces save()
            return None

        # Kurigram saves a channel row with only ``qts`` (pts=None) for a
        # qts-only channel update, e.g. the bot added to a channel. Its
        # recover_gaps then sends GetChannelDifference(pts=None), which fails
        # on every attempt and aborts the whole catch-up. Such a row has no
        # position to recover from, so it is skipped (left in the session).
        ids = [
            state.id
            for state in await storage.get_update_states()
            if state.pts is not None or state.id >= 0
        ]
        if not ids:  # recover_gaps(ids=[]) would recover every row
            return (0, 0)
        storage.save = deferred  # type: ignore[method-assign]
        try:
            return await client.recover_gaps(ids)
        finally:
            storage.save = commit  # type: ignore[method-assign]

    async def _resume_loop(self) -> None:
        """Resume cut or failed messages from the inbox; refresh its metrics."""
        from apps.bots.runtime import inbox, telegram_inbox

        next_metrics = 0.0
        while True:
            try:
                await self._resume_once()
                telegram_inbox.flush_stale_summary()
                if time.monotonic() >= next_metrics:
                    next_metrics = time.monotonic() + METRICS_INTERVAL_SECONDS
                    await telegram_inbox.refresh_metrics()
            except Exception:
                inbox.log_error_throttled(
                    logger, "telegram-resume", "Telegram inbox: resume pass failed"
                )
            await asyncio.sleep(RESUME_INTERVAL_SECONDS)

    async def _resume_once(self) -> None:
        from apps.bots.runtime import telegram_inbox

        client = self._client
        handler = self._message_handler
        if client is None or handler is None:
            return
        for claim in await telegram_inbox.claim_resumable(self.bot_name):
            task = asyncio.create_task(
                self._resume(claim, client, handler),
                name=f"telegram-resume-{claim.label}",
            )
            self.resume_tasks.add(task)
            task.add_done_callback(self.resume_tasks.discard)

    async def _resume(
        self, claim: object, client: Client, handler: MessageHandlerFn
    ) -> None:
        """Re-read a queued message from Telegram and handle it."""
        from apps.bots.runtime import inbox

        if not isinstance(claim, inbox.Claim):
            return
        with work_scope("telegram.message"):
            chat_id = claim.payload.get("chat_id")
            message_id = claim.payload.get("message_id")
            try:
                message = await client.get_messages(chat_id, message_id)
            except Exception as exc:
                logger.warning(
                    "Telegram inbox: could not re-read message bot=%s chat_id=%s "
                    "message_id=%s: %s: %s",
                    self.bot_name,
                    chat_id,
                    message_id,
                    type(exc).__name__,
                    exc,
                )
                await inbox.fail(claim, exc)
                return
            if message is None or getattr(message, "empty", False):
                logger.warning(
                    "Telegram inbox: queued message is gone (deleted?) bot=%s "
                    "chat_id=%s message_id=%s",
                    self.bot_name,
                    chat_id,
                    message_id,
                )
                await inbox.give_up(claim, "message_unavailable", "failed")
                return
            logger.info(
                "Telegram inbox: resuming message bot=%s chat_id=%s message_id=%s "
                "attempt=%d",
                self.bot_name,
                chat_id,
                message_id,
                claim.attempts,
            )
            await self._run_message(message, handler, claim)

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
            # Kurigram's own catch-up runs inside start() and a failure there
            # (FloodWait, -503, a timestamp loop) would fail startup; it runs
            # in a guarded background task instead (``_catch_up``).
            skip_updates=True,
        )
        self._client = client
        self._started_at = time.time()
        _mark_visible_sends(client)
        self._register_handlers(client)
        self._stop_event = asyncio.Event()

        # Where the last clean stop left off, read before the client connects:
        # live updates arriving during start() cannot move it past the gap.
        snapshot = await asyncio.to_thread(
            _read_session_update_state,
            os.path.join(self.session_dir, f"kurigram_{self.bot_name}.session"),
        )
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
        if snapshot is None:  # no readable session file: second best
            snapshot = await _update_state_snapshot(client)
        me = await client.get_me()
        self._bot_user_id = getattr(me, "id", None)
        self._bot_username = getattr(me, "username", None)

        from apps.bots.common.renderer_registry import register_renderer

        register_renderer(
            self.bot_name,
            KurigramEventRenderer(client, self.bot_name),
        )

        self._running = True
        self._resume_task = asyncio.create_task(
            self._resume_loop(), name=f"telegram-inbox-resume-{self.bot_name}"
        )
        # After get_me/register_renderer, so replayed group messages see the
        # bot's own id when deciding whether they address it.
        self._catchup_task = asyncio.create_task(
            self._catch_up(client, snapshot),
            name=f"telegram-catchup-{self.bot_name}",
        )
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
        if self._resume_task is not None:
            self._resume_task.cancel()  # no new resumes; running ones drain
        catchup = self._catchup_task
        if catchup is not None and not catchup.done():
            # Let it restore storage.save before Client.stop() commits.
            catchup.cancel()
            await asyncio.wait({catchup}, timeout=CATCHUP_CANCEL_WAIT_SECONDS)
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
