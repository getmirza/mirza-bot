"""Stall-aware Kurigram media downloads."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

logger = logging.getLogger(__name__)


class IdleDownloadError(TimeoutError):
    """Raised when a Telegram download makes no byte progress for too long."""


async def _cancel_task(work: asyncio.Task) -> None:
    work.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await work


def reset_borrowed_senders(client: object) -> None:
    """No-op for Kurigram; kept for download retry compatibility."""
    del client


async def _one_download_attempt(
    download: Callable[[Callable[[int, int], None]], Awaitable[bytes | None]],
    *,
    idle: float,
    attempt: int,
    attempts: int,
) -> bytes:
    last_progress = time.monotonic()

    def progress(_current: int, _total: int) -> None:
        nonlocal last_progress
        last_progress = time.monotonic()

    async def _run() -> bytes | None:
        return await download(progress)

    work: asyncio.Task[bytes | None] = asyncio.create_task(_run())
    try:
        while True:
            done, _ = await asyncio.wait({work}, timeout=min(5.0, idle))
            if done:
                data = await work
                if not data:
                    raise RuntimeError("empty_telegram_download")  # ruff: ignore[raise-within-try]
                return data
            if time.monotonic() - last_progress >= idle:
                await _cancel_task(work)
                logger.warning(
                    "Telegram download idle for %.0fs (attempt %s/%s)",
                    idle,
                    attempt,
                    attempts,
                )
                raise IdleDownloadError("telegram_download_idle")  # ruff: ignore[raise-within-try]
    except Exception:
        if not work.done():
            await _cancel_task(work)
        raise


async def download_media_with_idle_guard(
    download: Callable[[Callable[[int, int], None]], Awaitable[bytes | None]],
    *,
    idle_timeout_seconds: float,
    max_attempts: int = 3,
    reset_client: object | None = None,
) -> bytes:
    """
    Run ``download(progress_callback)`` and abort attempts that stall.

    Kurigram reports byte progress during ``download_media``; if no bytes
    move for ``idle_timeout_seconds``, the attempt is cancelled and retried.
    """
    idle = float(idle_timeout_seconds)
    if idle <= 0:
        idle = 90.0
    attempts = max(1, int(max_attempts))
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        try:
            return await _one_download_attempt(
                download,
                idle=idle,
                attempt=attempt,
                attempts=attempts,
            )
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Telegram download failed (attempt %s/%s): %s",
                attempt,
                attempts,
                exc,
            )
            if attempt < attempts and reset_client is not None:
                with suppress(Exception):
                    reset_borrowed_senders(reset_client)

    if last_error is None:
        raise IdleDownloadError("telegram_download_failed")
    raise last_error
