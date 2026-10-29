"""Bale polling worker (telebot)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import re
import time
from typing import Protocol, cast

from apps.bots.runtime import bale_inbox, inbox
from server.config import Settings
from utils.sentry_filters import long_poll_scope
from utils.work_scope import work_scope

logger = logging.getLogger(__name__)

# Dispatched updates are processed as background tasks (like the webhook
# route already does) instead of being awaited inline in the polling loop.
# A single slow/hanging update (e.g. a slow upstream call) must not block
# the loop from fetching and dispatching newer updates — observed the loop
# stall for 45+ minutes (heartbeat's updates_consumed frozen across two
# 5-minute-interval heartbeats) because one update's processing hung and
# _process_updates awaited it directly.
_background_tasks: set[asyncio.Task[None]] = set()


class PollingBot(Protocol):
    """Bale long-poll client used by the runtime poller."""

    last_update_id: int | None
    me: str

    async def get_updates(
        self,
        offset: int | None = None,
        timeout: int | None = None,  # ruff: ignore[async-function-with-timeout]
        limit: int | None = None,
    ) -> list[object]:
        """Fetch a batch of messenger updates."""
        ...


def _as_polling_bot(bot: object) -> PollingBot | None:
    if all(
        hasattr(bot, attr)
        for attr in ("get_updates", "process_new_updates", "last_update_id", "me")
    ):
        return cast(PollingBot, bot)
    return None


def _supports_polling(bot: object) -> bool:
    return _as_polling_bot(bot) is not None


@dataclasses.dataclass
class _PollHealth:
    """Consecutive getUpdates failures of one bot, for outage reporting."""

    failures: int = 0
    first_failure_at: float = 0.0
    outage_reported: bool = False


_health: dict[str, _PollHealth] = {}


def _health_of(bot: PollingBot) -> _PollHealth:
    return _health.setdefault(str(bot.me), _PollHealth())


def _is_transient(exc: Exception) -> bool:
    """Long-poll timeouts and messenger connectivity errors are expected."""
    name = type(exc).__name__
    module = type(exc).__module__ or ""
    return (
        name
        in {
            "RequestTimeout",
            "TimeoutError",
            "CancelledError",
            "ClientConnectorError",
            "ClientError",
            "ServerTimeoutError",
            "ClientOSError",
        }
        or name.endswith("TimeoutError")
        or "aiohttp" in module
        or _is_server_busy(exc)
    )


_HTTP_STATUS_RE = re.compile(r"\bHTTP (\d{3})\b")


def _is_server_busy(exc: Exception) -> bool:
    """
    A 5xx or 429 from the messenger's server: its problem, and it passes.

    One Bale 502 on getUpdates (2026-10-29) reached GlitchTip as an error and
    paged the owner, though the next poll worked. A long run of them is still
    reported once, as an outage, by ``_record_failure``.
    """
    status = getattr(exc, "error_code", None)
    if not isinstance(status, int):
        result = getattr(exc, "result", None)
        status = getattr(result, "status", None) or getattr(result, "status_code", None)
    if not isinstance(status, int):
        match = _HTTP_STATUS_RE.search(str(exc))
        status = int(match.group(1)) if match else None
    return isinstance(status, int) and (status == 429 or 500 <= status < 600)


def _record_failure(bot: PollingBot, exc: Exception) -> None:
    """
    Log one failed long-poll; report a sustained outage once, at ERROR.

    Single failures are WARNINGs (telebot's own ERROR line for them is kept
    out of Sentry). After ``bale_poll_outage_failures`` consecutive failures
    or ``bale_poll_outage_seconds`` without a successful poll, one ERROR
    reaches Sentry; recovery is logged by ``_record_success``.
    """
    health = _health_of(bot)
    now = time.monotonic()
    if health.failures == 0:
        health.first_failure_at = now
    health.failures += 1
    down_for = now - health.first_failure_at
    name = type(exc).__name__
    if _is_transient(exc):
        logger.warning(
            "Polling: transient fetch failure for %s (%d in a row, %.0fs): %s: %s",
            bot.me,
            health.failures,
            down_for,
            name,
            exc,
        )
    else:
        logger.error("Polling: failed to get updates for %s", bot.me, exc_info=exc)
    sustained = (
        health.failures >= Settings.bale_poll_outage_failures
        or down_for >= Settings.bale_poll_outage_seconds
    )
    if sustained and not health.outage_reported:
        health.outage_reported = True
        # A fixed message, so every outage of a bot is one GlitchTip issue
        # (it groups by the formatted text); the WARNING just above and the
        # event's extra data carry the counts and the last error.
        logger.error(
            "Polling: Bale getUpdates outage for %s; updates are delayed "
            "until it recovers",
            bot.me,
            extra={
                "poll_failures": health.failures,
                "poll_down_seconds": round(down_for),
                "poll_last_error": f"{name}: {exc}",
            },
        )


def _record_success(bot: PollingBot) -> None:
    health = _health_of(bot)
    if health.failures:
        logger.info(
            "Polling: recovered for %s after %d failed polls over %.0fs%s",
            bot.me,
            health.failures,
            time.monotonic() - health.first_failure_at,
            " (outage was reported)" if health.outage_reported else "",
        )
    _health[str(bot.me)] = _PollHealth()


async def _fetch_updates(bot: PollingBot) -> list[object] | None:
    offset: int | None = bot.last_update_id + 1 if bot.last_update_id is not None else 0
    try:
        with long_poll_scope():
            updates = await bot.get_updates(
                offset=offset,
                timeout=10,
                limit=100,
            )
    except Exception as exc:
        _record_failure(bot, exc)
        return None
    _record_success(bot)
    return updates


def _advance_last_update_id(bot: PollingBot, updates: list[object]) -> None:
    for update in updates:
        update_id = getattr(update, "update_id", 0)
        if update_id > (bot.last_update_id or 0):
            bot.last_update_id = update_id


def _update_to_payload(update: object) -> dict:
    payload: dict = {}
    msg = getattr(update, "message", None)
    if msg:
        payload["message"] = _msg_to_dict(msg)
    cb = getattr(update, "callback_query", None)
    if cb:
        payload["callback_query"] = _cb_to_dict(cb)
    return payload


async def _handle_logged(payload: dict, bot_name: str) -> None:
    """Run the shared handler; log failures and shutdown cuts, then re-raise."""
    from apps.bots.bale.handler import handle_bale_update

    try:
        await handle_bale_update(payload, bot_name)
    except asyncio.CancelledError:
        # Only the shutdown drain cancels updates; log inside the unit so
        # the cut update can be found by its trace ID.
        task = asyncio.current_task()
        logger.warning(
            "Bale: update cut by shutdown (%s)",
            task.get_name() if task else "?",
        )
        raise
    except Exception:
        logger.exception("Bale: failed to process update")
        raise


async def _handle_update_safely(
    payload: dict, bot_name: str, claim: inbox.Claim | None = None
) -> None:
    """
    Handle one update as its own unit of work (one trace ID per update).

    With ``claim`` (every polled update) the outcome is recorded in the
    durable inbox: done, retried, failed, or queued again when shutdown cut
    it. Without one, a failure is only logged.
    """
    with work_scope("bale.update"):
        if claim is not None:
            await inbox.run(claim, lambda p: _handle_logged(p, bot_name))
            return
        with contextlib.suppress(Exception):
            await _handle_logged(payload, bot_name)


def _inbox_items(updates: list[object]) -> list[tuple[int, dict]]:
    items: list[tuple[int, dict]] = []
    for update in updates:
        update_id = getattr(update, "update_id", None)
        payload = _update_to_payload(update)
        if payload and isinstance(update_id, int):
            items.append((update_id, payload))
    return items


def _dispatch(claims: list[inbox.Claim]) -> None:
    """Process claimed updates as background tasks (never block the poll)."""
    for claim in claims:
        # Named, so a shutdown that cuts it logs which update was cut.
        task = asyncio.create_task(
            _handle_update_safely(claim.payload, claim.ident["bot_name"], claim),
            name=f"bale-update-{claim.label}",
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def _poll_once(bot: object) -> None:
    polling_bot = _as_polling_bot(bot)
    if polling_bot is None:
        return
    bot_name = str(polling_bot.me)

    updates = await _fetch_updates(polling_bot)
    if updates:
        # Store first, then advance: Bale drops an update only once a later
        # getUpdates carries a higher offset, so until the inbox row exists
        # the update stays at Bale and a restart fetches it again. The offset
        # still advances right after storing, not after processing, so a slow
        # update never blocks newer ones.
        try:
            await bale_inbox.accept(bot_name, _inbox_items(updates))
        except Exception:
            inbox.log_error_throttled(
                logger,
                "bale-accept",
                "Bale inbox: could not store fetched updates for %s; "
                "offset kept, Bale will send them again",
                bot_name,
            )
            return
        _advance_last_update_id(polling_bot, updates)
    if updates is not None:
        # Intake is healthy: fetched and (if any) durably stored.
        bale_inbox.note_poll_success()

    # New updates, retries that are due, and updates a restart cut off.
    _dispatch(await bale_inbox.claim_ready(bot_name))


def _optional_attr(d: dict, msg: object, key: str, attr: str | None = None) -> None:
    value = getattr(msg, attr or key, None)
    if value:
        d[key] = value


def _chat_dict(chat: object) -> dict:
    return {
        "id": getattr(chat, "id", 0),
        "type": getattr(chat, "type", "private"),
    }


def _contact_dict(contact: object) -> dict:
    return {
        "phone_number": getattr(contact, "phone_number", ""),
        "user_id": getattr(contact, "user_id", 0),
    }


def _media_dict(media: object, ftype: str) -> dict:
    entry = {
        "file_id": getattr(media, "file_id", ""),
        "file_size": getattr(media, "file_size", 0),
    }
    # file_name/mime_type matter beyond documents: Bale sends audio files
    # sent as a generic attachment (not a voice note) through the same
    # "document" field, and normalize_bale_message relies on these to
    # detect audio/* content and route to transcription instead of OCR.
    file_name = getattr(media, "file_name", None)
    if file_name:
        entry["file_name"] = file_name
    mime_type = getattr(media, "mime_type", None)
    if mime_type:
        entry["mime_type"] = mime_type
    if ftype == "audio" and (title := getattr(media, "title", None)):
        entry["title"] = title
    if ftype in ("voice", "audio", "video") and hasattr(media, "duration"):
        entry["duration"] = getattr(media, "duration", 0)
    if ftype == "video" and hasattr(media, "width"):
        entry.update({
            "width": getattr(media, "width", 0),
            "height": getattr(media, "height", 0),
        })
    return entry


def _attach_media(d: dict, msg: object) -> None:
    for ftype in ("voice", "audio", "video", "document", "sticker", "animation"):
        media = getattr(msg, ftype, None)
        if media:
            d[ftype] = _media_dict(media, ftype)
            return
    photo = getattr(msg, "photo", None)
    if photo:
        d["photo"] = [
            {
                "file_id": getattr(p, "file_id", ""),
                "file_size": getattr(p, "file_size", 0),
            }
            for p in photo
        ]


def _msg_to_dict(msg: object) -> dict:
    d: dict = {
        "message_id": getattr(msg, "message_id", 0),
        "date": getattr(msg, "date", 0),
    }
    chat = getattr(msg, "chat", None)
    if chat:
        d["chat"] = _chat_dict(chat)
    from_user = getattr(msg, "from_user", None)
    if from_user:
        d["from"] = {"id": getattr(from_user, "id", 0)}
    _optional_attr(d, msg, "text")
    _optional_attr(d, msg, "caption")
    contact = getattr(msg, "contact", None)
    if contact:
        d["contact"] = _contact_dict(contact)
    _attach_media(d, msg)
    reply_to = getattr(msg, "reply_to_message", None)
    if reply_to:
        reply_dict: dict = {"message_id": getattr(reply_to, "message_id", 0)}
        reply_from = getattr(reply_to, "from_user", None)
        if reply_from:
            reply_dict["from"] = {
                "id": getattr(reply_from, "id", 0),
                "is_bot": getattr(reply_from, "is_bot", False),
            }
        d["reply_to_message"] = reply_dict
    return d


def _cb_to_dict(cb: object) -> dict:
    msg = getattr(cb, "message", None)
    message_dict: dict = (
        {
            "message_id": getattr(msg, "message_id", 0),
            "chat": {"id": getattr(getattr(msg, "chat", None), "id", 0)},
            "text": getattr(msg, "text", "") or "",
            # Action-button results are sent as a document with a short
            # fixed caption, not the actual result -- normalize_bale_callback
            # falls back to this when the redis-cached content is unavailable
            # (e.g. expired), so it must at least be present, even though for
            # that case it won't be the real content either.
            "caption": getattr(msg, "caption", "") or "",
        }
        if msg
        else {}
    )
    if msg:
        # Carries the document's file_id through so a long result's content
        # can be re-downloaded directly (see normalize_bale_callback ->
        # CallbackEvent.file), since Bale's Bot API has no way to fetch an
        # arbitrary past message by id the way download_document would need.
        _attach_media(message_dict, msg)
    return {
        "id": getattr(cb, "id", ""),
        "data": getattr(cb, "data", ""),
        "from": {"id": getattr(getattr(cb, "from_user", None), "id", 0)},
        "message": message_dict,
        "chat_id": getattr(
            getattr(getattr(cb, "message", None), "chat", None),
            "id",
            getattr(cb, "chat_id", 0),
        ),
        "message_id": getattr(getattr(cb, "message", None), "message_id", 0),
    }


def _bale_bots() -> list[object]:
    from apps.bots.bale.bot import BaleBot
    from apps.bots.runtime import registry

    bots: list[object] = []
    for bot in registry.all_bots():
        if getattr(bot, "bot_type", None) == "bale":
            if isinstance(bot, BaleBot) and not BaleBot.is_configured():
                continue
            bots.append(bot)
    if not bots and BaleBot.is_configured():
        bots.append(cast(BaleBot, BaleBot()))
    return bots


# One poll (getUpdates long-poll + inbox writes) never takes this long; if it
# does, something hangs and the loop moves on (the batch is fetched again and
# deduplicated by the inbox, since its offset was not advanced).
POLL_CYCLE_TIMEOUT_SECONDS = 120.0
METRICS_INTERVAL_SECONDS = 15.0


async def _refresh_metrics() -> None:
    try:
        await bale_inbox.refresh_metrics()
    except Exception:
        logger.warning("Bale inbox: metrics refresh failed", exc_info=True)


async def _poll_all() -> None:
    for bot in _bale_bots():
        with work_scope("bale.poll"):
            try:
                await asyncio.wait_for(
                    _poll_once(bot), timeout=POLL_CYCLE_TIMEOUT_SECONDS
                )
            except TimeoutError:
                logger.exception(
                    "Bale polling: one poll for %s took over %.0fs; moving on",
                    bot,
                    POLL_CYCLE_TIMEOUT_SECONDS,
                )
            except Exception:
                inbox.log_error_throttled(
                    logger, "bale-poll", "Bale polling: error for %s", bot
                )


async def _polling_loop(interval: float) -> None:
    """
    Poll forever; no error ends the loop (only cancellation at shutdown).

    A stalled loop shows as a stale
    ``mirza_bot_bale_last_poll_success_timestamp_seconds`` and a growing
    ``mirza_bot_bale_inbox_oldest_unprocessed_age_seconds``.
    """
    logger.info(
        "Bale polling started (interval=%.1fs, long-poll timeout=10s)", interval
    )
    heartbeat_interval = max(300, interval * 10)
    total_slept = 0.0
    next_metrics = 0.0
    while True:
        try:
            await _poll_all()
            if time.monotonic() >= next_metrics:
                next_metrics = time.monotonic() + METRICS_INTERVAL_SECONDS
                await _refresh_metrics()

            total_slept += interval
            if total_slept >= heartbeat_interval:
                first = next(iter(_bale_bots()), None)
                uid = getattr(first, "last_update_id", None) if first else None
                logger.info(
                    "Polling heartbeat (%.0fs): updates_consumed=%s",
                    heartbeat_interval,
                    uid,
                )
                total_slept = 0.0
        except Exception:
            inbox.log_error_throttled(
                logger, "bale-loop", "Bale polling: loop iteration failed; continuing"
            )

        await asyncio.sleep(interval)


def start_bale_polling(interval: float = 2.0) -> asyncio.Task:
    """Start the background Bale long-polling loop."""
    return asyncio.create_task(_polling_loop(interval), name="bale-poller")
