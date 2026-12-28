"""
Durable messenger inbox core: an update is handled once and answered once.

Shared by Bale (``bale_inbox``) and Telegram (``telegram_inbox``); each keeps
its rows in its own collection (a ``Store``) with its own unique identity.

* A row is written before an update is handled; its unique identity makes a
  re-delivered update (re-fetch, MTProto catch-up replay) a no-op.
* Work runs under a lease, renewed while it runs:
  ``received -> processing -> done | failed``. A failure before anything
  reached the user is retried with backoff, then marked ``failed``.
* Never a second reply: before the first user-visible send or billable task
  submission, ``note_side_effect`` records it on the row. Work that was cut
  (shutdown, crash, lost lease) is queued again only when nothing was sent;
  otherwise it is marked ``failed`` and reported, never replayed.
* A progress text ("receiving your file...") is not a reply: sent inside
  ``progress_text``, it leaves the update free to be resumed.
* A row that cannot be replayed at all (a Telegram callback query, whose id
  expires) is marked ``failed`` instead of being queued again.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection

from utils.prom import REGISTRY, Counter, Gauge

logger = logging.getLogger(__name__)

PLATFORMS = ("bale", "telegram")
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
    "skipped_stale",
    "skipped_expired",
    "already_handled",
)
BACKLOG = REGISTRY.register(
    Gauge(
        "mirza_bot_inbox_updates",
        "Messenger inbox updates by state (done/failed rows expire after 7 days).",
        {"platform": PLATFORMS, "state": STATES},
    )
)
OLDEST_UNPROCESSED = REGISTRY.register(
    Gauge(
        "mirza_bot_inbox_oldest_unprocessed_age_seconds",
        "Age of the oldest messenger update that is received or processing.",
        {"platform": PLATFORMS},
    )
)
OUTCOMES_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_inbox_outcomes_total",
        "Messenger inbox transitions (accepted, duplicate, done, retry, ...).",
        {"platform": PLATFORMS, "outcome": OUTCOMES},
    )
)


ERROR_LOG_INTERVAL_SECONDS = 60.0
_last_error_log: dict[str, float] = {}


def log_error_throttled(
    log: logging.Logger, key: str, msg: str, *args: object, exc_info: bool = True
) -> None:
    """
    Log a recurring loop error at ERROR at most once a minute per ``key``.

    While Mongo (or Telegram) is down the loops fail every few seconds; one
    GlitchTip event a minute is enough, the rest go to DEBUG.
    """
    now = time.monotonic()
    last = _last_error_log.get(key)
    if last is not None and now - last < ERROR_LOG_INTERVAL_SECONDS:
        log.debug(msg, *args, exc_info=exc_info)
        return
    _last_error_log[key] = now
    log.error(msg, *args, exc_info=exc_info)


@dataclasses.dataclass(frozen=True)
class Store:
    """One platform's inbox collection."""

    platform: str
    model: type

    def collection(self) -> AsyncCollection:
        """Return the initialized collection of this inbox."""
        return self.model.get_pymongo_collection()

    def count(self, outcome: str) -> None:
        """Count one inbox transition for this platform."""
        OUTCOMES_TOTAL.inc(platform=self.platform, outcome=outcome)


@dataclasses.dataclass
class Claim:
    """One leased update, owned by this process until done/failed/released."""

    store: Store
    ident: dict
    token: str
    payload: dict
    attempts: int
    replayable: bool = True
    side_effect: str | None = None
    closed: bool = False
    mark_error: BaseException | None = None

    @property
    def key(self) -> tuple:
        """Identify the row across inboxes (platform + unique identity)."""
        return (self.store.platform, *sorted(self.ident.items()))

    @property
    def label(self) -> str:
        """Short text for logs and task names, e.g. ``bot-7``."""
        return "-".join(str(v) for v in self.ident.values())


_active: ContextVar[Claim | None] = ContextVar("inbox_claim", default=None)
_in_progress_text: ContextVar[bool] = ContextVar("inbox_progress_text", default=False)
# Rows running in this process; their lease is never reclaimed locally, even
# if a renewal was missed while Mongo was unreachable.
_running: set[tuple] = set()


def running_idents(store: Store) -> list[dict]:
    """Identities of this store's rows that run in this process."""
    return [dict(key[1:]) for key in _running if key and key[0] == store.platform]


def claim_from_row(store: Store, row: dict, ident: dict, token: str) -> Claim:
    """Build the in-process claim for a row this process just leased."""
    return Claim(
        store=store,
        ident=ident,
        token=token,
        payload=row.get("payload") or {},
        attempts=row.get("attempts", 1),
        replayable=row.get("replayable", True),
        side_effect=row.get("side_effect"),
    )


