"""
State shared by the free-tier question: poller, watchdog, webhook and tap handler.

A credit-short transcription waits for the user's answer (see
callbacks/free_choice). While it waits, the ledger row says
``processing_state == "awaiting_choice"``. A closed question is a settled
delivery: the user got the final message, so no recovery picks it up again.
"""

from __future__ import annotations

import time

# Error code the toolkit sends when the user declined (not a quota code).
DECLINED_CODE = "free_choice_declined"
AWAITING = "awaiting_choice"


def is_declined_report(task_report: str | None) -> bool:
    """Tell whether a toolkit error report is the record of a declined question."""
    return (task_report or "").strip() == DECLINED_CODE


async def is_awaiting(task_uid: str) -> bool:
    """Tell whether the question for this task is open and waiting for a tap."""
    from apps.ai import delivery_ledger

    row = await delivery_ledger.get(task_uid)
    return bool(row and row.get("processing_state") == AWAITING)


async def awaiting_uids(user_id: str | None = None) -> set[str]:
    """Return the tasks whose question is open: they wait on the user, not on us."""
    from apps.ai import delivery_ledger

    return set(
        await delivery_ledger.collection().distinct(
            "task_uid",
            {
                "processing_state": AWAITING,
                "delivery_state": "pending",
                # Accepted but not yet polled: that is our work again.
                "free_choice_answered_at": None,
                **({"user_id": user_id} if user_id else {}),
            },
        )
    )


async def close_declined(task_uid: str, reason: str) -> None:
    """End a question without processing: ledger final, pending record removed."""
    from apps.ai import delivery_ledger, pending_tasks

    await delivery_ledger.note_failed(task_uid, reason)
    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid}, {"$set": {"delivery_state": "delivered"}}
    )
    await pending_tasks.remove(task_uid)


async def restart_clock(task_uid: str, now: float | None = None) -> None:
    """Start the wait clocks again, so time spent in the free queue is not a timeout."""
    from apps.ai import delivery_ledger, pending_tasks

    at = time.time() if now is None else now
    await pending_tasks.restart_clock(task_uid, at)
    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid},
        {"$set": {"submitted_at": at, "free_choice_answered_at": at}},
    )
