"""
The bot's steps of each request, sent to the shared event log.

One line per real step (message in, button, task submitted, reply out,
delivery, purchase, support case) goes to ai-toolkit ``POST /trace/events``,
where ``/trace`` reads it back for 14 days. Events carry references
(``msg:mirza://telegram/<bot>/<chat>/<message>``, ``task:<uid>``), never user
text. Sending is batched in the background: it never delays or fails a user
request; what cannot be sent after a few tries is dropped and counted.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, datetime

from server.config import Settings
from utils.clients.toolkit import toolkit_client
from utils.prom import REGISTRY, Counter
from utils.tracing import get_trace_id, sanitize_trace_id

logger = logging.getLogger(__name__)

SERVICE = "bot"
BATCH = 100
FLUSH_SECONDS = 1.0
MAX_QUEUE = 5000
MAX_TRIES = 3
_STEP = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
_REF = re.compile(r"[a-z_]{1,16}:\S{1,200}")

EVENTS_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_trace_events_total",
        "Request events sent to the event log, or dropped (never fails a request).",
        {"outcome": ("sent", "dropped")},
    )
)

_queue: list[dict] = []
_flusher: asyncio.Task[None] | None = None


def msg_ref(platform: object, bot: object, chat: object, message: object) -> str:
    """Reference to one messenger message: ``msg:mirza://<platform>/<bot>/<chat>/<id>``."""
    return f"msg:mirza://{platform or '-'}/{bot or '-'}/{chat}/{message}"


def parse_msg_ref(ref: str) -> tuple[str, str, str, str] | None:
    """Split a ``msg:`` reference into platform, bot, chat and message id."""
    if not ref.startswith("msg:mirza://"):
        return None
    parts = ref.removeprefix("msg:mirza://").split("/")
    return (parts[0], parts[1], parts[2], parts[3]) if len(parts) == 4 else None


def emit(
    step: str,
    *,
    status: str = "info",
    refs: list[str] | tuple[str, ...] = (),
    detail: object = None,
    duration_ms: float | None = None,
    trace_id: str | None = None,
    parent_trace_id: str | None = None,
    client: str | None = SERVICE,
) -> None:
    """Queue one step of the active request; never raises, never waits."""
    try:
        trace = sanitize_trace_id(trace_id) or get_trace_id()
        if not trace or not Settings.mirza_events_api_key:
            return
        if not _STEP.fullmatch(step):
            EVENTS_TOTAL.inc(outcome="dropped")
            return
        event: dict = {
            "trace_id": trace,
            "ts": datetime.now(UTC).isoformat(),
            "service": SERVICE,
            "step": step,
            "status": status,
            "refs": [r for r in refs if r and _REF.fullmatch(str(r))][:8],
        }
        if parent := sanitize_trace_id(parent_trace_id):
            event["parent_trace_id"] = parent
        if detail not in (None, ""):
            event["detail"] = str(detail)[:300]
        if duration_ms is not None:
            event["duration_ms"] = max(0, round(duration_ms))
        if client:
            event["client"] = client
        if len(_queue) >= MAX_QUEUE:
            _queue.pop(0)
            EVENTS_TOTAL.inc(outcome="dropped")
        _queue.append(event)
        _ensure_flusher()
    except Exception:
        logger.debug("request event not queued", exc_info=True)


def _ensure_flusher() -> None:
    global _flusher  # noqa: PLW0603 -- one flusher per process
    if _flusher is not None and not _flusher.done():
        return
    try:
        _flusher = asyncio.get_running_loop().create_task(_run())
    except RuntimeError:
        return  # no loop (import-time or sync tests): events wait for the next emit


async def _run() -> None:
    while _queue:
        await asyncio.sleep(FLUSH_SECONDS)
        await flush()


async def _post(batch: list[dict]) -> None:
    async with toolkit_client(request_timeout=5.0) as client:
        response = await client.post(
            "/trace/events",
            json=batch,
            headers={"X-Mirza-Events-Key": str(Settings.mirza_events_api_key)},
        )
        response.raise_for_status()


async def flush() -> None:
    """Send everything queued now, in batches; drop a batch after MAX_TRIES."""
    while _queue:
        batch = _queue[:BATCH]
        del _queue[:BATCH]
        for attempt in range(MAX_TRIES):
            try:
                await _post(batch)
                EVENTS_TOTAL.inc(len(batch), outcome="sent")
                break
            except Exception as exc:
                if attempt + 1 == MAX_TRIES:
                    EVENTS_TOTAL.inc(len(batch), outcome="dropped")
                    logger.warning(
                        "request events dropped count=%s error=%s",
                        len(batch),
                        type(exc).__name__,
                    )
                else:
                    await asyncio.sleep(0.5 * (attempt + 1))


class Timer:
    """Milliseconds since creation, for ``duration_ms``."""

    def __init__(self) -> None:
        """Start now."""
        self.start = time.monotonic()

    def ms(self) -> float:
        """Elapsed milliseconds."""
        return (time.monotonic() - self.start) * 1000
