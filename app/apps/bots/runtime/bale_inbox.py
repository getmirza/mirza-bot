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

import logging
import time
from collections.abc import Iterable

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
            STORE.count("duplicate")
            logger.info(
                "Bale inbox: update %s for %s already stored; not handled again",
                update_id,
                bot_name,
            )
        else:
            new += 1
            STORE.count("accepted")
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
