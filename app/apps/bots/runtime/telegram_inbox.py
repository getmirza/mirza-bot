"""
Durable Telegram intake: catch-up after downtime, each update handled once.

After start, the gateway asks Telegram for the updates missed while the bot
was down (``recover_gaps``: getDifference from the position kept in the
persistent session; a guarded background task, see ``KurigramGateway
._catch_up``) and feeds them to the normal handlers. That replay can also
contain updates that were already handled (the position is committed only on
a clean stop), so every message and callback is admitted here first:

* ``(bot_name, kind, key)`` is unique: a replayed update is a no-op.
* A catch-up message with no inbox row but an inbound ``MessageLog`` row was
  handled before the inbox existed (first deploy): it is not handled again.
* A message older than ``TELEGRAM_CATCHUP_MAX_AGE_HOURS`` (default 6) is
  skipped with a log line instead of being answered hours late.
* Callback queries are never replayed from the inbox: their query id expires.
* A message cut by shutdown or a crash is queued again (unless the user got a
  reply from it) and resumed after the restart by re-reading it from Telegram
  (``claim_resumable``); see ``apps.bots.runtime.inbox`` for the rules.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from uuid import uuid4

from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common.models import MessageLog, TelegramInboxUpdate
from apps.bots.runtime import inbox
from server.config import Settings
from utils.prom import REGISTRY, Counter

logger = logging.getLogger(__name__)

STORE = inbox.Store(platform="telegram", model=TelegramInboxUpdate)


def collection() -> AsyncCollection:
    """Return the initialized Telegram inbox collection."""
    return STORE.collection()


def message_ident(bot_name: str, chat_id: int, message_id: int) -> dict:
    """Return the unique identity of one Telegram message."""
    return {"bot_name": bot_name, "kind": "message", "key": f"{chat_id}:{message_id}"}


def callback_ident(bot_name: str, callback_id: str) -> dict:
    """Return the unique identity of one Telegram callback query."""
    return {"bot_name": bot_name, "kind": "callback", "key": callback_id}


def _ident_of(row: dict) -> dict:
    return {"bot_name": row["bot_name"], "kind": row["kind"], "key": row["key"]}


def max_age_seconds() -> float:
    """Oldest message age still answered on catch-up."""
    return float(Settings.telegram_catchup_max_age_hours) * 3600


async def _insert(row: TelegramInboxUpdate) -> bool:
    try:
        await row.insert()
    except DuplicateKeyError:
        return False
    return True


async def _handled_before_inbox(bot_name: str, chat_id: int, message_id: int) -> bool:
    """Whether a pre-inbox release already logged (so handled) this message."""
    row = await MessageLog.get_pymongo_collection().find_one({
        "platform": "telegram",
        "direction": "inbound",
        "message_id": str(message_id),
        "chat_id": str(chat_id),
        "bot_name": bot_name,
    })
    return row is not None


async def admit_message(
    bot_name: str,
    chat_id: int,
    message_id: int,
    sent_at: float | None,
    *,
    started_at: float,
    now: float | None = None,
) -> inbox.Claim | None:
    """
    Claim one incoming message for handling, or return None to skip it.

    Skipped: older than the catch-up limit, already admitted (replay), or
    already handled by a release without the inbox.
    """
    now = time.time() if now is None else now
    sent_at = now if sent_at is None else sent_at
    age = now - sent_at
    if age > max_age_seconds():
        STORE.count("skipped_stale")
        _stale.note(age)
        logger.debug(
            "Telegram inbox: skipping a message from %.1fh ago bot=%s chat_id=%s "
            "message_id=%s",
            age / 3600,
            bot_name,
            chat_id,
            message_id,
        )
        return None
    ident = message_ident(bot_name, chat_id, message_id)
    fields = {
        "chat_id": chat_id,
        "message_id": message_id,
        "event_date": sent_at,
        "payload": {"chat_id": chat_id, "message_id": message_id},
        "received_at": now,
    }
    if sent_at < started_at and await _handled_before_inbox(
        bot_name, chat_id, message_id
    ):
        done = TelegramInboxUpdate(
            **ident,
            **fields,
            state="done",
            failure_reason="handled_before_inbox",
            finished_at=now,
            expire_at=inbox.terminal("done", now)["$set"]["expire_at"],
        )
        await _insert(done)
        STORE.count("already_handled")
        logger.info(
            "Telegram inbox: catch-up message already handled bot=%s chat_id=%s "
            "message_id=%s",
            bot_name,
            chat_id,
            message_id,
        )
        return None
    return await _admit(ident, fields, replayable=True, now=now)


async def admit_callback(
    bot_name: str, callback_id: str, *, now: float | None = None
) -> inbox.Claim | None:
    """Claim one callback query for handling, or return None if seen before."""
    now = time.time() if now is None else now
    fields = {"event_date": now, "payload": {}, "received_at": now}
    return await _admit(
        callback_ident(bot_name, callback_id), fields, replayable=False, now=now
    )


async def _admit(
    ident: dict, fields: dict, *, replayable: bool, now: float
) -> inbox.Claim | None:
    token = uuid4().hex
    row = TelegramInboxUpdate(
        **ident,
        **fields,
        replayable=replayable,
        state="processing",
        attempts=1,
        lease=token,
        lease_until=now + inbox.LEASE_SECONDS,
    )
    if await _insert(row):
        STORE.count("accepted")
        return inbox.Claim(
            store=STORE,
            ident=ident,
            token=token,
            payload=row.payload,
            attempts=1,
            replayable=replayable,
        )
    # Queued again after a cut (and due): handle it with this fresh copy.
    leased = await inbox.lease(STORE, ident, now=now)
    if leased is not None:
        found, token = leased
        return inbox.claim_from_row(STORE, found, ident, token)
    STORE.count("duplicate")
    logger.info("Telegram inbox: %s already admitted; not handled again", ident)
    return None


async def claim_resumable(
    bot_name: str, *, now: float | None = None
) -> list[inbox.Claim]:
    """Lease messages to resume: cut before any reply, or a retry now due."""
    now = time.time() if now is None else now
    await inbox.recover_expired(STORE, {"bot_name": bot_name}, _ident_of, now)
    stale = await collection().update_many(
        {
            "bot_name": bot_name,
            "state": "received",
            "event_date": {"$lt": now - max_age_seconds()},
        },
        inbox.terminal("failed", now, {"failure_reason": "stale"}),
    )
    if stale.modified_count:
        logger.warning(
            "Telegram inbox: %d queued message(s) passed the %.1fh catch-up limit; "
            "not resumed",
            stale.modified_count,
            max_age_seconds() / 3600,
        )
    for _ in range(stale.modified_count):
        STORE.count("skipped_stale")
    claims: list[inbox.Claim] = []
    for _ in range(inbox.CLAIM_BATCH):
        leased = await inbox.lease(
            STORE,
            {"bot_name": bot_name, "kind": "message"},
            now=now,
            sort=[("event_date", 1)],
        )
        if leased is None:
            break
        row, token = leased
        claims.append(inbox.claim_from_row(STORE, row, _ident_of(row), token))
    return claims


async def refresh_metrics(now: float | None = None) -> None:
    """Export the Telegram inbox backlog and oldest unprocessed age."""
    await inbox.refresh_metrics(STORE, now)


CATCHUP_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_telegram_catchup_total",
        "Telegram catch-ups of updates missed while down, by result.",
        {"result": ("ok", "failed")},
    )
)


def count_catchup(result: str) -> None:
    """Count one start-up catch-up (ok or failed for good)."""
    CATCHUP_TOTAL.inc(result=result)


@dataclasses.dataclass
class _StaleSkips:
    """Catch-up messages skipped as too old, summarized once per burst."""

    count: int = 0
    oldest: float = 0.0
    newest: float = 0.0
    seen: int = 0

    def note(self, age: float) -> None:
        """Count one skipped message of this age (seconds)."""
        self.newest = age if not self.count else min(self.newest, age)
        self.oldest = max(self.oldest, age)
        self.count += 1

    def reset(self) -> None:
        """Start counting the next catch-up."""
        self.count, self.oldest, self.newest, self.seen = 0, 0.0, 0.0, 0


_stale = _StaleSkips()


def flush_stale_summary(*, force: bool = False) -> None:
    """
    Log one line for the stale messages a catch-up skipped.

    Called every resume pass; it waits until a pass adds no new skips (the
    catch-up burst is over), so a long downtime gives one line, not one per
    message.
    """
    if not _stale.count:
        return
    if not force and _stale.count != _stale.seen:
        _stale.seen = _stale.count
        return
    logger.warning(
        "Telegram inbox: skipped %d catch-up message(s) older than the %.1fh "
        "limit (oldest %.1fh ago, newest %.1fh ago)",
        _stale.count,
        max_age_seconds() / 3600,
        _stale.oldest / 3600,
        _stale.newest / 3600,
    )
    _stale.reset()