async def lease(
    store: Store, filt: dict, *, now: float, sort: list | None = None
) -> tuple[dict, str] | None:
    """Atomically move one ``received`` row matching ``filt`` to processing."""
    token = uuid4().hex
    row = await store.collection().find_one_and_update(
        {**filt, "state": "received", "next_attempt_at": {"$lte": now}},
        {
            "$set": {
                "state": "processing",
                "lease": token,
                "lease_until": now + LEASE_SECONDS,
            },
            "$inc": {"attempts": 1},
        },
        sort=sort,
        return_document=ReturnDocument.AFTER,
    )
    return (row, token) if row else None


def terminal(state: str, now: float, extra: dict | None = None) -> dict:
    """Update that finishes a row (done/failed) and lets it expire later."""
    return {
        "$set": {
            "state": state,
            "lease": None,
            "finished_at": now,
            "expire_at": datetime.fromtimestamp(now, UTC) + RETENTION,
            **(extra or {}),
        }
    }


async def recover_expired(
    store: Store, filt: dict, ident_of: Callable[[dict], dict], now: float
) -> None:
    """Settle rows whose owner died (lease over), except ones running here."""
    mine = running_idents(store)
    query = {**filt, "state": "processing", "lease_until": {"$lte": now}}
    if mine:
        query["$nor"] = mine
    rows = await store.collection().find(query).to_list(length=CLAIM_BATCH)
    for row in rows:
        await settle_interrupted(store, row, ident_of(row), now, reason="lease_expired")


async def settle_interrupted(
    store: Store, row: dict, ident: dict, now: float, *, reason: str
) -> None:
    """Queue cut work again, unless the user already saw something from it."""
    filt = {**ident, "state": "processing", "lease": row.get("lease")}
    side_effect = row.get("side_effect")
    if side_effect:
        why = f"interrupted_after_{side_effect} ({reason})"
        result = await store.collection().update_one(
            filt, terminal("failed", now, {"failure_reason": why})
        )
        if result.modified_count:
            store.count("interrupted_after_reply")
            # Fixed text: one GlitchTip issue; the ids are in ``extra``.
            logger.error(
                "Inbox: update was cut after the user got a reply; "
                "not re-run (no double reply), needs a manual look",
                extra={
                    "inbox_platform": store.platform,
                    "inbox_update": str(ident),
                    "inbox_side_effect": side_effect,
                    "inbox_cut_reason": reason,
                },
            )
        return
    if row.get("attempts", 0) >= MAX_ATTEMPTS:
        # Cut every time it runs (e.g. it kills the process): stop replaying.
        why = f"interrupted_too_often ({reason}, {row.get('attempts')} attempts)"
        result = await store.collection().update_one(
            filt, terminal("failed", now, {"failure_reason": why})
        )
        if result.modified_count:
            store.count("failed")
            logger.error(
                "Inbox: update was cut on every attempt; not re-run again",
                extra={
                    "inbox_platform": store.platform,
                    "inbox_update": str(ident),
                    "inbox_attempts": row.get("attempts"),
                    "inbox_cut_reason": reason,
                },
            )
        return
    if not row.get("replayable", True):
        result = await store.collection().update_one(
            filt,
            terminal("failed", now, {"failure_reason": f"expired ({reason})"}),
        )
        if result.modified_count:
            store.count("skipped_expired")
            logger.warning(
                "Inbox: %s update %s was cut and cannot be replayed (%s)",
                store.platform,
                ident,
                reason,
            )
        return
    result = await store.collection().update_one(
        filt, {"$set": {"state": "received", "lease": None, "next_attempt_at": 0}}
    )
    if result.modified_count:
        store.count("resumed")
        logger.warning(
            "Inbox: %s update %s was cut before any reply (%s); queued again",
            store.platform,
            ident,
            reason,
        )


def _own(claim: Claim) -> dict:
    return {**claim.ident, "state": "processing", "lease": claim.token}


@contextlib.contextmanager
def progress_text() -> Iterator[None]:
    """
    Send a "still working" text without counting it as the user's reply.

    A file cut while it downloads has only shown such texts; if they counted,
    it would never be resumed and the user would wait for nothing. Wrap only
    texts that promise a later answer, never an answer or an error. The welcome
    of a user whose first message is still to be answered is such a text too.
    """
    token = _in_progress_text.set(True)
    try:
        yield
    finally:
        _in_progress_text.reset(token)


async def note_side_effect(kind: str) -> None:
    """
    Record, before it happens, that the current update reaches the user.

    Called by the messenger send paths and by toolkit submission. A no-op
    outside an inbox update (task delivery, admin notices). Raises when the
    mark cannot be stored: the send must not happen unrecorded, or a re-run
    after a crash could answer twice. The update then fails before anything
    was sent and is retried, even if a handler swallows the error.
    """
    claim = _active.get()
    if claim is None or claim.closed or claim.side_effect:
        return
    # Work that cannot be replayed keeps the mark, so a cut is still reported.
    if _in_progress_text.get() and claim.replayable:
        return
    try:
        await claim.store.collection().update_one(
            _own(claim), {"$set": {"side_effect": kind}}
        )
    except Exception as exc:
        # Many handlers catch send errors and return normally; remember it so
        # ``run`` retries instead of finishing as done with no reply.
        claim.mark_error = exc
        raise
    claim.side_effect = kind


