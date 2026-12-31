"""Keep the user-facing status message alive during long local waits."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

from apps.bots.common.handler_context import EventRenderer
from apps.bots.common.pricing import with_estimate
from server.config import Settings
from utils.i18n import text

logger = logging.getLogger(__name__)


async def _edit_status(
    renderer: EventRenderer,
    chat_id: int | str,
    message_id: int | str,
    message: str,
) -> None:
    try:
        await renderer.edit_message(chat_id, message_id, message)
    except Exception:
        logger.debug(
            "Status heartbeat edit failed for message %s",
            message_id,
            exc_info=True,
        )


async def _cancel_work(work: asyncio.Task) -> None:
    work.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await work


async def await_with_status_heartbeat[T](
    factory: Callable[[], Awaitable[T]],
    *,
    renderer: EventRenderer,
    chat_id: int | str,
    message_id: int | str,
    locale: str,
    status_key: str = "messages.receiving_file",
    timeout_key: str = "messages.receiving_file_timeout",
    keep_line: str | None = None,
) -> T:
    """
    Await ``factory()`` while editing ``message_id`` every heartbeat interval.

    ``keep_line`` (the upfront duration/cost estimate) stays under every status
    but the last one: after a timeout nothing more is coming.

    Used for phases that happen *before* a Toolkit pending task exists
    (Telegram download, Media upload), when the task poller cannot yet send
    "still processing" updates.
    """
    from apps.bots.runtime.inbox import progress_text

    interval = float(Settings.status_heartbeat_seconds or 30)
    timeout = float(Settings.file_download_timeout_seconds or 7200)
    started = time.monotonic()

    async def _run() -> T:
        return await factory()

    work: asyncio.Task[T] = asyncio.create_task(_run())

    try:
        while True:
            elapsed = time.monotonic() - started
            if elapsed >= timeout:
                await _cancel_work(work)
                await _edit_status(
                    renderer,
                    chat_id,
                    message_id,
                    text(timeout_key, locale=locale),
                )
                break

            wait_for = min(interval, timeout - elapsed)
            done, _ = await asyncio.wait({work}, timeout=wait_for)
            if done:
                return await work

            seconds = max(1, int(time.monotonic() - started))
            with progress_text():
                await _edit_status(
                    renderer,
                    chat_id,
                    message_id,
                    with_estimate(
                        text(status_key, locale=locale, seconds=seconds), keep_line
                    ),
                )
    except Exception:
        if not work.done():
            await _cancel_work(work)
        raise

    raise TimeoutError("file_receive_timeout")
