"""
Redis-backed store for pending AI tasks (OCR / transcribe).

Replaces the old MongoDB PendingTask model with a lightweight Redis
implementation.  Each task is stored as a hash with automatic TTL so
timed-out tasks simply expire — no manual cleanup needed.

A Redis SET (``_INDEX_KEY``) keeps track of all active task UIDs so we
can iterate without ``SCAN``.
"""

from __future__ import annotations

import json
import logging
import time

from redis.asyncio import Redis

from apps.ai import task_lifecycle
from server.db import RedisNotConfiguredError, get_redis
from utils.tracing import stamp_meta

_KEY_PREFIX = "pending_task:"
_INDEX_KEY = "pending_tasks:index"
_DELIVERY_CLAIM_PREFIX = "task_delivery_claimed:"
# Long enough for delivery (including a slow OCR result fetch/upload) to
# finish; short enough that a crash mid-delivery doesn't permanently block
# a legitimate retry.
_DELIVERY_CLAIM_TTL = 3600
# Large documents (hundreds of pages) can legitimately take hours --
# matches MAX_TASK_AGE_SECONDS in poller. The poller also refreshes
# this TTL (see touch()) on every poll that confirms a task is still
# actively processing, so this value only bounds how long a task can
# go *unconfirmed* before being swept up as abandoned, not the actual
# maximum processing time.
_DEFAULT_TTL = 14400  # 4 hours


def _as_text(value: bytes | str) -> str:
    """Decode Redis bytes-or-str values to str."""
    return value.decode() if isinstance(value, bytes) else value


def require_redis() -> Redis:
    """Return Redis using this module's ``get_redis`` so tests can patch it."""
    client = get_redis()
    if client is None:
        raise RedisNotConfiguredError()
    return client


def _key(task_uid: str) -> str:
    return f"{_KEY_PREFIX}{task_uid}"


async def add(
    task_uid: str,
    task_type: str,
    user_id: str,
    meta_data: dict | None = None,
) -> None:
    """Register a new pending task."""
    # Every task keeps the trace it was submitted under (buttons, blog,
    # chains), so polling, delivery and recovery stay on that trace.
    if meta_data is None:
        meta_data = stamp_meta() or None
    else:
        meta_data.update(stamp_meta(meta_data))
    task_lifecycle.stamp_submission(meta_data)
    from apps.ai import delivery_ledger

    await delivery_ledger.register(task_uid, task_type, user_id, meta_data or {})
    from apps.ai import request_events

    meta = meta_data or {}
    request_events.emit(
        f"task.submitted.{task_type}",
        status="start",
        refs=[
            f"task:{task_uid}",
            *([f"task:{meta['parent_task_uid']}"] if meta.get("parent_task_uid") else []),
        ],
        trace_id=meta.get("trace_id"),
        parent_trace_id=meta.get("parent_trace_id"),
        detail=meta.get("action_name") or meta.get("source_type"),
    )
    redis = get_redis()
    if redis is None:
        return
    key = _key(task_uid)
    value: dict[str, str] = {
        "task_uid": task_uid,
        "task_type": task_type,
        "user_id": user_id,
        "meta_data": json.dumps(meta_data) if meta_data else "null",
        "submitted_at": str(time.time()),
    }
    try:
        async with redis.pipeline(transaction=True) as pipe:
            for field, field_value in value.items():
                pipe.hset(key, key=field, value=field_value)
            pipe.expire(key, _DEFAULT_TTL)
            pipe.sadd(_INDEX_KEY, task_uid)
            await pipe.execute()
    except Exception:
        logging.warning("Pending-task cache unavailable; durable record retained")
    logging.debug("Pending task added: %s (%s)", task_uid, task_type)
    await task_lifecycle.record_submission(task_uid, task_type, meta_data)
    try:
        from apps.bots.common.typing_keepalive import acquire_for_task

        await acquire_for_task(task_uid, meta_data)
    except Exception:
        logging.debug(
            "Typing keepalive start failed for pending task %s",
            task_uid,
            exc_info=True,
        )


def _parse_task(data: dict) -> dict:
    data["meta_data"] = json.loads(data["meta_data"])
    data["submitted_at"] = float(data["submitted_at"])
    if "last_progress_notified_at" in data:
        data["last_progress_notified_at"] = float(data["last_progress_notified_at"])
    if "last_real_progress_at" in data:
        data["last_real_progress_at"] = float(data["last_real_progress_at"])
    for key in ("pages_done", "pages_total"):
        if key in data:
            data[key] = int(data[key])
    return data


async def get(task_uid: str) -> dict | None:
    """Fetch a single pending task, or ``None`` if expired / missing."""
    from apps.ai import delivery_ledger

    durable = await delivery_ledger.get(task_uid)
    if durable:
        return durable
    redis = get_redis()
    if redis is None:
        return None
    data = await redis.hgetall(_key(task_uid))
    if not data:
        return None
    return _parse_task({_as_text(k): _as_text(v) for k, v in data.items()})


