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
# A send whose outcome is unknown (timeout, crash mid-send) is resent once,
# after this delay, from the cached result. A rare duplicate message is
# acceptable; a missing result is not.
UNCERTAIN_RESENDS = 1
UNCERTAIN_RESEND_DELAY = 30
# The resend gets its own window, independent of the 4 h submission deadline,
# so a row found uncertain later still gets its result once.
UNCERTAIN_RESEND_WINDOW = 3600
# Rows older than this are not resent automatically; they escalate instead.
UNCERTAIN_RESEND_MAX_AGE = 7 * 24 * 3600
SUBMISSION_DEADLINE = 14400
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
    # The user blocked the bot: held until they write again (blocked.py).
    "unreachable",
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
UNRESOLVED_FAILURES = REGISTRY.register(
    Gauge(
        "mirza_bot_unresolved_failures",
        "Failed requests whose user has not received a result yet.",
        {},
    )
)
OVERDUE = REGISTRY.register(
    Gauge("mirza_bot_delivery_overdue", "Tasks beyond their absolute deadline.", {})
)

_PROGRESS_PHASE_RANK = {
    "queued": 10,
    "video_audio_extraction": 20,
    "soniox_transcription": 30,
    "economy_transcription": 30,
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
    from apps.ai import task_case

    with suppress(DuplicateKeyError):
        await TaskDelivery(
            task_uid=task_uid,
            task_type=task_type,
            user_id=user_id,
            meta_data=dict(meta),
            submitted_at=time.time(),
            **task_case.ledger_fields(task_type, meta),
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


async def mark_replaced(task_uid: str, new_uid: str) -> None:
    """Hand delivery to the task that replaced a lost one (never resent)."""
    await collection().update_one(
        {"task_uid": task_uid},
        {
            "$set": {
                "delivery_state": "chained",
                "processing_state": "replaced",
                "replaced_by": new_uid,
            }
        },
    )


async def note_failed(task_uid: str, reason: str) -> None:
    """
    Record that the task failed, whatever happens to the error notice.

    ``delivery_state`` says whether the user got a final message; ``outcome``
    says whether that message was the result. Without it, an error notice
    that reached the user counts as a successful delivery in every report.
    """
    await collection().update_one(
        {"task_uid": task_uid},
        {"$set": {"outcome": "failed", "failure_reason": reason[:120]}},
    )
    _event(await get(task_uid), "task.failed", "fail", reason)


async def recent_failures(
    platform: str, chat_id: int | str, *, limit: int = 3
) -> list[str]:
    """«file: cause» of this chat's requests that failed in the last day."""
    from apps.ai.needs_report import _REASON_FA

    ids: list = [str(chat_id)]
    with suppress(ValueError):
        ids.append(int(chat_id))
    try:
        async with asyncio.timeout(2):
            rows = await (
                collection()
                .find({
                    "outcome": "failed",
                    "meta_data.platform": platform,
                    "meta_data.chat_id": {"$in": ids},
                    "submitted_at": {"$gte": time.time() - 24 * 3600},
                })
                .sort("submitted_at", -1)
                .limit(10 * limit)
                .to_list(length=10 * limit)
            )
            # A request replayed after a top-up is no longer stopped: drop it.
            replayed = {
                row["meta_data"].get("retry_of")
                for row in await collection()
                .find({"meta_data.retry_of": {"$in": [r["task_uid"] for r in rows]}})
                .to_list(length=None)
            }
        rows = [r for r in rows if r["task_uid"] not in replayed][:limit]
    except Exception:
        logger.warning("recent failures lookup unavailable", exc_info=True)
        return []
    lines = []
    for row in rows:
        meta = row.get("meta_data") or {}
        name = " ".join(str(meta.get("file_name_hint") or row["task_type"]).split())
        reason = str(row.get("failure_reason") or "processing_error")
        lines.append(f"{name[:80]}: {_REASON_FA.get(reason, reason)}")
    return lines


def _event(row: dict | None, step: str, status: str, detail: object = None) -> None:
    """Add a delivery step to the request's event log (never raises)."""
    from apps.ai import request_events

    if not row:
        return
    meta = row.get("meta_data") or {}
    request_events.emit(
        step,
        status=status,
        refs=[f"task:{row.get('task_uid')}"],
        trace_id=meta.get("trace_id"),
        detail=detail,
    )


async def note_part(index: int, total: int, message_id: object) -> None:
    """
    Record that part ``index`` of a ``total``-part result was accepted.

    A result sent as several messages records each accepted part, so a later
    resend can skip exactly those parts.
    """
    active = _active.get()
    if not active:
        return
    if message_id is None:
        raise ValueError("Delivery did not return a message id")
    task_uid, token = active
    result = await collection().update_one(
        {"task_uid": task_uid, "lease": token, "delivery_state": "sending"},
        {
            "$set": {f"parts.{index}": str(message_id), "parts_total": total},
            "$addToSet": {"message_ids": str(message_id)},
        },
    )
    if result.matched_count != 1:
        raise RuntimeError("Delivery lease no longer belongs to this attempt")


async def note_unreachable() -> None:
    """Flag the send in progress: it failed because the user blocked the bot."""
    active = _active.get()
    if not active:
        return
    task_uid, token = active
    await collection().update_one(
        {"task_uid": task_uid, "lease": token},
        {"$set": {"recipient_unreachable": True}},
    )


async def note_ambiguous_send(kind: str, exc: BaseException) -> None:
    """
    Record a send that may have arrived although no answer came back.

    Delivery then continues with the fallback, so the user may see the result
    twice; this record is what explains such a duplicate later.
    """
    active = _active.get()
    if not active:
        return
    task_uid, token = active
    await collection().update_one(
        {"task_uid": task_uid, "lease": token, "delivery_state": "sending"},
        {
            "$push": {
                "ambiguous_sends": {
                    "kind": kind,
                    "error": type(exc).__name__,
                    "at": time.time(),
                }
            }
        },
    )


async def confirmed_parts(total: int) -> dict[int, str]:
    """
    Parts of the active delivery already accepted in an earlier attempt.

    Only trusted when the earlier attempt split the result the same way;
    otherwise nothing is skipped (a duplicate beats a gap).
    """
    active = _active.get()
    if not active:
        return {}
    row = await get(active[0])
    if not row or row.get("parts_total") != total:
        return {}
    parts = row.get("parts") or {}
    return {
        int(index): str(message_id)
        for index, message_id in parts.items()
        if str(index).isdigit() and int(index) < total and message_id
    }


async def _mark_action_done(row: dict | None, task_uid: str) -> None:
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
    await _mark_action_done(row, task_uid)
    failed_task = (row or {}).get("outcome") == "failed"
    _event(
        row,
        "delivery.done",
        "fail" if failed_task else "ok",
        f"parts={len((row or {}).get('message_ids') or [])}"
        + (" (failure notice)" if failed_task else ""),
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
    from apps.bots.common.unreachable import is_user_unreachable

    now = time.time() if now is None else now
    row = await get(task_uid)
    if not row or row.get("lease") != token:
        return
    if is_user_unreachable(exc) or row.get("recipient_unreachable"):
        await _hold_unreachable(row, token, exc)
        return
    attempts = row["attempts"]
    state, retry_at = "escalated", 0
    # With per-part receipts, a definite rejection of a later part is safe to
    # retry: only the parts without a receipt are sent again.
    parts_retry = bool(row.get("parts_total")) and definitely_unsent(exc)
    if ambiguous(exc) or (row.get("message_ids") and not parts_retry):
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
    _event(
        row,
        f"delivery.{state}",
        "info" if state == "retry" else "fail",
        f"{type(exc).__name__} attempt={attempts}",
    )


async def _hold_unreachable(row: dict, token: str, exc: BaseException) -> None:
    """
    Hold a row whose user blocked the bot: no retry and no new case.

    Retrying cannot succeed and opened a new case on every attempt
    (2026-11-06). blocked.py records the block, refunds an undelivered
    result and resends it when the user writes again.
    """
    from apps.bots.common import blocked

    result = await collection().update_one(
        {"task_uid": row["task_uid"], "lease": token, "delivery_state": "sending"},
        {
            "$set": {
                "delivery_state": blocked.STATE,
                "retry_at": 0,
                "failure_type": type(exc).__name__,
                "recipient_unreachable": True,
                "user_returned_at": None,
            }
        },
    )
    if not result.modified_count:
        return
    _event(row, "delivery.unreachable", "fail", "user blocked the bot")
    try:
        await blocked.on_unreachable(row)
    except Exception:
        logger.exception("blocked_user_settle_failed task=%s", row["task_uid"])


async def pending() -> list[dict]:
    """Return provider work even when Redis is unavailable or expired."""
    return await collection().find({"delivery_state": "pending"}).to_list(length=1000)


def _status_message_ids(row: dict) -> set[str]:
    """
    Return the "processing..." message ids of a completed task (not results).

    Progress edits of that message are audited under the task, so an audit row
    for it proves nothing about the result. Error notices and blog publishing
    legitimately use it as their receipt, so it is excluded only for results.
    """
    meta = row.get("meta_data") or {}
    if row.get("processing_state") != "completed" or meta.get("blog_publish"):
        return set()
    status = meta.get("message_id")
    return {str(status)} if status not in (None, "") else set()


def missing_parts(row: dict) -> list[int]:
    """
    Parts of the result with no confirmed receipt; empty means all delivered.

    Rows with per-part receipts are exact. Older rows only have
    ``message_ids``; the result path sends one message (rich or HTML) or one
    file, so one genuine result receipt means the result was accepted, and
    none means nothing was confirmed and the whole result is missing.
    """
    total = int(row.get("parts_total") or 0)
    if total:
        parts = row.get("parts") or {}
        return [index for index in range(total) if not parts.get(str(index))]
    receipts = set(row.get("message_ids") or ()) - _status_message_ids(row)
    return [] if receipts else [0]


async def reconcile(task_uid: str) -> bool:
    """
    Settle an uncertain row from task-specific audit receipts.

    Matches by task, never by chat or text alone, and ignores edits of the
    task's own status message. True when every part is confirmed and the row
    is now delivered.
    """
    row = await get(task_uid)
    if not row or row["delivery_state"] != "uncertain":
        return False
    meta = row["meta_data"]
    query = {
        "task_uid": task_uid,
        "direction": "outbound",
        "chat_id": str(meta.get("chat_id")),
        "platform": meta.get("platform", "telegram"),
    }
    if status := _status_message_ids(row):
        query["message_id"] = {"$nin": sorted(status)}
    audit = await MessageLog.find_one(query)
    if audit and audit.message_id:
        await collection().update_one(
            {"task_uid": task_uid},
            {"$addToSet": {"message_ids": str(audit.message_id)}},
        )
        row = await get(task_uid) or row
    if missing_parts(row):
        return False
    result = await collection().update_one(
        {"task_uid": task_uid, "delivery_state": "uncertain"},
        {"$set": {"delivery_state": "delivered"}},
    )
    if result.modified_count:
        await _mark_action_done(row, task_uid)
        logger.info("delivery_reconciled task=%s", task_uid)
        from apps.bots.agent import waiting

        await waiting.run_for_task(task_uid)
    return bool(result.modified_count)


async def _retry_unconfirmed_once(row: dict, now: float) -> bool:
    """
    Give an escalated, unconfirmed delivery one more try with the rich fallback.

    Rows escalated as ``delivery_unconfirmed`` before the rich fallback existed
    (their rich send timed out twice and nothing followed) never tried the
    fallback. They get exactly one more resend from the cached result. Rows
    whose attempt already fell back (an ``ambiguous_sends`` entry for "rich")
    stay escalated.
    """
    if (
        row.get("failure_type") != "delivery_unconfirmed"
        or row.get("processing_state") != "completed"
        or not row.get("prepared_artifact_id")
        or int(row.get("fallback_resends") or 0) >= 1
        or any(s.get("kind") == "rich" for s in row.get("ambiguous_sends") or ())
        or now - float(row.get("submitted_at") or 0) > UNCERTAIN_RESEND_MAX_AGE
    ):
        return False
    result = await collection().update_one(
        {
            "task_uid": row["task_uid"],
            "delivery_state": "escalated",
            "failure_type": "delivery_unconfirmed",
            "fallback_resends": {"$in": [0, None]},
        },
        {
            "$set": {
                "delivery_state": "retry",
                "retry_at": now + UNCERTAIN_RESEND_DELAY,
                "retry_deadline": now + UNCERTAIN_RESEND_WINDOW,
                "fallback_resends": 1,
            }
        },
    )
    if result.modified_count:
        logger.warning("delivery_fallback_resend task=%s", row["task_uid"])
    return bool(result.modified_count)


async def _recover_uncertain(row: dict, now: float) -> str:
    """
    Settle one uncertain row: delivered, one resend of missing parts, or escalated.

    The resend reuses the cached result through the normal retry path, so no
    billable processing is submitted again.
    """
    from apps.bots.common import feedback_cases

    task_uid = row["task_uid"]
    if await reconcile(task_uid):
        return "delivered"
    row = await get(task_uid) or row
    if row["delivery_state"] != "uncertain":
        return row["delivery_state"]
    resendable = (
        row.get("processing_state") == "completed"
        and int(row.get("uncertain_resends") or 0) < UNCERTAIN_RESENDS
        and now - float(row.get("submitted_at") or 0) <= UNCERTAIN_RESEND_MAX_AGE
    )
    if resendable:
        update: dict = {
            "$set": {
                "delivery_state": "retry",
                "retry_at": now + UNCERTAIN_RESEND_DELAY,
                "retry_deadline": now + UNCERTAIN_RESEND_WINDOW,
                "uncertain_failure_type": row.get("failure_type"),
            },
            "$inc": {"uncertain_resends": 1},
        }
        if status := _status_message_ids(row):
            # Older rows recorded the status message as a receipt.
            update["$pull"] = {"message_ids": {"$in": sorted(status)}}
        result = await collection().update_one(
            {"task_uid": task_uid, "delivery_state": "uncertain"}, update
        )
        if result.modified_count:
            logger.warning(
                "delivery_uncertain_resend task=%s missing_parts=%s",
                task_uid,
                missing_parts(row),
            )
            return "retry"
        return (await get(task_uid) or row)["delivery_state"]
    result = await collection().update_one(
        {"task_uid": task_uid, "delivery_state": "uncertain"},
        {
            "$set": {
                "delivery_state": "escalated",
                "uncertain_failure_type": row.get("failure_type"),
                "failure_type": "delivery_unconfirmed",
            }
        },
    )
    if result.modified_count:
        await feedback_cases.for_task(row, kind="delivery_uncertain")
    return "escalated"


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
        state = row["delivery_state"]
        deadline = row.get("retry_deadline") or (
            row["submitted_at"] + SUBMISSION_DEADLINE
        )
        if state == "retry" and now > deadline:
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
        if state == "retry" and row["retry_at"] <= now:
            await _handle_completed_task(row)
        elif state == "uncertain":
            await _recover_uncertain(row, now)
        elif state == "escalated":
            if await _retry_unconfirmed_once(row, now):
                continue
            await feedback_cases.for_task(row, kind="technical")
    await feedback_cases.resolve_ready_once()
    await feedback_cases.resolve_recovered_once()
    try:
        from apps.bots.common import blocked

        await blocked.retry_refunds_once()
    except Exception:
        logger.warning("blocked-user refund retry failed", exc_info=True)
    for state in DELIVERY_STATES:
        BACKLOG.set(
            await collection().count_documents({"delivery_state": state}), state=state
        )
    UNRESOLVED_FAILURES.set(await feedback_cases.unresolved_failure_count())
    OPEN_CASES.set(
        await feedback_cases.collection().count_documents({
            "status": {"$nin": list(feedback_cases.CLOSED)}
        })
    )
    OVERDUE.set(await collection().count_documents({"processing_state": "timeout"}))
    try:
        from apps.bots.common import outreach, support

        await support.refresh_metrics()
        await support.remind_waiting()
        await outreach.run_once()
    except Exception:
        logger.warning("support metrics, reminder or outreach failed", exc_info=True)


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
