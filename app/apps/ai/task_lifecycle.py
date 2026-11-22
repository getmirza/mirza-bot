"""
End-to-end task timing for the bot: ingress -> toolkit task -> messenger API.

Scope: the five toolkit task types the bot submits and delivers through
``apps.ai`` (ocr, transcribe, youtube, webpage, promptic). Everything else the
bot does (websocket/realtime, finance, chat, keyboards, blog publish) is not
measured here.

Clocks
  * Durations inside one process use ``time.monotonic()`` (submit, delivery).
  * Spans that cross a process or a restart (ingress -> accepted, toolkit end ->
    poll recovery) use UTC wall-clock timestamps and are clamped to >= 0.

Completion means the messenger API accepted our final message (renderer call
returned), never a read receipt.

Labels are fixed vocabularies; task/trace/user/chat IDs only go to the Redis
timeline hash ``task_timeline:<uid>`` (no message text, URLs or tokens).
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from utils.prom import REGISTRY, Counter, Gauge, Histogram

logger = logging.getLogger(__name__)

TASK_TYPES = ("ocr", "transcribe", "youtube", "webpage", "promptic")
CONTENT_TYPE_TO_TASK_TYPE = {
    "document": "ocr",
    "voice": "transcribe",
    "youtube": "youtube",
    "url": "webpage",
    "promptic": "promptic",
}
STAGES = ("submit", "webhook_delivery", "poll_recovery")
SOURCES = ("webhook", "poll")
DELIVERED = "delivered"
FAILED_NOTIFIED = "failed_notified"
FAILED_UNNOTIFIED = "failed_unnotified"
DELIVERY_MISSING = "delivery_missing"
DELIVERY_ERROR = "delivery_error"
CHAINED = "chained"
TIMEOUT = "timeout"
UNTRACKED = "untracked"
OUTCOMES = (
    DELIVERED, FAILED_NOTIFIED, FAILED_UNNOTIFIED, DELIVERY_MISSING,
    DELIVERY_ERROR, CHAINED, TIMEOUT, UNTRACKED, "ok", "error",
)  # fmt: skip
_ACCEPTED_OUTCOMES = frozenset({DELIVERED, FAILED_NOTIFIED})

TIMELINE_PREFIX = "task_timeline:"
TIMELINE_TTL = 14 * 24 * 3600  # keep two weeks for post-incident joins

STAGE_SECONDS = REGISTRY.register(
    Histogram(
        "mirza_bot_task_stage_seconds",
        "Bot-side task stage duration (submit, webhook_delivery, poll_recovery).",
        {"task_type": TASK_TYPES, "stage": STAGES, "outcome": OUTCOMES},
    )
)
E2E_SECONDS = REGISTRY.register(
    Histogram(
        "mirza_bot_task_e2e_seconds",
        "Bot ingress to accepted final messenger API response.",
        {"task_type": TASK_TYPES, "outcome": OUTCOMES, "source": SOURCES},
    )
)
TERMINAL_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_task_terminal_total",
        "Terminal task outcomes, counted once per task.",
        {"task_type": TASK_TYPES, "outcome": OUTCOMES, "source": SOURCES},
    )
)
DUPLICATE_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_task_duplicate_callbacks_total",
        "Terminal callbacks dropped because the task already had an outcome.",
        {"task_type": TASK_TYPES, "source": SOURCES},
    )
)
GAPS_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_task_timeline_gaps_total",
        "Measurements skipped for lack of data.",
        {"reason": ("no_ingress", "no_task_end", "timeline_store_error")},
    )
)
PENDING = REGISTRY.register(
    Gauge(
        "mirza_bot_pending_tasks",
        "Tasks submitted and not yet terminal, seen at the last poll.",
        {"task_type": TASK_TYPES},
    )
)
OLDEST_PENDING = REGISTRY.register(
    Gauge(
        "mirza_bot_oldest_pending_task_age_seconds",
        "Age of the oldest pending task at the last poll.",
        {"task_type": TASK_TYPES},
    )
)
# A long document is old but still moving; a stuck task stops reporting
# progress. Alerts use this, so a 117-page OCR (25 min, a page report every
# few seconds) is not called stuck.
LONGEST_IDLE = REGISTRY.register(
    Gauge(
        "mirza_bot_longest_idle_pending_task_seconds",
        "Longest time a pending task has gone without a progress report.",
        {"task_type": TASK_TYPES},
    )
)


def utc_iso(epoch: float) -> str:
    """Return an RFC 3339 UTC timestamp for a Unix epoch."""
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _epoch(value: object) -> float | None:
    """Parse an ISO timestamp (naive means UTC) or a number into an epoch."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


# ------------------------------------------------------------------ ingress

_ingress: ContextVar[float | None] = ContextVar("task_ingress_epoch", default=None)


@contextlib.contextmanager
def ingress_scope() -> Iterator[float]:
    """Bind the wall-clock moment the bot received the platform event."""
    existing = _ingress.get()
    if existing is not None:
        yield existing
        return
    now = time.time()
    token = _ingress.set(now)
    try:
        yield now
    finally:
        _ingress.reset(token)