async def _renew(claim: Claim) -> None:
    while True:
        await asyncio.sleep(RENEW_SECONDS)
        try:
            await claim.store.collection().update_one(
                _own(claim),
                {"$set": {"lease_until": time.time() + LEASE_SECONDS}},
            )
        except Exception:
            logger.warning(
                "Inbox: lease renewal failed for %s update %s",
                claim.store.platform,
                claim.label,
                exc_info=True,
            )


async def _done(claim: Claim) -> None:
    await claim.store.collection().update_one(
        _own(claim), terminal("done", time.time())
    )
    claim.store.count("done")


async def _failed(claim: Claim, exc: BaseException) -> None:
    now = time.time()
    reason = f"{type(exc).__name__}: {exc}"[:500]
    if claim.side_effect:
        why = f"after_{claim.side_effect}: {reason}"
        update = terminal("failed", now, {"failure_reason": why})
        outcome = "failed"
    elif claim.replayable and claim.attempts < MAX_ATTEMPTS:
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
            "Inbox: %s update %s failed (attempt %d/%d); retrying in %.0fs",
            claim.store.platform,
            claim.label,
            claim.attempts,
            MAX_ATTEMPTS,
            delay,
        )
    else:
        update = terminal("failed", now, {"failure_reason": reason})
        outcome = "failed"
    await claim.store.collection().update_one(_own(claim), update)
    claim.store.count(outcome)
    if outcome == "failed":
        logger.error(
            "Inbox: update failed for good; not retried",
            extra={
                "inbox_platform": claim.store.platform,
                "inbox_update": str(claim.ident),
                "inbox_attempts": claim.attempts,
                "inbox_failure_reason": reason,
            },
        )


async def _released(claim: Claim) -> None:
    """Shutdown cut the update: queue it again unless the user saw something."""
    row = {
        "lease": claim.token,
        "side_effect": claim.side_effect,
        "replayable": claim.replayable,
        "attempts": claim.attempts,
    }
    await settle_interrupted(
        claim.store, row, claim.ident, time.time(), reason="shutdown"
    )


async def _record(outcome: Awaitable[None], claim: Claim) -> None:
    try:
        await outcome
    except Exception:
        # The lease expires and recovery settles the row instead (re-run only
        # if nothing reached the user).
        logger.exception(
            "Inbox: could not record the outcome of %s update %s",
            claim.store.platform,
            claim.label,
        )


async def fail(claim: Claim, exc: BaseException) -> None:
    """Record a failure that happened before the handler ran (retry rules)."""
    claim.closed = True
    await _record(_failed(claim, exc), claim)


async def give_up(claim: Claim, reason: str, outcome: str) -> None:
    """Finish a claimed row without handling it (nothing reached the user)."""
    claim.closed = True
    update = terminal("failed", time.time(), {"failure_reason": reason})
    await _record(claim.store.collection().update_one(_own(claim), update), claim)
    claim.store.count(outcome)


async def run(claim: Claim, handle: Callable[[dict], Awaitable[None]]) -> None:
    """
    Run one claimed update and record its outcome on the inbox row.

    ``handle`` raising means the update failed (retried or failed for good);
    being cancelled means shutdown cut it (queued again, or reported if the
    user already got something).
    """
    context = _active.set(claim)
    _running.add(claim.key)
    renew = asyncio.create_task(_renew(claim), name=f"inbox-lease-{claim.label}")
    try:
        await handle(claim.payload)
    except asyncio.CancelledError:
        claim.closed = True
        await _record(_released(claim), claim)
        raise
    except Exception as exc:
        claim.closed = True
        await _record(_failed(claim, exc), claim)
    else:
        claim.closed = True
        if claim.mark_error is not None and not claim.side_effect:
            # A send was blocked (its mark could not be stored) and the
            # handler swallowed the error: nothing reached the user.
            await _record(_failed(claim, claim.mark_error), claim)
        else:
            await _record(_done(claim), claim)
    finally:
        renew.cancel()
        _running.discard(claim.key)
        _active.reset(context)


async def refresh_metrics(store: Store, now: float | None = None) -> None:
    """Export backlog per state and the oldest unprocessed update's age."""
    now = time.time() if now is None else now
    coll = store.collection()
    for state in STATES:
        BACKLOG.set(
            await coll.count_documents({"state": state}),
            platform=store.platform,
            state=state,
        )
    oldest = await coll.find_one(
        {"state": {"$in": ["received", "processing"]}},
        sort=[("received_at", 1)],
    )
    OLDEST_UNPROCESSED.set(
        max(now - float(oldest.get("received_at") or now), 0.0) if oldest else 0.0,
        platform=store.platform,
    )
