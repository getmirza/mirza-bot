"""
Durable Bale intake: fetched updates survive a restart, each is handled once.

Flow (at-least-once intake, exactly-once reply):

1. The poller stores every fetched update here (``accept``) *before* it
   advances ``getUpdates``' offset. Bale only drops an update once a later
   ``getUpdates`` carries a higher offset, so an update is always either still
   at Bale or in this inbox. If the insert fails the offset stays put and Bale
   sends the same batch again.
2. ``(bot_name, update_id)`` is unique, so a re-fetched update (restart before
   the offset was confirmed) is stored and handled once.
3. Work is claimed with a lease (``claim_ready``), renewed while it runs.
   ``received -> processing -> done | failed``; a failure before any reply is
   retried with backoff, then marked ``failed`` with its reason.
4. Never a second reply: before the first message or task submission of an
   update, ``note_side_effect`` records it on the row. An update that was cut
   (shutdown, crash, lease lost) is re-run only when nothing was sent yet;
   otherwise it is marked ``failed`` and reported, never replayed.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common.models import BaleInboxUpdate
from utils.prom import REGISTRY, Counter, Gauge

logger = logging.getLogger(__name__)

STATES = ("received", "processing", "done", "failed")
LEASE_SECONDS = 60.0
RENEW_SECONDS = 20.0
# Delay before attempt 2, 3, 4; attempt 4 failing marks the update failed.
RETRY_DELAYS: tuple[float, ...] = (5.0, 30.0, 120.0)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
RETENTION = timedelta(days=7)
CLAIM_BATCH = 100

OUTCOMES = (
    "accepted",
    "duplicate",
    "done",
    "retry",
    "failed",
    "resumed",
    "interrupted_after_reply",
)
BACKLOG = REGISTRY.register(
    Gauge(
        "mirza_bot_bale_inbox_updates",
        "Bale inbox updates by state (done/failed rows expire after 7 days).",
        {"state": STATES},
    )
)
OLDEST_UNPROCESSED = REGISTRY.register(
    Gauge(
        "mirza_bot_bale_inbox_oldest_unprocessed_age_seconds",
        "Age of the oldest Bale update that is received or processing.",
        {},
    )
)
LAST_POLL = REGISTRY.register(
    Gauge(
        "mirza_bot_bale_last_poll_success_timestamp_seconds",
        "Unix time of the last successful Bale getUpdates call.",
        {},
    )
)
OUTCOMES_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_bale_inbox_outcomes_total",
        "Bale inbox transitions (accepted, duplicate, done, retry, failed, ...).",
        {"outcome": OUTCOMES},
    )
)


@dataclasses.dataclass
class Claim:
    """One leased update, owned by this process until done/failed/released."""

    bot_name: str
    update_id: int
    token: str
    payload: dict
    attempts: int
    side_effect: str | None = None
    closed: bool = False

    @property
    def key(self) -> tuple[str, int]:
        """Identify the update across bots: ``(bot_name, update_id)``."""
        return (self.bot_name, self.update_id)


_active: ContextVar[Claim | None] = ContextVar("bale_inbox_claim", default=None)
# Updates running in this process; their lease is never reclaimed locally,
# even if a renewal was missed while Mongo was unreachable.
_running: set[tuple[str, int]] = set()


def collection() -> AsyncCollection:
    """Return the initialized Bale inbox collection."""
    return BaleInboxUpdate.get_pymongo_collection()


def note_poll_success(now: float | None = None) -> None:
    """Record a successful getUpdates call for the stall alert."""
    LAST_POLL.set(time.time() if now is None else now)


async def accept(bot_name: str, items: Iterable[tuple[int, dict]]) -> int:
    """
    Store fetched updates; return how many were new.

    Raises on any storage error other than a duplicate, so the caller keeps
    the offset where it was and Bale redelivers the batch.
    """
    new = 0
    now = time.time()
    for update_id, payload in items:
        try:
            await BaleInboxUpdate(
                bot_name=bot_name,
                update_id=update_id,
                payload=payload,
                received_at=now,
            ).insert()
        except DuplicateKeyError:
            OUTCOMES_TOTAL.inc(outcome="duplicate")
            logger.info(
                "Bale inbox: update %s for %s already stored; not handled again",
                update_id,
                bot_name,
            )
        else:
            new += 1
            OUTCOMES_TOTAL.inc(outcome="accepted")
    return new


async def _recover_expired(bot_name: str, now: float) -> None:
    """Return cut updates to the queue, or fail them if a reply already left."""
    running = [uid for name, uid in _running if name == bot_name]
    base = {
        "bot_name": bot_name,
        "state": "processing",
        "lease_until": {"$lte": now},
        "update_id": {"$nin": running},
    }
    rows = await collection().find(base).to_list(length=CLAIM_BATCH)
    for row in rows:
        await _settle_interrupted(row, now, reason="lease_expired")


async def _settle_interrupted(row: dict, now: float, *, reason: str) -> None:
    filt = {
        "bot_name": row["bot_name"],
        "update_id": row["update_id"],
        "state": "processing",
        "lease": row.get("lease"),
    }
    if row.get("side_effect"):
        why = f"interrupted_after_{row['side_effect']} ({reason})"
        result = await collection().update_one(
            filt, _terminal("failed", now, {"failure_reason": why})
        )
        if result.modified_count:
            OUTCOMES_TOTAL.inc(outcome="interrupted_after_reply")
            # Fixed text: one GlitchTip issue; the ids are in ``extra``.
            logger.error(
                "Bale inbox: update was cut after the user got a reply; "
                "not re-run (no double reply), needs a manual look",
                extra={
                    "bale_update_id": row["update_id"],
                    "bale_bot": row["bot_name"],
                    "bale_side_effect": row["side_effect"],
                    "bale_cut_reason": reason,
                },
            )
        return
    result = await collection().update_one(
        filt,
        {"$set": {"state": "received", "lease": None, "next_attempt_at": 0}},
    )
    if result.modified_count:
        OUTCOMES_TOTAL.inc(outcome="resumed")
        logger.warning(
            "Bale inbox: update %s for %s was cut before any reply (%s); queued again",
            row["update_id"],
            row["bot_name"],
            reason,
        )


def _terminal(state: str, now: float, extra: dict | None = None) -> dict:
    return {
        "$set": {
            "state": state,
            "lease": None,
            "finished_at": now,
            "expire_at": datetime.fromtimestamp(now, UTC) + RETENTION,
            **(extra or {}),
        }
    }


async def claim_ready(bot_name: str, *, now: float | None = None) -> list[Claim]:
    """Lease every update that is due (new, retry due, or cut and abandoned)."""
    now = time.time() if now is None else now
    await _recover_expired(bot_name, now)
    claims: list[Claim] = []
    for _ in range(CLAIM_BATCH):
        token = uuid4().hex
        row = await collection().find_one_and_update(
            {
                "bot_name": bot_name,
                "state": "received",
                "next_attempt_at": {"$lte": now},
            },
            {
                "$set": {
                    "state": "processing",
                    "lease": token,
                    "lease_until": now + LEASE_SECONDS,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("update_id", 1)],
            return_document=ReturnDocument.AFTER,
        )
        if row is None:
            break
        claims.append(
            Claim(
                bot_name=bot_name,
                update_id=row["update_id"],
                token=token,
                payload=row.get("payload") or {},
                attempts=row.get("attempts", 1),
                side_effect=row.get("side_effect"),
            )
        )
    return claims


def _own(claim: Claim) -> dict:
    return {
        "bot_name": claim.bot_name,
        "update_id": claim.update_id,
        "state": "processing",
        "lease": claim.token,
    }


async def note_side_effect(kind: str) -> None:
    """
    Record, before it happens, that the current update reaches the user.

    Called by the Bale send paths and by toolkit submission. A no-op outside
    an inbox update (Telegram, task delivery, admin notices). Raises when the
    mark cannot be stored: the send must not happen unrecorded, or a re-run
    after a crash could answer twice. The update then fails before anything
    was sent and is retried.
    """
    claim = _active.get()
    if claim is None or claim.closed or claim.side_effect:
        return
    await collection().update_one(_own(claim), {"$set": {"side_effect": kind}})
    claim.side_effect = kind


async def _renew(claim: Claim) -> None:
    while True:
        await asyncio.sleep(RENEW_SECONDS)
        try:
            await collection().update_one(
                _own(claim),
                {"$set": {"lease_until": time.time() + LEASE_SECONDS}},
            )
        except Exception:
            logger.warning(
                "Bale inbox: lease renewal failed for update %s",
                claim.update_id,
                exc_info=True,
            )


async def _done(claim: Claim) -> None:
    await collection().update_one(_own(claim), _terminal("done", time.time()))
    OUTCOMES_TOTAL.inc(outcome="done")


async def _failed(claim: Claim, exc: BaseException) -> None:
    now = time.time()
    reason = f"{type(exc).__name__}: {exc}"[:500]
    if claim.side_effect:
        why = f"after_{claim.side_effect}: {reason}"
        update = _terminal("failed", now, {"failure_reason": why})
        outcome = "failed"
    elif claim.attempts < MAX_ATTEMPTS:
        delay = RETRY_DELAYS[claim.attempts - 1]
        update = {
            "$set": {
                "state": "received",
                "lease": None,
                "next_attempt_at": now + delay,
                "failure_reason": reason,
            }
        }
        outcome = "retry"
        logger.warning(
            "Bale inbox: update %s failed (attempt %d/%d); retrying in %.0fs",
            claim.update_id,
            claim.attempts,
            MAX_ATTEMPTS,
            delay,
        )
    else:
        update = _terminal("failed", now, {"failure_reason": reason})
        outcome = "failed"
    await collection().update_one(_own(claim), update)
    OUTCOMES_TOTAL.inc(outcome=outcome)
    if outcome == "failed":
        logger.error(
            "Bale inbox: update failed for good; not retried",
            extra={
                "bale_update_id": claim.update_id,
                "bale_bot": claim.bot_name,
                "bale_attempts": claim.attempts,
                "bale_failure_reason": reason,
            },
        )


async def _released(claim: Claim) -> None:
    """Shutdown cut the update: queue it again unless the user saw something."""
    row = {
        "bot_name": claim.bot_name,
        "update_id": claim.update_id,
        "lease": claim.token,
        "side_effect": claim.side_effect,
    }
    await _settle_interrupted(row, time.time(), reason="shutdown")


async def _record(outcome: Awaitable[None], claim: Claim) -> None:
    try:
        await outcome
    except Exception:
        # The lease expires and recovery settles the row instead (re-run only
        # if nothing reached the user).
        logger.exception(
            "Bale inbox: could not record the outcome of update %s",
            claim.update_id,
        )


async def run(claim: Claim, handle: Callable[[dict, str], Awaitable[None]]) -> None:
    """
    Run one claimed update and record its outcome on the inbox row.

    ``handle`` raising means the update failed (retried or failed for good);
    being cancelled means shutdown cut it (queued again, or reported if the
    user already got something).
    """
    context = _active.set(claim)
    _running.add(claim.key)
    renew = asyncio.create_task(
        _renew(claim), name=f"bale-inbox-lease-{claim.update_id}"
    )
    try:
        await handle(claim.payload, claim.bot_name)
    except asyncio.CancelledError:
        claim.closed = True
        await _record(_released(claim), claim)
        raise
    except Exception as exc:
        claim.closed = True
        await _record(_failed(claim, exc), claim)
    else:
        claim.closed = True
        await _record(_done(claim), claim)
    finally:
        renew.cancel()
        _running.discard(claim.key)
        _active.reset(context)


async def refresh_metrics(now: float | None = None) -> None:
    """Export backlog per state and the oldest unprocessed update's age."""
    now = time.time() if now is None else now
    for state in STATES:
        BACKLOG.set(await collection().count_documents({"state": state}), state=state)
    oldest = await collection().find_one(
        {"state": {"$in": ["received", "processing"]}},
        sort=[("received_at", 1)],
    )
    OLDEST_UNPROCESSED.set(
        max(now - float(oldest.get("received_at") or now), 0.0) if oldest else 0.0
    )
