"""Bot lifecycle: setup Kurigram (Telegram) and telebot (Bale) adapters."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import tomllib
from collections.abc import Awaitable, Callable
from contextlib import suppress
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import ClassVar, cast

import singleton
from pyrogram import Client

from apps.bots.bale.bot import BaleBot
from apps.bots.common.events import CallbackEvent, InlineQueryEvent, MessageEvent
from apps.bots.common.handler import (
    BotRuntimeContext,
    handle_callback_event,
    handle_inline_query_event,
    handle_message_event,
)
from apps.bots.common.handler_context import EventRenderer
from apps.bots.common.owner_text import PLATFORM_FA
from apps.bots.runtime import registry
from apps.bots.telegram.bot import TelegramBot
from apps.bots.telegram.gateway import (
    KurigramEventRenderer,
    KurigramGateway,
)
from server.config import Settings
from server.db import get_redis
from utils import background
from utils.i18n import text

logger = logging.getLogger(__name__)


def app_version() -> str:
    """Return the current app version from package metadata or pyproject.toml."""
    try:
        return version("mirza-bot")
    except PackageNotFoundError:
        pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
        try:
            data = tomllib.loads(pyproject.read_text())
        except OSError:
            return "unknown"
        return str(data.get("project", {}).get("version", "unknown"))


async def _announced_version(bot_name: str) -> str | None:
    """Return the version the owner was last told about (None when unknown)."""
    redis = get_redis()
    if redis is None:
        return None
    try:
        value = await redis.get(f"startup_announced:{bot_name}")
    except Exception:
        logger.warning("startup notice: last version unknown", exc_info=True)
        return None
    return value.decode() if isinstance(value, bytes) else value


async def _remember_version(bot_name: str) -> None:
    if (redis := get_redis()) is not None:
        await redis.set(f"startup_announced:{bot_name}", app_version())


def get_bot(bot_name: str) -> object:
    """Look up a bot instance by its username."""
    return registry.get_by_name(bot_name)


def get_bot_by_route(bot_route: str) -> object:
    """Look up a bot instance by its webhook route."""
    return registry.get_by_route(bot_route)


def _answers(event: MessageEvent | CallbackEvent | InlineQueryEvent) -> bool:
    """Return whether this bot answers the sender (a test bot serves a fixed list)."""
    only = {i.strip() for i in Settings.only_messenger_ids.split(",") if i.strip()}
    return not only or (event.sender is not None and str(event.sender.id) in only)


class BotHandler(metaclass=singleton.Singleton):
    """Singleton orchestrator that sets up Telegram + Bale adapters."""

    is_setup = False
    _runtime_tasks: ClassVar[list[asyncio.Task]] = []
    _blog_task_started: ClassVar[bool] = False
    _stopping: ClassVar[bool] = False
    _gateways: ClassVar[dict[str, KurigramGateway]] = {}

    async def setup(self) -> None:
        """Initialize Telegram (Kurigram) and Bale (telebot) adapters."""
        BotHandler._stopping = False
        if self.is_setup:
            return

        from apps.bots.bale.bot import BaleBot

        telegram = cast(TelegramBot, TelegramBot())
        if TelegramBot.is_configured():
            registry.register(telegram)
            logging.info("Setting up Telegram bot: %s", telegram.me)
            await self._start_telegram_gateway(telegram)
        else:
            logging.warning("Skipping Telegram: TELEGRAM_TOKEN missing")

        bale = cast(BaleBot, BaleBot())
        if BaleBot.is_configured():
            registry.register(bale)
            logging.info("Setting up Bale bot: %s", bale.me)
            await self._setup_bale_bot(bale)
            await self._start_bale_polling()
        else:
            logging.warning("Skipping Bale bot: BALE_BOT_TOKEN missing")

        self.is_setup = True

    async def _setup_bale_bot(self, bot: BaleBot) -> None:
        """Register Bale renderer and set up polling."""
        from apps.bots.bale.bot import BaleBot
        from apps.bots.bale.renderer import BaleEventRenderer
        from apps.bots.common.renderer_registry import register_renderer

        if not isinstance(bot, BaleBot) or not BaleBot.is_configured():
            logging.warning("Skipping Bale bot: not configured")
            return
        if not bot.token:
            logging.warning("Skipping Bale bot %s: token missing", bot.me)
            return

        await bot.resolve_me()
        registry.register(bot)
        register_renderer(bot.me, BaleEventRenderer(bot), platform="bale")
        await self._notify_admin_started(bot.me, "bale-polling", bot=bot)

    def _build_telegram_gateway(self, bot_name: str, token: str) -> KurigramGateway:
        """Construct a fresh KurigramGateway wired to this handler's callbacks."""
        gateway = KurigramGateway(
            bot_name=bot_name,
            api_id=Settings.telegram_api_id,
            api_hash=Settings.telegram_api_hash or "",
            bot_token=token,
        )

        def _make_runtime_context(client: Client) -> BotRuntimeContext:
            from apps.bots.common.message_log import wrap_logging_renderer

            renderer = wrap_logging_renderer(
                KurigramEventRenderer(client, bot_name),
                platform="telegram",
                bot_name=bot_name,
            )
            return BotRuntimeContext(
                bot_name=bot_name,
                platform="telegram",
                renderer=renderer,
                capabilities=gateway.capabilities,
                bot_user_id=gateway._bot_user_id,
                bot_username=gateway._bot_username,
            )

        async def on_message(event: MessageEvent, client: Client) -> None:
            if not _answers(event):
                return
            await handle_message_event(event, _make_runtime_context(client))

        async def on_callback(event: CallbackEvent, client: Client) -> None:
            if not _answers(event):
                return
            await handle_callback_event(event, _make_runtime_context(client))

        async def on_inline_query(
            event: InlineQueryEvent, client: Client
        ) -> None:
            if not _answers(event):
                return
            await handle_inline_query_event(event, _make_runtime_context(client))

        async def on_started(client: Client) -> None:
            from apps.bots.common.renderer_registry import register_renderer

            context = _make_runtime_context(client)
            register_renderer(bot_name, context.renderer)
            if not self._blog_task_started:
                from apps.bots.blog_automation import start as start_blog_automation

                task = start_blog_automation(context.renderer)
                if task:
                    task.add_done_callback(self._log_runtime_task_result)
                    self._runtime_tasks.append(task)
                    self._blog_task_started = True
            await self._notify_admin_started(
                bot_name,
                "kurigram",
                renderer=context.renderer,
            )

        gateway.on_message(on_message)
        gateway.on_callback(on_callback)
        gateway.on_inline_query(on_inline_query)
        gateway.on_started(on_started)
        return gateway

    _MAX_QUICK_RETRIES: ClassVar[int] = 5
    _QUICK_RETRY_WINDOW_SECONDS: ClassVar[float] = 300.0
    _RETRY_BACKOFF_SECONDS: ClassVar[float] = 10.0
    _SESSION_LOCK_RETRIES: ClassVar[int] = 3
    _SESSION_LOCK_BACKOFF_SECONDS: ClassVar[float] = 5.0

    async def _supervise_telegram_gateway(self, bot_name: str, token: str) -> None:
        """
        Keep a Telegram gateway alive, restarting just the gateway on failure.

        A gateway ending -- for any reason, including a clean return with
        no exception -- means that platform's Telegram support is
        silently dead until something restarts it. Rebuilding just this gateway
        (a fresh KurigramGateway + Client) is far cheaper than a full
        container restart and doesn't interrupt Bale/the web server/the
        task poller running in the same process. Only escalate to a full
        process exit (letting `restart: unless-stopped` handle it, the
        same recovery a human restarting the container by hand would do)
        if restarts keep failing in a tight loop -- that points at
        something a simple reconnect won't fix (e.g. a corrupted session).
        """
        failure_times: list[float] = []
        session_lock_failures = 0
        while not BotHandler._stopping:
            gateway = self._build_telegram_gateway(bot_name, token)
            BotHandler._gateways[bot_name] = gateway
            try:
                await gateway.start()
                session_lock_failures = 0
                if BotHandler._stopping:
                    logging.info("Kurigram gateway for %s stopped", bot_name)
                    return
                logging.error(
                    "Kurigram gateway for %s ended without an exception", bot_name
                )
            except Exception as exc:
                error_text = str(exc).lower()
                is_session_lock = (
                    type(exc).__name__ == "OperationalError"
                    and "database is locked" in error_text
                )
                if is_session_lock:
                    session_lock_failures += 1
                    logging.warning(
                        "Telegram session database is locked for %s "
                        "(attempt %d/%d); retrying the same session after %ds",
                        bot_name,
                        session_lock_failures,
                        self._SESSION_LOCK_RETRIES,
                        self._SESSION_LOCK_BACKOFF_SECONDS,
                    )
                    if session_lock_failures <= self._SESSION_LOCK_RETRIES:
                        with suppress(Exception):
                            await gateway.stop()
                        await asyncio.sleep(self._SESSION_LOCK_BACKOFF_SECONDS)
                        continue
                    logging.exception(
                        "Telegram session remained locked for %s after %d retries",
                        bot_name,
                        self._SESSION_LOCK_RETRIES,
                    )
                    session_lock_failures = 0
                else:
                    session_lock_failures = 0
                logging.exception("Kurigram gateway for %s crashed", bot_name)

            now = time.monotonic()
            failure_times.append(now)
            failure_times[:] = [
                t for t in failure_times if now - t < self._QUICK_RETRY_WINDOW_SECONDS
            ]
            if len(failure_times) >= self._MAX_QUICK_RETRIES:
                logging.critical(
                    "Kurigram gateway for %s failed %d times within %ds -- "
                    "exiting process for a clean restart (see restart: "
                    "unless-stopped)",
                    bot_name,
                    len(failure_times),
                    self._QUICK_RETRY_WINDOW_SECONDS,
                )
                os._exit(1)

            logging.warning(
                "Restarting Kurigram gateway for %s in %ds",
                bot_name,
                self._RETRY_BACKOFF_SECONDS,
            )
            await asyncio.sleep(self._RETRY_BACKOFF_SECONDS)

    async def _start_telegram_gateway(self, bot: object) -> None:
        """Start a supervised Kurigram gateway for a Telegram bot."""
        token = getattr(bot, "token", None)
        bot_name = getattr(bot, "me", "telegram")
        if not token:
            logging.warning(
                "Skipping Kurigram gateway for %s: TELEGRAM_TOKEN missing",
                bot_name,
            )
            return
        if not Settings.telegram_api_id or not Settings.telegram_api_hash:
            logging.warning(
                "Skipping Kurigram gateway for %s: TELEGRAM_API_ID/API_HASH missing",
                bot_name,
            )
            return

        task = asyncio.create_task(
            self._supervise_telegram_gateway(bot_name, token),
            name=f"kurigram-{bot_name}",
        )
        task.add_done_callback(self._log_runtime_task_result)
        self._runtime_tasks.append(task)
        logging.info("Started supervised Kurigram gateway task for %s", bot_name)

    @staticmethod
    def _log_runtime_task_result(task: asyncio.Task) -> None:
        """Log unexpected background runtime task failures."""
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logging.exception("Runtime task failed: %s", task.get_name())
        else:
            if BotHandler._stopping:
                logging.info("Runtime task stopped: %s", task.get_name())
                return
            logging.error("Runtime task ended unexpectedly: %s", task.get_name())

    async def shutdown(self, budget: float) -> None:
        """
        Stop the bot runtime within ``budget`` seconds (lifespan shutdown).

        Intake stops first (Telegram clients, Bale long-poll, blog loop), then
        in-flight Bale updates get the rest of the budget to finish; whatever
        is still running is cancelled and logged by name. A cut Bale update or
        Telegram message is queued again in the durable inbox
        (``apps.bots.runtime.inbox``) and resumed after the restart, unless
        the user already got a reply from it (then it is reported, never
        replayed); a cut Telegram callback is not replayed. Messenger clients
        are closed later by ``close_clients``, after the job loops stopped.
        """
        from apps.bots.bale import routes as bale_routes
        from apps.bots.runtime import poller

        logging.info("Shutdown: stopping bot runtime (budget %.1fs)", budget)
        BotHandler._stopping = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(budget, 0.0)
        gateways = list(BotHandler._gateways.values())
        if gateways:
            # Client.stop() waits for the handlers pyrogram is running.
            stops = asyncio.gather(
                *(gateway.stop() for gateway in gateways), return_exceptions=True
            )
            try:
                await asyncio.wait_for(stops, max(deadline - loop.time(), 0.0))
            except TimeoutError:
                logging.warning(
                    "Shutdown: Kurigram gateways did not stop within %.1fs", budget
                )
        await background.cancel_tasks(
            self._runtime_tasks,
            within=max(deadline - loop.time(), 0.0),
            label="bot runtime tasks",
        )
        await background.drain_tasks(
            poller._background_tasks
            | bale_routes._background_tasks
            | _resume_tasks_of(gateways),
            within=max(deadline - loop.time(), 0.0),
            label="in-flight Bale updates and resumed Telegram messages",
        )

    async def close_clients(self) -> None:
        """Close messenger HTTP sessions (telebot keeps one aiohttp session)."""
        from apps.bots.bale.bot import close_http_sessions

        try:
            await close_http_sessions()
        except Exception:
            logging.exception("Shutdown: failed to close Bale HTTP sessions")

    async def _notify_admin_started(
        self,
        bot_name: str,
        runtime: str,
        bot: object | None = None,
        renderer: EventRenderer | None = None,
    ) -> None:
        if not Settings.admin_chat_id:
            return

        platform = "bale" if getattr(bot, "bot_type", None) == "bale" else "telegram"
        message_text = text(
            "messages.startup_admin",
            platform=PLATFORM_FA[platform],
            version=app_version(),
        )
        chat_id: int | str | None
        if bot is not None and getattr(bot, "bot_type", None) == "bale":
            chat_id = Settings.bale_admin_chat_id or Settings.admin_chat_id
        else:
            chat_id = Settings.admin_chat_id
        if isinstance(chat_id, str) and chat_id.isdecimal():
            chat_id = int(chat_id)
        if await _announced_version(bot_name) == app_version():
            logging.info("%s restarted on the same version (%s)", bot_name, runtime)
            return
        try:
            if renderer:
                await asyncio.wait_for(
                    renderer.send_text(chat_id, message_text), timeout=10
                )
            elif bot is not None and hasattr(bot, "send_message"):
                send_message = cast(
                    Callable[..., Awaitable[object]],
                    bot.send_message,
                )
                await asyncio.wait_for(
                    send_message(chat_id, message_text), timeout=10
                )
            await _remember_version(bot_name)
            logging.info("Sent startup notification to admin for %s", bot_name)
        except Exception:
            logging.exception("Failed to send startup notification to admin")

    async def _start_bale_polling(self) -> None:
        from apps.bots.runtime.poller import start_bale_polling

        logging.info(
            "Starting Bale polling (interval=%.1fs)",
            Settings.polling_interval_seconds,
        )
        task = start_bale_polling(Settings.polling_interval_seconds)
        task.add_done_callback(self._log_runtime_task_result)
        self._runtime_tasks.append(task)


def _resume_tasks_of(gateways: list[KurigramGateway]) -> set[asyncio.Task]:
    """Telegram messages being resumed from the inbox (drained like Bale's)."""
    tasks: set[asyncio.Task] = set()
    for gateway in gateways:
        resumed = getattr(gateway, "resume_tasks", None)
        if isinstance(resumed, set):
            tasks |= resumed
    return tasks