def stamp_submission(meta: dict | None, *, replay: bool = False) -> dict | None:
    """
    Add ``ingress_at`` and ``task_attempt`` to task metadata (in place).

    Chained tasks copy their parent's metadata, so the original ingress time
    survives. A replay starts a new attempt and a new ingress.
    """
    if meta is None:
        return None
    if replay:
        meta.pop("ingress_at", None)
        meta["task_attempt"] = _attempt(meta) + 1
    else:
        meta.setdefault("task_attempt", 1)
    if _epoch(meta.get("ingress_at")) is None:
        ingress = _ingress.get()
        if ingress is not None:
            meta["ingress_at"] = ingress
    return meta


def _attempt(meta: dict) -> int:
    value = meta.get("task_attempt")
    return value if isinstance(value, int) and not isinstance(value, bool) else 1


# ----------------------------------------------------------------- timeline


def _redis() -> Any:
    from server.db import get_redis

    return get_redis()


async def record_submission(task_uid: str, task_type: str, meta: dict | None) -> None:
    """Persist the submit boundary; never raises."""
    meta = meta or {}
    fields = {
        "task_uid": task_uid,
        "task_type": task_type,
        "trace_id": str(meta.get("trace_id") or ""),
        "attempt": str(_attempt(meta)),
        "submitted_utc": utc_iso(time.time()),
    }
    parent = meta.get("task_uid")
    if parent and parent != task_uid:
        fields["parent_task_uid"] = str(parent)
    ingress = _epoch(meta.get("ingress_at"))
    if ingress is not None:
        fields["ingress_utc"] = utc_iso(ingress)
    await _write(task_uid, fields)


async def _write(task_uid: str, fields: dict[str, str]) -> None:
    redis = _redis()
    if redis is None:
        return
    key = f"{TIMELINE_PREFIX}{task_uid}"
    try:
        await redis.hset(key, mapping=fields)
        await redis.expire(key, TIMELINE_TTL)
    except Exception:
        GAPS_TOTAL.inc(reason="timeline_store_error")
        logger.warning("task timeline write failed for %s", task_uid, exc_info=True)


async def read_timeline(task_uid: str) -> dict[str, str]:
    """Return a task's timeline fields (empty without Redis or on error)."""
    redis = _redis()
    if redis is None:
        return {}
    try:
        raw = await redis.hgetall(f"{TIMELINE_PREFIX}{task_uid}")
    except Exception:
        logger.warning("task timeline read failed for %s", task_uid, exc_info=True)
        return {}

    def _text(value: object) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    return {_text(key): _text(value) for key, value in (raw or {}).items()}


async def claim_outcome(task_uid: str, outcome: str, source: str) -> bool:
    """
    Record the terminal outcome once; True only for the first caller.

    ``HSETNX`` makes webhook, poll and redelivered webhooks idempotent. Without
    Redis (tests) or on a Redis error every caller counts as first so an
    outcome is never silently lost.
    """
    redis = _redis()
    if redis is None:
        return True
    key = f"{TIMELINE_PREFIX}{task_uid}"
    try:
        first = bool(await redis.hsetnx(key, "terminal_outcome", outcome))
        if first:
            await _write(
                task_uid,
                {"terminal_source": source, "terminal_utc": utc_iso(time.time())},
            )
        return first
    except Exception:
        GAPS_TOTAL.inc(reason="timeline_store_error")
        logger.warning("task outcome claim failed for %s", task_uid, exc_info=True)
        return True


# ------------------------------------------------------------------- submit


@contextlib.asynccontextmanager
async def timed_submit(task_type: str) -> AsyncIterator[None]:
    """
    Time one bot -> toolkit task submission (monotonic).

    Every billable toolkit submission passes here, so it also marks the Bale or
    Telegram update being handled (if any) as having a side effect: a cut update
    is then never re-run, which would submit and charge a second time.
    """
    from apps.bots.runtime.inbox import note_side_effect

    await note_side_effect("submit")
    start = time.monotonic()
    outcome = "ok"
    try:
        yield
    except BaseException:
        outcome = "error"
        raise
    finally:
        STAGE_SECONDS.observe(
            time.monotonic() - start,
            task_type=task_type, stage="submit", outcome=outcome,
        )  # fmt: skip


# ----------------------------------------------------------------- delivery


@dataclass
class DeliveryProbe:
    """Mutable record of one terminal callback while it is delivered."""

    task_uid: str
    task_type: str
    source: str
    started: float = field(default_factory=time.monotonic)
    status: str | None = None
    task_end_at: object = None
    meta: dict = field(default_factory=dict)
    accepted_at: float | None = None
    duplicate: bool = False
    chained: bool = False
    untracked: bool = False
    errored: bool = False

    @property
    def terminal(self) -> bool:
        """Whether this callback carries a final task status."""
        return self.status in ("completed", "error")


_probe: ContextVar[DeliveryProbe | None] = ContextVar("task_probe", default=None)


