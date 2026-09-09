"""Tests for stall-aware Telegram downloads."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from apps.bots.telegram.download_guard import (
    IdleDownloadError,
    download_media_with_idle_guard,
    reset_borrowed_senders,
)


@pytest.mark.asyncio
async def test_download_succeeds_when_progress_keeps_moving() -> None:
    async def download(progress_callback):
        progress_callback(1, 10)
        await asyncio.sleep(0.02)
        progress_callback(10, 10)
        return b"payload"

    data = await download_media_with_idle_guard(
        download,
        idle_timeout_seconds=0.2,
        max_attempts=1,
    )
    assert data == b"payload"


@pytest.mark.asyncio
async def test_download_retries_after_idle_stall() -> None:
    attempts = {"n": 0}

    async def download(progress_callback):
        attempts["n"] += 1
        if attempts["n"] == 1:
            await asyncio.sleep(0.25)
            return b"late"
        progress_callback(1, 1)
        return b"ok"

    reset = AsyncMock()
    reset._borrow_sender_lock = asyncio.Lock()
    reset._borrowed_senders = {1: (object(), AsyncMock())}

    data = await download_media_with_idle_guard(
        download,
        idle_timeout_seconds=0.05,
        max_attempts=2,
        reset_client=reset,
    )
    assert data == b"ok"
    assert attempts["n"] == 2


@pytest.mark.asyncio
async def test_download_raises_after_all_idle_attempts() -> None:
    async def download(_progress_callback):
        await asyncio.sleep(0.2)
        return b"never"

    with pytest.raises(IdleDownloadError):
        await download_media_with_idle_guard(
            download,
            idle_timeout_seconds=0.05,
            max_attempts=2,
        )


def test_reset_borrowed_senders_is_noop() -> None:
    sentinel = (object(), AsyncMock())
    client = AsyncMock()
    client._borrowed_senders = {2: sentinel}

    reset_borrowed_senders(client)

    assert client._borrowed_senders == {2: sentinel}
