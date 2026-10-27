"""Durable delivery state machine. Never infer acceptance from a send attempt."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from uuid import uuid4

import httpx
from pymongo import ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common.models import ActionRequest, MessageLog, TaskDelivery
from utils import background
from utils.prom import REGISTRY, Gauge
from utils.work_scope import work_scope

logger = logging.getLogger(__name__)
RETRY_DELAYS = (5, 30, 120)
LEASE_SECONDS = 300
_active: ContextVar[tuple[str, str] | None] = ContextVar(
    "delivery_receipt", default=None
)
DELIVERY_STATES = (
    "pending",
    "sending",
    "retry",
    "uncertain",
    "escalated",
    "delivered",
    "chained",
)
BACKLOG = REGISTRY.register(
    Gauge(
        "mirza_bot_delivery_backlog",
        "Durable task delivery states.",
        {"state": DELIVERY_STATES},
    )
)
OPEN_CASES = REGISTRY.register(
    Gauge("mirza_bot_feedback_open_cases", "Support cases awaiting resolution.", {})
)
OVERDUE = REGISTRY.register(
    Gauge("mirza_bot_delivery_overdue", "Tasks beyond their absolute deadline.", {})
)

_PROGRESS_PHASE_RANK = {
    "queued": 10,
    "video_audio_extraction": 20,
    "soniox_transcription": 30,
    "structuring": 40,
    "delivery": 50,
}


def collection() -> AsyncCollection:
    """Return the initialized durable ledger collection."""
    return TaskDelivery.get_pymongo_collection()


async def get(task_uid: str) -> dict | None:
    """Read one task without trusting callback metadata."""
    return await collection().find_one({"task_uid": task_uid})


async def advance_progress(task_uid: str, phase: str) -> bool:
    """Persist one strictly-forward phase while final delivery is still pending."""
    rank = _PROGRESS_PHASE_RANK.get(phase)
    if rank is None:
        return False
    result = await collection().update_one(
        {
            "task_uid": task_uid,
            "delivery_state": "sending" if phase == "delivery" else "pending",
            "$or": [
                {"processing_phase_rank": {"$lt": rank}},
                {"processing_phase_rank": {"$exists": False}},
            ],
        },
        {"$set": {"processing_phase": phase, "processing_phase_rank": rank}},
    )
    return result.modified_count == 1


async def register(task_uid: str, task_type: str, user_id: str, meta: dict) -> None:
    """Insert trusted routing once; never overwrite it on callback or retry."""
    with suppress(DuplicateKeyError):
        await TaskDelivery(
            task_uid=task_uid,
            task_type=task_type,
            user_id=user_id,
            meta_data=dict(meta),
            submitted_at=time.time(),
        ).insert()


async def claim(task_uid: str, *, now: float | None = None) -> str | None:
    """Claim one send attempt. An expired send requires reconciliation first."""
    now = time.time() if now is None else now
    await collection().update_one(
        {
            "task_uid": task_uid,
            "delivery_state": "sending",
            "lease_until": {"$lte": now},
        },
        {"$set": {"delivery_state": "uncertain", "failure_type": "worker_interrupted"}},
    )
    token = uuid4().hex
    row = await collection().find_one_and_update(
        {
            "task_uid": task_uid,
            "delivery_state": {"$in": ["pending", "retry"]},
            "retry_at": {"$lte": now},
        },
        {
            "$set": {
                "delivery_state": "sending",
                "lease": token,
                "lease_until": now + LEASE_SECONDS,
            },
            "$inc": {"attempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    return token if row else None


@contextmanager
def sending(task_uid: str, token: str) -> Generator[None]:
    """Bind receipts to this attempt, isolated across concurrent callbacks."""
    context_token = _active.set((task_uid, token))
    try:
        yield
    finally:
        _active.reset(context_token)


def active_task_uid() -> str | None:
    """Give message auditing a stable join key without private content."""
    value = _active.get()
    return value[0] if value else None


async def receipt(task_uid: str, token: str, message_id: object) -> None:
    """Persist a real messenger receipt before subsequent artifact work."""
    if message_id is None:
        raise ValueError("Delivery did not return a message id")
    result = await collection().update_one(
        {"task_uid": task_uid, "lease": token, "delivery_state": "sending"},
        {"$addToSet": {"message_ids": str(message_id)}},
    )
    if result.matched_count != 1:
        raise RuntimeError("Delivery lease no longer belongs to this attempt")


async def note_receipt(message_id: object) -> None:
    """Persist a final-output receipt if a delivery attempt is active."""
    if active := _active.get():
        await receipt(*active, message_id)


async def finish(task_uid: str, token: str) -> None:
    """Mark successful delivery only when at least one real receipt exists."""
    result = await collection().update_one(
        {
            "task_uid": task_uid,
            "lease": token,
            "delivery_state": "sending",
            "message_ids.0": {"$exists": True},
        },
        {"$set": {"delivery_state": "delivered"}},
    )
    if not result.matched_count:
        raise ValueError("A delivery receipt is required")
    row = await get(task_uid)
    key = (row or {}).get("meta_data", {}).get("action_key")
    if key:
        await ActionRequest.get_pymongo_collection().update_one(
            {
                "action_key": key,
                "$or": [
                    {"task_uid": task_uid},
                    {"state": "submitting", "task_uid": None},
                ],
            },
            {"$set": {"state": "done", "task_uid": task_uid}},
        )


def definitely_unsent(exc: BaseException) -> bool:
    """Only explicit pre-send or messenger rejection failures allow resending."""
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return True
    return type(exc).__name__ in {"FloodWait", "ServiceUnavailable", "RetryAfter"}


def ambiguous(exc: BaseException) -> bool:
    """Detect sends whose acceptance cannot safely be inferred."""
    return isinstance(
        exc,
        (
            TimeoutError,
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.ReadError,
            httpx.WriteError,
            ConnectionError,
        ),
    )


async def failed(
    task_uid: str, token: str, exc: BaseException, *, now: float | None = None
) -> None:
    """Schedule bounded retries only when no send could have been accepted."""
    now = time.time() if now is None else now
    row = await get(task_uid)
    if not row or row.get("lease") != token:
        return
    attempts = row["attempts"]
    state, retry_at = "escalated", 0
    if row.get("message_ids") or ambiguous(exc):
        state = "uncertain"
    elif definitely_unsent(exc) and attempts <= len(RETRY_DELAYS):
        state, retry_at = "retry", now + RETRY_DELAYS[attempts - 1]
        wait = getattr(exc, "value", None)
        if isinstance(wait, int | float) and wait > 0:
            retry_at = max(retry_at, now + wait)
    await collection().update_one(
        {"task_uid": task_uid, "lease": token, "delivery_state": "sending"},
        {
            "$set": {
                "delivery_state": state,
                "retry_at": retry_at,
                "failure_type": type(exc).__name__,
            }
        },
    )


async def pending() -> list[dict]:
    """Return provider work even when Redis is unavailable or expired."""
    return await collection().find({"delivery_state": "pending"}).to_list(length=1000)


async def reconcile(task_uid: str) -> bool:
    """Find task-specific audit receipts; do not match by chat or text alone."""
    row = await get(task_uid)
    if not row or row["delivery_state"] != "uncertain":
        return False
    meta = row["meta_data"]
    audit = await MessageLog.find_one({
        "task_uid": task_uid,
        "direction": "outbound",
        "chat_id": str(meta.get("chat_id")),
        "platform": meta.get("platform", "telegram"),
    })
    # A receipt proves at least one send, not that all chunks were delivered.
    if audit and audit.message_id:
        await collection().update_one(
            {"task_uid": task_uid},
            {
                "$addToSet": {"message_ids": str(audit.message_id)},
            },
        )
    return False  # incomplete/ambiguous delivery always needs inspection


async def recover_once() -> None:
    """Retry cached provider results; never resubmit billable processing."""
    from apps.ai.task_poller import _handle_completed_task
    from apps.bots.common import feedback_cases

    now = time.time()
    await collection().update_many(
        {"delivery_state": "sending", "lease_until": {"$lte": now}},
        {"$set": {"delivery_state": "uncertain", "failure_type": "worker_interrupted"}},
    )
    rows = (
        await collection()
        .find({"delivery_state": {"$in": ["retry", "uncertain", "escalated"]}})
        .to_list(length=1000)
    )
    for row in rows:
        if row["delivery_state"] == "retry" and now - row["submitted_at"] > 14400:
            await collection().update_one(
                {"task_uid": row["task_uid"]},
                {
                    "$set": {
                        "delivery_state": "escalated",
                        "failure_type": "delivery_deadline",
                    }
                },
            )
            await feedback_cases.for_task(row)
            continue
        if row["delivery_state"] == "retry" and row["retry_at"] <= now:
            await _handle_completed_task(row)
        elif row["delivery_state"] in {"uncertain", "escalated"}:
            await reconcile(row["task_uid"])
            await feedback_cases.for_task(
                row,
                kind="delivery_uncertain"
                if row["delivery_state"] == "uncertain"
                else "technical",
            )
    await feedback_cases.resolve_ready_once()
    for state in DELIVERY_STATES:
        BACKLOG.set(
            await collection().count_documents({"delivery_state": state}), state=state
        )
    OPEN_CASES.set(
        await feedback_cases.collection().count_documents({
            "status": {"$ne": "resolved"}
        })
    )
    OVERDUE.set(await collection().count_documents({"processing_state": "timeout"}))
    try:
        from apps.bots.common import support

        await support.refresh_metrics()
    except Exception:
        logger.warning("support metrics refresh failed", exc_info=True)


async def _run() -> None:
    while True:
        with work_scope("job.delivery_recovery"):
            try:
                await recover_once()
            except Exception:
                logger.exception("delivery_recovery_failed")
        await asyncio.sleep(5)


_workers: set[asyncio.Task] = set()


def start_delivery_recovery() -> None:
    """Start the supervised recovery loop in the application lifecycle."""
    worker = background.track(asyncio.create_task(_run(), name="delivery-recovery"))
    _workers.add(worker)
    worker.add_done_callback(_workers.discard)
