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

logger = logging.getLogger(__name__)

ORDERED_TASK_TYPES = frozenset({"transcribe"})
# Only tasks sent shortly before count: an old stuck task must not block.
EARLIER_WINDOW_SECONDS = 600.0
MAX_WAIT_SECONDS = 180.0
POLL_SECONDS = 1.0


async def _earlier_pending(task_uid: str, record: dict) -> int:
    from apps.ai import delivery_ledger

    meta = record.get("meta_data") or {}
    chat_id = meta.get("chat_id")
    mine = float(record.get("submitted_at") or 0)
    if chat_id is None or not mine:
        return 0
    return await delivery_ledger.collection().count_documents(
        {
            "task_uid": {"$ne": task_uid},
            "task_type": record.get("task_type"),
            "delivery_state": "pending",
            "meta_data.chat_id": chat_id,
            "meta_data.message_thread_id": meta.get("message_thread_id"),
            "submitted_at": {"$lt": mine, "$gt": mine - EARLIER_WINDOW_SECONDS},
        }
    )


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