async def touch(task_uid: str) -> None:
    """
    Refresh a pending task's TTL without changing its stored data.

    Called by the poller whenever it confirms a task is still actively
    processing, so a legitimately long-running job (a large document)
    never expires out from under itself just because it's taking a
    while -- only a task the poller can no longer confirm is alive
    ages out.
    """
    redis = get_redis()
    if redis is not None:
        await redis.expire(_key(task_uid), _DEFAULT_TTL)


async def restart_clock(task_uid: str, at: float) -> None:
    """Set a pending task's submission time, so its wait (and timeouts) start over."""
    redis = get_redis()
    if redis is not None:
        await redis.hset(_key(task_uid), key="submitted_at", value=str(at))


async def mark_progress_notified(task_uid: str, at: float) -> None:
    """Record when the last "still processing" update was sent for a task."""
    from apps.ai import delivery_ledger

    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid}, {"$set": {"last_progress_notified_at": at}}
    )
    redis = get_redis()
    if redis is not None:
        await redis.hset(_key(task_uid), key="last_progress_notified_at", value=str(at))


async def set_page_progress(task_uid: str, done: int, total: int) -> None:
    """Remember "page done of total", so every status line can show it."""
    from apps.ai import delivery_ledger

    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid}, {"$set": {"pages_done": done, "pages_total": total}}
    )
    redis = get_redis()
    if redis is not None:
        await redis.hset(
            _key(task_uid), mapping={"pages_done": str(done), "pages_total": str(total)}
        )


async def mark_real_progress(task_uid: str, at: float) -> None:
    """Record a provider progress report, so a moving task never counts as late."""
    from apps.ai import delivery_ledger

    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid}, {"$set": {"last_real_progress_at": at}}
    )
    redis: Redis | None = get_redis()
    if redis is None:
        # Best effort: without it a task is judged from submission time.
        return
    await redis.hset(_key(task_uid), key="last_real_progress_at", value=str(at))


async def claim_delivery(task_uid: str) -> bool:
    """
    Atomically claim final delivery for a task; True only for the first caller.

    A completed/errored task can be noticed by two independent paths --
    the ai-toolkit webhook (possibly itself delivered more than once by
    the sender) and this bot's own poller, which re-checks status every
    ``POLL_INTERVAL`` until the pending record is removed. Without this,
    both paths can race to call ``_deliver_result`` for the same task,
    each sending the user a duplicate copy of the result. Uses Redis
    ``SET NX`` (set-if-not-exists) as the atomic compare-and-set.
    """
    redis: Redis | None = get_redis()
    if redis is None:
        # No Redis configured (e.g. test environment) -- dedup simply
        # doesn't apply; every caller is treated as the first/only one.
        return True
    claimed = await redis.set(
        f"{_DELIVERY_CLAIM_PREFIX}{task_uid}", "1", nx=True, ex=_DELIVERY_CLAIM_TTL
    )
    return bool(claimed)


async def remove(task_uid: str) -> None:
    """Delete a task (e.g. after completion or timeout notification)."""
    redis = get_redis()
    if redis is None:
        return
    async with redis.pipeline(transaction=True) as pipe:
        pipe.delete(_key(task_uid))
        pipe.srem(_INDEX_KEY, task_uid)
        await pipe.execute()
    try:
        from apps.bots.common.typing_keepalive import release_for_task

        await release_for_task(task_uid)
    except Exception:
        logging.debug(
            "Typing keepalive stop failed for pending task %s",
            task_uid,
            exc_info=True,
        )


async def all_pending() -> list[dict]:
    """Return every task that is still alive in Redis."""
    from apps.ai import delivery_ledger

    durable = await delivery_ledger.pending()
    redis = get_redis()
    if redis is None:
        return durable
    try:
        uids = await redis.smembers(_INDEX_KEY)
    except Exception:
        return durable
    if not uids:
        return durable

    tasks: list[dict] = []
    stale: list[str] = []

    for uid_raw in uids:
        uid = _as_text(uid_raw)
        data = await redis.hgetall(_key(uid))
        if not data:
            # Key expired but index entry remains — clean up
            stale.append(uid)
            continue
        parsed = _parse_task({_as_text(k): _as_text(v) for k, v in data.items()})
        tasks.append(parsed)

    if stale:
        await redis.srem(_INDEX_KEY, *stale)

    merged = {row["task_uid"]: row for row in tasks}
    for uid in list(merged):
        row = await delivery_ledger.get(uid)
        if row and row["delivery_state"] != "pending":
            merged.pop(uid)
    merged.update({row["task_uid"]: row for row in durable})
    return list(merged.values())