@contextlib.asynccontextmanager
async def delivery_scope(
    task_uid: str,
    content_type: str,
    source: str,
    *,
    status: str | None,
    task_end_at: object = None,
) -> AsyncIterator[DeliveryProbe | None]:
    """Track one ``_deliver_result`` call; records metrics on exit."""
    task_type = CONTENT_TYPE_TO_TASK_TYPE.get(content_type)
    if task_type is None:
        yield None  # a content type this module does not measure
        return
    probe = DeliveryProbe(task_uid, task_type, source, status=status)
    probe.task_end_at = task_end_at
    token = _probe.set(probe)
    try:
        yield probe
    except BaseException:
        probe.errored = True
        raise
    finally:
        _probe.reset(token)
        if probe.terminal:
            await _finish(probe)


def _current() -> DeliveryProbe | None:
    return _probe.get()


def attach_meta(meta: dict) -> None:
    """Give the active probe the trusted routing metadata (ingress, attempt)."""
    if probe := _current():
        probe.meta = meta
        if meta.get("blog_publish"):
            probe.untracked = True


def mark_errored() -> None:
    """Record that this delivery attempt failed, even though the error was handled."""
    if probe := _current():
        probe.errored = True


def mark_accepted() -> None:
    """Record that the messenger API accepted the final message."""
    if (probe := _current()) and probe.accepted_at is None:
        probe.accepted_at = time.time()


def mark_duplicate() -> None:
    """Flag that the terminal callback lost the delivery claim."""
    if probe := _current():
        probe.duplicate = True


def mark_chained() -> None:
    """Record that a follow-up task took over and nothing is sent here."""
    if probe := _current():
        probe.chained = True


def _outcome(probe: DeliveryProbe) -> str:
    if probe.untracked:
        return UNTRACKED
    if probe.chained and not probe.errored:
        return CHAINED
    if probe.errored:
        return DELIVERY_ERROR
    accepted = probe.accepted_at is not None
    if probe.status == "error":
        return FAILED_NOTIFIED if accepted else FAILED_UNNOTIFIED
    return DELIVERED if accepted else DELIVERY_MISSING


async def _finish(probe: DeliveryProbe) -> None:
    try:
        if probe.duplicate:
            DUPLICATE_TOTAL.inc(task_type=probe.task_type, source=probe.source)
            return
        outcome = _outcome(probe)
        if not await claim_outcome(probe.task_uid, outcome, probe.source):
            DUPLICATE_TOTAL.inc(task_type=probe.task_type, source=probe.source)
            return
        TERMINAL_TOTAL.inc(
            task_type=probe.task_type, outcome=outcome, source=probe.source
        )
        if outcome in _ACCEPTED_OUTCOMES and probe.accepted_at is not None:
            _observe_accepted(probe, outcome)
    except Exception:  # metrics must never break delivery
        logger.warning("task outcome metrics failed", exc_info=True)


def _observe_accepted(probe: DeliveryProbe, outcome: str) -> None:
    accepted = probe.accepted_at or time.time()
    task_type = probe.task_type
    if probe.source == "webhook":
        STAGE_SECONDS.observe(
            time.monotonic() - probe.started,
            task_type=task_type, stage="webhook_delivery", outcome=outcome,
        )  # fmt: skip
    else:
        ended = _epoch(probe.task_end_at)
        if ended is None:
            GAPS_TOTAL.inc(reason="no_task_end")
        else:
            STAGE_SECONDS.observe(
                accepted - ended,
                task_type=task_type, stage="poll_recovery", outcome=outcome,
            )  # fmt: skip
    ingress = _epoch(probe.meta.get("ingress_at"))
    if ingress is None:
        GAPS_TOTAL.inc(reason="no_ingress")
        return
    E2E_SECONDS.observe(
        accepted - ingress, task_type=task_type, outcome=outcome, source=probe.source
    )
    logger.info(
        "task e2e task_type=%s outcome=%s source=%s attempt=%s seconds=%.3f",
        task_type, outcome, probe.source, _attempt(probe.meta), accepted - ingress,
    )  # fmt: skip


async def record_timeout(task: dict) -> None:
    """Count a task the poller gave up on before it became terminal."""
    task_type = task.get("task_type")
    if task_type not in TASK_TYPES:
        return
    try:
        if await claim_outcome(task["task_uid"], TIMEOUT, "poll"):
            TERMINAL_TOTAL.inc(task_type=task_type, outcome=TIMEOUT, source="poll")
    except Exception:
        logger.warning("task timeout metrics failed", exc_info=True)


def observe_pending(tasks: list[dict], now: float) -> None:
    """Refresh the pending gauges from one poller snapshot."""
    for task_type in TASK_TYPES:
        of_type = [t for t in tasks if t.get("task_type") == task_type]
        ages = [now - t.get("submitted_at", now) for t in of_type]
        idle = [now - _last_activity(t, now) for t in of_type]
        PENDING.set(len(ages), task_type=task_type)
        OLDEST_PENDING.set(max(ages, default=0), task_type=task_type)
        LONGEST_IDLE.set(max(idle, default=0), task_type=task_type)


def _last_activity(task: dict, now: float) -> float:
    """When a task last moved: its latest progress report, else its submission."""
    submitted = float(task.get("submitted_at") or now)
    return max(submitted, float(task.get("last_real_progress_at") or 0))
