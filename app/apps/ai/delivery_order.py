"""
Keep voice replies in the order the user sent the voice messages.

Each transcription finishes on its own clock, so a short file used to be
answered before a long one sent earlier. A reply now waits for the earlier
voice tasks of the same chat that are still pending. The wait is capped, so
one stuck task never holds back the later ones.
"""

from __future__ import annotations

import asyncio
import logging
import time

from server.db import get_redis

logger = logging.getLogger(__name__)


class DeliveryHeld(BaseException):
    """
    The poller must leave this task pending and try again next round.

    A BaseException, so the poller's broad `except Exception` handlers (and the
    `pending_tasks.remove` after a delivery) are skipped.
    """


ORDERED_TASK_TYPES = frozenset({"transcribe"})
# Only tasks sent shortly before count: an old stuck task must not block.
EARLIER_WINDOW_SECONDS = 600.0
MAX_WAIT_SECONDS = 180.0
POLL_SECONDS = 1.0
_HOLD_PREFIX = "delivery_order_hold:"


def _media_id(meta: dict) -> int | None:
    # The user's own message id. A reply to an old voice carries that old
    # voice's media id, so the reply's id comes first.
    for key in ("reply_to_message_id", "media_message_id"):
        try:
            return int(meta.get(key))
        except (TypeError, ValueError):
            continue
    return None


def _sent_before(other: dict, other_at: float, meta: dict, mine_at: float) -> bool:
    """
    Say whether `other` was sent before this task.

    The submit time follows the end of the upload, so a short file gets an
    earlier one than a long file sent first. The user's message ids follow the
    order of sending; the submit time is only the fallback.
    """
    a, b = _media_id(other), _media_id(meta)
    if a is not None and b is not None:
        return a < b
    return other_at < mine_at


async def _earlier_pending(task_uid: str, record: dict) -> int:
    from apps.ai import delivery_ledger

    meta = record.get("meta_data") or {}
    chat_id = meta.get("chat_id")
    mine = float(record.get("submitted_at") or 0)
    if chat_id is None or not mine:
        return 0
    col = delivery_ledger.collection()
    query = {
        "task_uid": {"$ne": task_uid},
        "task_type": record.get("task_type"),
        "delivery_state": {"$in": ["pending", "retry"]},
        "meta_data.chat_id": chat_id,
        "meta_data.message_thread_id": meta.get("message_thread_id"),
        "submitted_at": {
            "$gt": mine - EARLIER_WINDOW_SECONDS,
            "$lt": mine + EARLIER_WINDOW_SECONDS,
        },
    }
    fields = {
        "submitted_at": 1,
        "meta_data.reply_to_message_id": 1,
        "meta_data.media_message_id": 1,
    }
    rows = await col.find(query, fields).to_list(length=100)
    return sum(
        _sent_before(
            row.get("meta_data") or {},
            float(row.get("submitted_at") or 0),
            meta,
            mine,
        )
        for row in rows
    )


async def hold_for_poller(task_uid: str, record: dict) -> bool:
    """
    For the poller: True means skip this task now and retry next round.

    The poller handles tasks one after another, so it must never wait inside
    a delivery: that would also hold back the earlier task it is waiting for.
    The first hold time is kept in Redis so the same cap applies.
    """
    if record.get("task_type") not in ORDERED_TASK_TYPES:
        return False
    redis = get_redis()
    if redis is None:
        return False
    try:
        if not await _earlier_pending(task_uid, record):
            return False
        now = time.time()
        key = f"{_HOLD_PREFIX}{task_uid}"
        await redis.set(key, str(now), nx=True, ex=int(MAX_WAIT_SECONDS * 4))
        first = await redis.get(key)
        started = float(first.decode() if isinstance(first, bytes) else first)
        return now - started < MAX_WAIT_SECONDS
    except Exception:
        logger.warning("delivery_order hold failed task=%s", task_uid, exc_info=True)
        return False


async def wait_for_earlier(task_uid: str, record: dict) -> None:
    """Return when no earlier voice task of this chat is pending, or at the cap."""
    if record.get("task_type") not in ORDERED_TASK_TYPES:
        return
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    waited = False
    while True:
        try:
            if not await _earlier_pending(task_uid, record):
                break
        except Exception:
            logger.warning(
                "delivery_order check failed task=%s", task_uid, exc_info=True
            )
            return
        waited = True
        if time.monotonic() >= deadline:
            logger.warning("delivery_order wait capped task=%s", task_uid)
            return
        await asyncio.sleep(POLL_SECONDS)
    if waited:
        logger.info("delivery_order released task=%s after earlier tasks", task_uid)
