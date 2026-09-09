"""Keep the messenger typing indicator alive during long work."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import typing_keepalive as tk


@pytest.fixture(autouse=True)
def _reset_typing_sessions() -> None:
    tk.reset_for_tests()
    yield
    tk.reset_for_tests()


@pytest.mark.asyncio
async def test_keep_typing_sends_immediately_then_repeats() -> None:
    renderer = AsyncMock()
    calls = 0

    async def send_typing(_chat_id: int | str) -> None:
        nonlocal calls
        calls += 1

    renderer.send_typing = AsyncMock(side_effect=send_typing)

    with patch("apps.bots.common.typing_keepalive.Settings") as settings:
        settings.typing_keepalive_seconds = 0.03
        async with tk.keep_typing(renderer, 100, bot_name="bot"):
            await asyncio.sleep(0.08)

    assert calls >= 2
    await asyncio.sleep(0.05)
    after_stop = calls
    await asyncio.sleep(0.08)
    assert calls == after_stop


@pytest.mark.asyncio
async def test_keep_typing_swallows_send_errors() -> None:
    renderer = AsyncMock()
    renderer.send_typing = AsyncMock(side_effect=RuntimeError("offline"))

    with patch("apps.bots.common.typing_keepalive.Settings") as settings:
        settings.typing_keepalive_seconds = 0.02
        async with tk.keep_typing(renderer, 7, bot_name="bot"):
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_refcount_keeps_loop_until_last_release() -> None:
    renderer = AsyncMock()
    calls = 0

    async def send_typing(_chat_id: int | str) -> None:
        nonlocal calls
        calls += 1

    renderer.send_typing = AsyncMock(side_effect=send_typing)

    with patch("apps.bots.common.typing_keepalive.Settings") as settings:
        settings.typing_keepalive_seconds = 0.03
        await tk.acquire_typing(renderer, 1, bot_name="bot")
        await tk.acquire_typing(renderer, 1, bot_name="bot")
        await tk.release_typing(1, bot_name="bot")
        mid = calls
        await asyncio.sleep(0.08)
        assert calls > mid
        await tk.release_typing(1, bot_name="bot")
        after = calls
        await asyncio.sleep(0.08)
        assert calls == after


@pytest.mark.asyncio
async def test_acquire_for_task_uses_registered_renderer() -> None:
    renderer = AsyncMock()
    renderer.send_typing = AsyncMock()
    with (
        patch("apps.bots.common.typing_keepalive.Settings") as settings,
        patch(
            "apps.bots.common.typing_keepalive.get_renderer",
            return_value=renderer,
        ),
    ):
        settings.typing_keepalive_seconds = 0.05
        await tk.acquire_for_task(
            "task-1",
            {"bot_name": "mirza", "chat_id": 42},
        )
        renderer.send_typing.assert_awaited()
        await tk.release_for_task("task-1")


@pytest.mark.asyncio
async def test_acquire_for_task_skips_without_meta_or_renderer() -> None:
    await tk.acquire_for_task("task-x", None)
    await tk.acquire_for_task("task-y", {"chat_id": 1})
    with patch(
        "apps.bots.common.typing_keepalive.get_renderer",
        return_value=None,
    ):
        await tk.acquire_for_task(
            "task-z",
            {"bot_name": "mirza", "chat_id": 9},
        )
    await tk.release_for_task("missing")
