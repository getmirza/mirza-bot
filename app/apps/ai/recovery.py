"""
Proactive recovery for failed and late requests.

Notice a request that failed or runs late, apologise, and still get the
result to the user.

Source: user request 2026-10-05 -- the bot must detect on its own when a
request breaks or misses the time a user expects, fix it, apologise to the
user, and deliver the result after the fix instead of asking them to resend.

- Failure: a generic processing error is replayed once automatically
  (most failures are transient provider/worker errors). Only if the retry
  also fails does the user get an apology and the admin a replay button.
- Delay: each task type has an expected duration. A task with no real
  progress for longer than that gets one apology to the user and an admin
  alert; the result is still delivered when it finishes or is replayed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from server.db import get_redis
from utils.i18n import text

if TYPE_CHECKING:
    from apps.ai.replay import ReplayOutcome

logger = logging.getLogger(__name__)

# How long a user reasonably waits for each task type before a request
# counts as late. OCR is measured from the last real page-progress update,
# so a long document that keeps moving never counts as late.
EXPECTED_SECONDS: dict[str, float] = {
    "webpage": 120,
    "youtube": 180,
    "promptic": 180,
    "transcribe": 180,
    "ocr": 600,
}
DEFAULT_EXPECTED_SECONDS = 600.0
# Transcription time grows with the audio: add this much per audio second.
TRANSCRIBE_SECONDS_PER_AUDIO_SECOND = 0.5
# Without a known duration, allow for a long recording.
TRANSCRIBE_UNKNOWN_DURATION_SECONDS = 600.0

# Every apology starts with one of these, so watchdogs never count it as
# the final answer to a request.
APOLOGY_PREFIXES = ("هنوز نتونستم", "هنوز دارم", "پوزش", "Sorry")
NON_FINAL_PREFIXES = (
    "دارم",
    "درخواستت توی صف",
    "در حال",
    "Processing",
    # A promise that the choices or the result follow (credit_short_first,
    # credit_short_wait, free_offer_accepted, free_choice_accepted).
    "فایلت هنوز کامل به دستم نرسیده",
    "Your file has not fully arrived yet",
    "اعتبارت برای این فایل کافی نیست: حدود",
    "Your credit is not enough for this file: it needs",
    "باشه، با مدل رایگان",
    "OK, using the free model",
    "OK, I will run it on the free model",
    *APOLOGY_PREFIXES,
)

# Seconds to wait before each new auto-retry attempt when the Toolkit
# refuses the connection. On a restart the Toolkit fails its interrupted
# tasks and sends their error webhooks before it accepts connections
# (MIRZA-BOT-1L: ready about 5 s later). A refused connection never
# reached the Toolkit, so trying again cannot start or charge a task twice.
CONNECT_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0, 20.0)

_DELAY_CLAIM_PREFIX = "recovery_delay_apology:"
_DELAY_CLAIM_TTL = 86400


def expected_seconds(task: dict) -> float:
    """Return the expected processing time for a pending task."""
    task_type = str(task.get("task_type") or "")
    base = EXPECTED_SECONDS.get(task_type, DEFAULT_EXPECTED_SECONDS)
    if task_type != "transcribe":
        return base
    meta = task.get("meta_data") or {}
    duration = meta.get("audio_duration_seconds")
    if isinstance(duration, int | float) and not isinstance(duration, bool):
        return base + float(duration) * TRANSCRIBE_SECONDS_PER_AUDIO_SECOND
    return TRANSCRIBE_UNKNOWN_DURATION_SECONDS


def is_overdue(task: dict, now: float) -> bool:
    """Return True when a task made no real progress for longer than expected."""
    submitted = float(task.get("submitted_at") or now)
    last_activity = max(submitted, float(task.get("last_real_progress_at") or 0))
    return now - last_activity > expected_seconds(task)


def _locale(meta: dict) -> str:
    return str(meta.get("locale") or "fa")


def failure_ref(meta: dict) -> str:
    """
    The code a user forwards to support: the trace's last 8 hex digits.

    ``/trace`` and the event log find a request by it. Falls back to the
    task uid's tail for the rare task stored without a trace.
    """
    from utils.tracing import trace_ref

    ref = trace_ref(str(meta.get("trace_id") or "")) if meta.get("trace_id") else ""
    if ref:
        return ref
    uid = str(meta.get("task_uid") or meta.get("uid") or "")
    return uid.replace("-", "")[-8:] or "-"


def failed_apology_text(meta: dict) -> str:
    """User text for a request that failed, with the code to forward to support."""
    return text(
        "messages.task_failed_apology", locale=_locale(meta), ref=failure_ref(meta)
    )


async def _claim_delay_apology(meta: dict) -> bool:
    redis = get_redis()
    if redis is None:
        return True
    request_id = meta.get("reply_to_message_id") or meta.get("message_id")
    key = f"{_DELAY_CLAIM_PREFIX}{meta.get('chat_id')}:{request_id}"
    return bool(await redis.set(key, "1", nx=True, ex=_DELAY_CLAIM_TTL))


async def apologize_for_delay(meta: dict) -> bool:
    """Reply once to a late request; return True when the apology was sent."""
    from apps.ai.routes import _as_chat_id, _as_message_id
    from apps.bots.common.renderer_registry import get_renderer

    chat_id = _as_chat_id(meta.get("chat_id"))
    renderer = get_renderer(str(meta.get("bot_name") or ""))
    if not (chat_id and renderer):
        return False
    if not await _claim_delay_apology(meta):
        return False
    try:
        await renderer.send_text(
            chat_id,
            text("messages.task_delayed_apology", locale=_locale(meta)),
            reply_to=_as_message_id(meta.get("reply_to_message_id")),
        )
    except Exception:
        logger.exception("recovery: delay apology failed for chat %s", chat_id)
        return False
    return True


async def auto_retry(task_uid: str, meta: dict[str, Any]) -> bool:
    """
    Replay a failed task once without user action; True when resubmitted.

    A task that is itself a replay is not retried again, so a permanent
    failure reaches the admin after two attempts instead of looping.
    """
    if meta.get("retry_of") or meta.get("blog_publish"):
        return False
    from apps.ai.replay import ReplayError, replay_task

    try:
        outcome = await _replay_when_reachable(replay_task, task_uid)
    except ReplayError as exc:
        logger.info("recovery: no auto retry for %s: %s", task_uid, exc)
        return False
    except Exception:
        logger.exception("recovery: auto retry failed for %s", task_uid)
        return False
    logger.info("recovery: auto retry %s -> %s", task_uid, outcome.new_uid)
    return True


async def _replay_when_reachable(
    replay_task: Callable[[str], Awaitable[ReplayOutcome]], task_uid: str
) -> ReplayOutcome:
    """Run ``replay_task``, waiting out a Toolkit that is not listening yet."""
    for delay in CONNECT_RETRY_DELAYS:
        try:
            return await replay_task(task_uid)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.warning(
                "recovery: toolkit unreachable for %s (%s); retry in %ss",
                task_uid,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    return await replay_task(task_uid)


async def recover_failed_task(task_uid: str, meta: dict[str, Any]) -> str | None:
    """
    Handle a failure that is ours to fix.

    Return None when an automatic retry is running (the user sees nothing
    new), otherwise the apology text to show the user.
    """
    if await auto_retry(task_uid, meta):
        return None
    return failed_apology_text(meta)
