"""
Long-lived background tasks: keep a reference, stop them with a bounded wait.

Pollers and watchdogs started from the app lifespan are tracked here so the
lifespan shutdown can stop them cooperatively (cancel at their next await)
instead of leaving ``asyncio.run`` to destroy them after the server returned.
Whatever does not stop in time is logged by name, so a cut job is visible.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

logger = logging.getLogger(__name__)

_tracked: set[asyncio.Task] = set()
# A cancelled task still needs a few loop turns (its cleanup awaits) to end.
# With the shutdown budget used up, a zero wait would report every loop as
# stuck, so a cancel always gets at least this long.
CANCEL_GRACE_SECONDS = 0.5


def track(task: asyncio.Task) -> asyncio.Task:
    """Keep a strong reference to ``task`` until it finishes; return it."""
    _tracked.add(task)
    task.add_done_callback(_tracked.discard)
    return task


def tracked() -> set[asyncio.Task]:
    """Return the tracked tasks that are still running."""
    return {task for task in _tracked if not task.done()}


def _names(tasks: Iterable[asyncio.Task]) -> str:
    return ", ".join(sorted(task.get_name() for task in tasks))


async def cancel_tasks(
    tasks: Iterable[asyncio.Task], *, within: float, label: str
) -> set[asyncio.Task]:
    """
    Cancel ``tasks``, wait up to ``within`` seconds; return those still running.

    The wait is never shorter than ``CANCEL_GRACE_SECONDS``.
    """
    pending = {task for task in tasks if not task.done()}
    if not pending:
        return set()
    for task in pending:
        task.cancel()
    wait = max(within, CANCEL_GRACE_SECONDS)
    _, still = await asyncio.wait(pending, timeout=wait)
    if still:
        logger.warning(
            "Shutdown: %d %s still running after %.1fs: %s",
            len(still),
            label,
            wait,
            _names(still),
        )
    return still


async def drain_tasks(
    tasks: Iterable[asyncio.Task], *, within: float, label: str
) -> set[asyncio.Task]:
    """
    Let in-flight ``tasks`` finish within ``within`` seconds, then cancel the rest.

    Returns the tasks that had to be cancelled (each one is interrupted work).
    """
    pending = {task for task in tasks if not task.done()}
    if not pending:
        return set()
    logger.info("Shutdown: waiting up to %.1fs for %d %s", within, len(pending), label)
    _, still = await asyncio.wait(pending, timeout=max(within, 0.0))
    if not still:
        return set()
    logger.warning(
        "Shutdown: cancelling %d %s still running after %.1fs: %s",
        len(still),
        label,
        within,
        _names(still),
    )
    for task in still:
        task.cancel()
    await asyncio.wait(still, timeout=1.0)
    return still


async def stop_tracked(within: float) -> set[asyncio.Task]:
    """Cancel every tracked background loop with one bounded wait."""
    return await cancel_tasks(tracked(), within=within, label="background loops")
