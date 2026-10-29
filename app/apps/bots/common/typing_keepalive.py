"""
Keep the user-facing typing indicator alive until long work finishes.

Telegram/Bale typing actions expire after a few seconds, so a single
``send_typing`` at handler start disappears during OCR, convert, or chat.
This module sends typing immediately, then every few seconds, until the
matching release (in-request context manager, or pending-task completion).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Protocol

from apps.bots.common.renderer_registry import get_renderer
from server.config import Settings

logger = logging.getLogger(__name__)


class TypingRenderer(Protocol):
    """Outbound typing indicator shared by BotRenderer and EventRenderer."""

    async def send_typing(self, chat_id: int | str) -> None:
        """Show a typing indicator in the chat."""
        ...


TYPING_INTERVAL_SECONDS = float(
    getattr(Settings, "typing_keepalive_seconds", None) or 3
)


@dataclass
class _TypingSession:
    renderer: TypingRenderer
    chat_id: int | str
    refs: int = 1
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None


_sessions: dict[tuple[str, str], _TypingSession] = {}
_task_keys: dict[str, tuple[str, str]] = {}
_task_timers: dict[str, asyncio.TimerHandle] = {}
TASK_TYPING_MAX_SECONDS = 180.0


def reset_for_tests() -> None:
    """Drop in-memory typing loops (test isolation)."""
    for session in list(_sessions.values()):
        session.stop.set()
        if session.task is not None:
            session.task.cancel()
    _sessions.clear()
    _task_keys.clear()
    for timer in _task_timers.values():
        timer.cancel()
    _task_timers.clear()


def _session_key(bot_name: str | None, chat_id: int | str) -> tuple[str, str]:
    return (bot_name or "", str(chat_id))


def _interval() -> float:
    return float(
        getattr(Settings, "typing_keepalive_seconds", None) or TYPING_INTERVAL_SECONDS
    )


async def _send_typing(renderer: TypingRenderer, chat_id: int | str) -> None:
    try:
        await renderer.send_typing(chat_id)
    except Exception:
        logger.debug("Typing keepalive failed for chat_id=%s", chat_id, exc_info=True)


async def _loop(session: _TypingSession) -> None:
    interval = max(0.05, _interval())
    while not session.stop.is_set():
        try:
            await asyncio.wait_for(session.stop.wait(), timeout=interval)
        except TimeoutError:
            await _send_typing(session.renderer, session.chat_id)
        else:
            return


async def acquire_typing(
    renderer: TypingRenderer,
    chat_id: int | str,
    *,
    bot_name: str | None = None,
) -> None:
    """Start or join a typing loop for this chat."""
    key = _session_key(bot_name, chat_id)
    existing = _sessions.get(key)
    if existing is not None:
        existing.refs += 1
        return

    session = _TypingSession(renderer=renderer, chat_id=chat_id)
    _sessions[key] = session
    await _send_typing(renderer, chat_id)
    session.task = asyncio.create_task(
        _loop(session),
        name=f"typing-keepalive:{key[0]}:{key[1]}",
    )


async def release_typing(
    chat_id: int | str,
    *,
    bot_name: str | None = None,
) -> None:
    """Leave a typing loop; stop it when the last waiter is gone."""
    key = _session_key(bot_name, chat_id)
    session = _sessions.get(key)
    if session is None:
        return
    session.refs -= 1
    if session.refs > 0:
        return
    session.stop.set()
    task = session.task
    _sessions.pop(key, None)
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


@asynccontextmanager
async def keep_typing(
    renderer: TypingRenderer,
    chat_id: int | str,
    *,
    bot_name: str | None = None,
) -> AsyncIterator[None]:
    """Send typing until the wrapped awaitable finishes."""
    await acquire_typing(renderer, chat_id, bot_name=bot_name)
    try:
        yield
    finally:
        await release_typing(chat_id, bot_name=bot_name)


async def acquire_for_task(task_uid: str, meta_data: dict | None) -> None:
    """Keep typing for a background Toolkit task until ``release_for_task``."""
    if not meta_data:
        return
    bot_name = meta_data.get("bot_name")
    chat_id = meta_data.get("chat_id")
    if not isinstance(bot_name, str) or not bot_name or chat_id is None:
        return
    if not isinstance(chat_id, (int, str)) or chat_id == "":
        return
    renderer = get_renderer(bot_name)
    if renderer is None:
        return
    if task_uid in _task_keys:
        return
    await acquire_typing(renderer, chat_id, bot_name=bot_name)
    _task_keys[task_uid] = _session_key(bot_name, chat_id)
    # «typing…» is for the first minutes; after that the progress message
    # speaks. Without a cap a lost task kept Bale showing typing for 45+
    # minutes (2026-10-29).
    timer = asyncio.get_running_loop().call_later(
        TASK_TYPING_MAX_SECONDS,
        lambda: asyncio.ensure_future(release_for_task(task_uid)),
    )
    _task_timers[task_uid] = timer


async def release_stale_tasks(live_task_uids: set[str]) -> None:
    """Stop typing for tasks that are no longer pending (removed elsewhere)."""
    for task_uid in [uid for uid in _task_keys if uid not in live_task_uids]:
        await release_for_task(task_uid)


async def release_for_task(task_uid: str) -> None:
    """Stop typing started by ``acquire_for_task``."""
    timer = _task_timers.pop(task_uid, None)
    if timer is not None:
        timer.cancel()
    key = _task_keys.pop(task_uid, None)
    if key is None:
        return
    bot_name, chat_id = key
    await release_typing(chat_id, bot_name=bot_name or None)
