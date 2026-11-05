"""
Durable Bale intake: fetched updates survive a restart, each is handled once.

The poller stores every fetched update here (``accept``) *before* it advances
``getUpdates``' offset. Bale only drops an update once a later ``getUpdates``
carries a higher offset, so an update is always either still at Bale or in
this inbox. If the insert fails the offset stays put and Bale sends the same
batch again. ``(bot_name, update_id)`` is unique, so a re-fetched update is
stored and handled once. Leases, retries and the no-double-reply rule live in
``apps.bots.runtime.inbox``.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterable

from bson.errors import InvalidDocument, InvalidStringData
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common.models import BaleInboxUpdate
from apps.bots.runtime import inbox
from utils.prom import REGISTRY, Gauge

logger = logging.getLogger(__name__)

STORE = inbox.Store(platform="bale", model=BaleInboxUpdate)
LAST_POLL = REGISTRY.register(
    Gauge(
        "mirza_bot_bale_last_poll_success_timestamp_seconds",
        "Unix time of the last successful Bale getUpdates call (and inbox write).",
        {},
    )
)


def collection() -> AsyncCollection:
    """Return the initialized Bale inbox collection."""
    return STORE.collection()


def ident(bot_name: str, update_id: int) -> dict:
    """Return the unique identity of one Bale update."""
    return {"bot_name": bot_name, "update_id": update_id}


def note_poll_success(now: float | None = None) -> None:
    """Record a successful getUpdates call for the stall alert."""
    LAST_POLL.set(time.time() if now is None else now)


# Errors caused by the update's own content (unencodable text, a number too
# large for BSON, an oversized document): it is cleaned up, or recorded as
# failed and skipped, so it never holds back every later update. Any other
# error (Mongo down, disk full, not authorized, write concern, ...) says
# nothing about the update: it is raised, the offset holds, and Bale sends
# the batch again once Mongo accepts writes.
CONTENT_ERRORS: tuple[type[BaseException], ...] = (
    UnicodeEncodeError,
    OverflowError,
    InvalidDocument,  # includes DocumentTooLarge
    InvalidStringData,
)
_BSON_INT_RANGE = range(-(2**63), 2**63)


def sanitize(value: object) -> object:
    """
    Make a payload storable for BSON.

    Lone UTF-16 surrogates become U+FFFD and ints outside 64 bits become
    strings; everything else is kept as it is.
    """
    if isinstance(value, str):
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, dict):
        return {sanitize(k): sanitize(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [sanitize(v) for v in value]
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value not in _BSON_INT_RANGE
    ):
        return str(value)
    return value


async def _store(bot_name: str, update_id: int, payload: dict, now: float) -> bool:
    """Insert one update; return False if it was already stored."""
    try:
        await BaleInboxUpdate(
            bot_name=bot_name,
            update_id=update_id,
            payload=payload,
            received_at=now,
        ).insert()
    except DuplicateKeyError:
        STORE.count("duplicate")
        logger.info(
            "Bale inbox: update %s for %s already stored; not handled again",
            update_id,
            bot_name,
        )
        return False
    STORE.count("accepted")
    return True


async def _give_up(bot_name: str, update_id: int, exc: Exception, now: float) -> None:
    """
    Record an update whose content cannot be stored, and move past it.

    The payload-free row must be stored: if even that fails, Mongo itself is
    the problem, so this raises and the offset holds.
    """
    reason = f"unstorable: {type(exc).__name__}: {exc}"[:500]
    with contextlib.suppress(DuplicateKeyError):
        await BaleInboxUpdate(
            bot_name=bot_name,
            update_id=update_id,
            state="failed",
            failure_reason=reason,
            received_at=now,
            finished_at=now,
            expire_at=inbox.terminal("failed", now)["$set"]["expire_at"],
        ).insert()
    STORE.count("failed")
    logger.error(
        "Bale inbox: update cannot be stored even after sanitizing; skipped",
        extra={"inbox_update": f"{bot_name}-{update_id}", "inbox_reason": reason},
    )


async def accept(bot_name: str, items: Iterable[tuple[int, dict]]) -> int:
    """
    Store fetched updates; return how many were new.

    An update whose content cannot be stored as it is (``CONTENT_ERRORS``)
    is sanitized and stored; if even that fails it is recorded as failed and
    skipped, so one bad update never stalls the intake. Every other error is
    raised, so the caller keeps the offset and Bale redelivers the batch.
    """
    new = 0
    now = time.time()
    for update_id, payload in items:
        try:
            new += await _store(bot_name, update_id, payload, now)
        except CONTENT_ERRORS as exc:
            logger.warning(
                "Bale inbox: update %s for %s not storable as is (%s: %s); "
                "storing it sanitized",
                update_id,
                bot_name,
                type(exc).__name__,
                exc,
            )
            try:
                new += await _store(bot_name, update_id, sanitize(payload), now)
            except CONTENT_ERRORS as again:
                await _give_up(bot_name, update_id, again, now)
    return new


def _ident_of(row: dict) -> dict:
    return ident(row["bot_name"], row["update_id"])


async def claim_ready(bot_name: str, *, now: float | None = None) -> list[inbox.Claim]:
    """Lease every update that is due (new, retry due, or cut and abandoned)."""
    now = time.time() if now is None else now
    await inbox.recover_expired(STORE, {"bot_name": bot_name}, _ident_of, now)
    claims: list[inbox.Claim] = []
    for _ in range(inbox.CLAIM_BATCH):
        leased = await inbox.lease(
            STORE, {"bot_name": bot_name}, now=now, sort=[("update_id", 1)]
        )
        if leased is None:
            break
        row, token = leased
        claims.append(inbox.claim_from_row(STORE, row, _ident_of(row), token))
    return claims


async def refresh_metrics(now: float | None = None) -> None:
    """Export the Bale inbox backlog and oldest unprocessed age."""
    await inbox.refresh_metrics(STORE, now)
