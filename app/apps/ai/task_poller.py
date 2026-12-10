"""Background poller — fallback for when AI-service webhooks fail to fire."""

from __future__ import annotations

import asyncio
import logging
import time

from apps.ai import pending_tasks, task_lifecycle
from apps.ai.routes import _as_chat_id, _as_message_id
from apps.ai.schemas import TaskWebhookPayload
from utils import background
from utils.i18n import text
from utils.work_scope import work_scope

POLL_INTERVAL = 30
# Absolute safety-net ceiling for a task the poller can no longer confirm
# is alive (e.g. the toolkit service is down, or a task got stuck without
# ever reaching a terminal status). A task that's still confirmed
# "processing" on every poll never hits this -- see touch() in
# pending_tasks, called below whenever a poll confirms the task is alive.
MAX_TASK_AGE_SECONDS = 14400  # 4 hours
# Non-transcription tasks retain a periodic heartbeat. Transcription uses
# persisted toolkit phases instead of elapsed-time updates.
PROGRESS_NOTIFY_INTERVAL = 30

logger = logging.getLogger(__name__)


_FALLBACK_KEYS = (
    "is_free_fallback",
    "fallback_tier",
    "fallback_state",
    "fallback_notice",
)


def _fallback_fields(data: dict | None) -> dict:
    """Grace-tier markers from a toolkit task JSON, ready for the webhook payload."""
    data = data or {}
    fields = {key: data.get(key) for key in _FALLBACK_KEYS}
    fields["is_free_fallback"] = bool(fields["is_free_fallback"])
    return fields


async def _fetch_fallback_fields(task: dict) -> dict:
    """Best-effort read of grace markers and provider_meta when only text was fetched."""
    from utils.clients.toolkit import toolkit_client

    mapped = _FETCH_MAP.get(task["task_type"])
    if not mapped:
        return _fallback_fields(None)
    try:
        async with toolkit_client() as c:
            resp = await c.get(f"{mapped[0]}/{task['task_uid']}")
            resp.raise_for_status()
            data = resp.json()
    except Exception:
        logger.debug("Poller: fallback markers unavailable for %s", task["task_uid"])
        return _fallback_fields(None)
    fields = _fallback_fields(data if isinstance(data, dict) else None)
    if isinstance(data, dict) and isinstance(data.get("provider_meta"), dict):
        fields["provider_meta"] = data["provider_meta"]
    return fields


async def _handle_completed_task(task: dict) -> None:
    from apps.ai.clients import (
        OCRClient,
        PrompticClient,
        TranscribeClient,
        WebpageClient,
        YoutubeClient,
    )
    from apps.ai.routes import _deliver_result

    meta = task.get("meta_data") or {}
    task_uid = task["task_uid"]
    task_type = task["task_type"]

    if meta.get("auto_structure_failed"):
        from apps.ai.routes import _original_transcript

        raw = await _original_transcript(meta, str(task.get("user_id") or ""))
        await _deliver_result(
            TaskWebhookPayload(uid=task_uid, task_status="completed", result=raw),
            "voice", source="poll",
        )
        return

    try:
        if task_type == "ocr":
            result = await OCRClient.get_result(task_uid)
            content_type = "document"
        elif task_type == "transcribe":
            result = await TranscribeClient.get_result(task_uid)
            content_type = "voice"
        elif task_type == "youtube":
            result = await YoutubeClient.get_result(task_uid)
            content_type = "url"
        elif task_type == "webpage":
            result = await WebpageClient.get_result(task_uid)
            content_type = "url"
        elif task_type == "promptic":
            result = await PrompticClient.get_result(task_uid)
            content_type = "promptic"
        else:
            logger.warning("Unknown task type %s for task %s", task_type, task_uid)
            return

        payload = TaskWebhookPayload(
            uid=task_uid,
            task_status="completed",
            meta_data=meta,
            result=result,
            **await _fetch_fallback_fields(task),
        )
        await _deliver_result(payload, content_type, source="poll")
        await pending_tasks.remove(task_uid)
        logger.info("Poller: task %s (%s) completed", task_uid, task_type)

    except Exception:
        logger.exception("Poller: failed to process completed task %s", task_uid)


async def _notify_progress(task: dict, now: float) -> None:
    """
    Edit a transcription message for a persisted phase, or heartbeat other tasks.

    Best-effort: any failure here must not affect the task's own lifecycle
    (unlike ``_notify_timeout``, the pending record is never removed).
    """
    from apps.bots.common.renderer_registry import get_renderer

    task_uid = task["task_uid"]
    task_type = task.get("task_type")
    meta = task.get("meta_data") or {}
    phase = task.get("processing_phase")
    if task_type == "transcribe":
        phase_keys = {
            "queued": "messages.transcribe_queued",
            "video_audio_extraction": "messages.transcribe_extracting_audio",
            "soniox_transcription": "messages.transcribe_running",
            "economy_transcription": "messages.transcribe_running",
            "structuring": "messages.transcribe_structuring",
            "delivery": "messages.transcribe_delivering",
        }
        if phase not in phase_keys:
            return
        from apps.ai import delivery_ledger

        try:
            if not await delivery_ledger.advance_progress(task_uid, phase):
                return
        except Exception:
            logger.exception("Poller: failed to persist phase for task %s", task_uid)
            return
    chat_id = _as_chat_id(meta.get("chat_id"))
    message_id = _as_message_id(meta.get("message_id"))
    bot_name = meta.get("bot_name")
    locale = meta.get("locale", "fa")

    if chat_id and bot_name:
        renderer = get_renderer(str(bot_name))
        if renderer and message_id is not None:
            try:
                from apps.bots.common.pricing import with_estimate

                if task_type == "transcribe":
                    status_text = text(phase_keys[phase], locale=locale)
                else:
                    from apps.bots.common.actions import processing_status_text
                    from apps.bots.common.progress_text import page_status_text

                    elapsed = now - task["submitted_at"]
                    if task.get("pages_total"):
                        status_text = page_status_text(
                            int(task.get("pages_done") or 0),
                            int(task["pages_total"]),
                            elapsed,
                            locale,
                        )
                    else:
                        status_text = processing_status_text(
                            meta.get("action_name"),
                            locale=locale,
                            elapsed_seconds=elapsed,
                        )

                await renderer.edit_message(
                    chat_id,
                    message_id,
                    with_estimate(
                        status_text, meta.get("estimate_line"), meta.get("eta_line")
                    ),
                )
            except Exception:
                logger.exception(
                    "Poller: failed to send progress update for task %s", task_uid
                )

    try:
        await pending_tasks.mark_progress_notified(task_uid, now)
    except Exception:
        logger.exception("Poller: failed to record progress notice for %s", task_uid)


async def _notify_timeout(task: dict) -> None:
    from apps.ai import delivery_ledger
    from apps.ai.recovery import failed_apology_text
    from apps.bots.common import feedback_cases
    from apps.bots.common.renderer_registry import get_renderer

    meta = task.get("meta_data") or {}
    task_uid = task["task_uid"]
    chat_id = _as_chat_id(meta.get("chat_id"))
    message_id = _as_message_id(meta.get("message_id"))
    bot_name = meta.get("bot_name")
    locale = meta.get("locale", "fa")

    if chat_id and bot_name:
        renderer = get_renderer(str(bot_name))
        if renderer and message_id is not None:
            try:
                # The watchdog already alerted the admin with this task's uid
                # long before this ceiling, so promise the result, not a retry.
                await renderer.edit_message(
                    chat_id,
                    message_id,
                    failed_apology_text({**meta, "task_uid": task_uid}),
                )
            except Exception:
                logger.exception("Poller: failed to send timeout for task %s", task_uid)
        else:
            logger.error("Poller: no renderer for bot %s (timeout)", bot_name)

    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid},
        {
            "$set": {"delivery_state": "escalated", "processing_state": "timeout"},
        },
    )
    await feedback_cases.for_task(task)
    await pending_tasks.remove(task_uid)
    await task_lifecycle.record_timeout(task)
    logger.warning("Poller: task %s timed out", task_uid)


_CONTENT_TYPE_MAP = {
    "ocr": "document",
    "transcribe": "voice",
    "youtube": "youtube",
    "webpage": "url",
    "promptic": "promptic",
}
_FETCH_MAP: dict[str, tuple[str, str]] = {
    "ocr": ("/ocrs", "OCR"),
    "transcribe": ("/transcribes", "Transcribe"),
    "youtube": ("/youtube", "YouTube"),
    "webpage": ("/webpages", "Webpage"),
    "promptic": ("/promptic", "Promptic"),
}


# ai-toolkit codes for files the local speech model refused (see routes).
LOCAL_STT_REFUSAL_CODES = frozenset({"unsupported_language", "no_clear_speech"})
# Toolkit task meta the result notes read; the rest of the stored routing
# meta stays the bot's own.
_TOOLKIT_NOTE_KEYS = ("economy_language", "served_by", "hedged")


def _with_toolkit_notes(task_meta: dict, data: dict) -> dict:
    """Return the bot's meta plus the toolkit's result-note markers."""
    toolkit_meta = data.get("meta_data") or {}
    notes = {
        key: toolkit_meta[key] for key in _TOOLKIT_NOTE_KEYS if key in toolkit_meta
    }
    return {**task_meta, **notes} if notes else task_meta


async def _handle_poll_completed(task: dict, data: dict, label: str, ct: str) -> None:
    from apps.ai.routes import _deliver_result

    task_uid = task["task_uid"]
    task_meta = task.get("meta_data") or {}
    result = data.get("result") or ""

    if not result:
        payload = TaskWebhookPayload(
            uid=task_uid,
            task_status="error",
            meta_data=task_meta,
            # Same answer as the webhook: an empty transcript means no speech.
            task_report="no_speech" if ct == "voice" else "completed_without_result",
            task_end_at=data.get("task_end_at"),
        )
        await _deliver_result(payload, ct, source="poll")
        await pending_tasks.remove(task_uid)
        logger.warning(
            "Poller: %s task %s completed with empty result", label, task_uid
        )
        return

    payload = TaskWebhookPayload(
        uid=task_uid,
        task_status="completed",
        meta_data=_with_toolkit_notes(task_meta, data),
        result=result,
        task_end_at=data.get("task_end_at"),
        provider_meta=data.get("provider_meta"),
        **_fallback_fields(data),
    )
    await _deliver_result(payload, ct, source="poll")
    await pending_tasks.remove(task_uid)
    logger.info("Poller: %s task %s completed", label, task_uid)


async def _handle_poll_error(task: dict, data: dict, label: str, ct: str) -> None:
    from apps.ai.routes import _deliver_result

    task_uid = task["task_uid"]
    task_meta = task.get("meta_data") or {}
    error_result = data.get("result") or data.get("error") or "Unknown error"
    if str(data.get("task_report") or "").strip() in LOCAL_STT_REFUSAL_CODES:
        # A deliberate refusal (ai-toolkit 0.1.115) keeps its own message.
        error_result = str(data["task_report"]).strip()
    logger.warning("Poller: %s task %s error: %s", label, task_uid, error_result[:200])

    payload = TaskWebhookPayload(
        uid=task_uid,
        task_status="error",
        meta_data=task_meta,
        task_report=str(error_result),
        task_end_at=data.get("task_end_at"),
    )
    await _deliver_result(payload, ct, source="poll")
    await pending_tasks.remove(task_uid)


async def _handle_still_processing(task: dict, submitted_at: float, now: float) -> None:
    # Confirmed alive and still working -- refresh its TTL so a legitimately
    # long-running job never expires out from under itself mid-task.
    await pending_tasks.touch(task["task_uid"])
    last_notified = task.get("last_progress_notified_at", submitted_at)
    if now - last_notified >= PROGRESS_NOTIFY_INTERVAL:
        await _notify_progress(task, now)


async def _notify_transcription_phase(task: dict, data: dict, now: float) -> bool:
    """Notify a transcription phase, including an explicit structuring child."""
    task_type = task.get("task_type")
    structure_child = (
        task_type == "promptic"
        and task.get("meta_data", {}).get("action_name") == "structure"
    )
    if task_type != "transcribe" and not structure_child:
        return False
    phase = "structuring" if structure_child else data.get("processing_phase")
    if phase:
        task["task_type"] = "transcribe"
        task["processing_phase"] = phase
        await _notify_progress(task, now)
    return True


# In-process Toolkit work dies with a Toolkit restart (deploy, crash); the row
# then never changes again. Provider jobs (transcribe) recover on their own.
RESUBMIT_TASK_TYPES = frozenset({"ocr", "webpage", "youtube", "promptic"})
# A backstop: ai-toolkit resumes or fails interrupted work itself at startup.
# Far above any normal run (3x the expected time, at least 30 minutes).
STALL_MIN_SECONDS = 30 * 60
STALL_FACTOR = 3


def _toolkit_updated_at(data: dict) -> float | None:
    from datetime import UTC, datetime

    raw = data.get("updated_at") or data.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


async def _resubmit_if_lost(task: dict, data: dict, now: float) -> bool:
    """
    Resubmit once a Toolkit task whose row has been frozen far too long.

    A running OCR or prompt task updates its row (progress) far more often;
    a row frozen this long was lost by a Toolkit restart (2026-10-29: a PDF
    OCR killed by a deploy kept the user waiting 45 minutes). Only once per
    request (``retry_of``); a second stall times out normally.
    """
    meta = task.get("meta_data") or {}
    if task.get("task_type") not in RESUBMIT_TASK_TYPES or meta.get("retry_of"):
        return False
    from apps.ai.recovery import expected_seconds

    updated = _toolkit_updated_at(data)
    stall = max(STALL_MIN_SECONDS, STALL_FACTOR * expected_seconds(task))
    if updated is None or now - updated < stall:
        return False
    from apps.ai import request_events
    from apps.ai.replay import ReplayError, replay_task

    old_uid = task["task_uid"]
    try:
        outcome = await replay_task(old_uid, task["task_type"], force=True)
    except ReplayError as exc:
        logger.warning("Poller: lost task %s not resubmitted: %s", old_uid, exc)
        return False
    from apps.ai import delivery_ledger

    await delivery_ledger.mark_replaced(old_uid, outcome.new_uid)
    await pending_tasks.remove(old_uid)
    logger.warning(
        "Poller: %s task %s frozen %.0fs; resubmitted as %s",
        task["task_type"], old_uid, now - updated, outcome.new_uid,
    )  # fmt: skip
    request_events.emit(
        "task.resubmitted",
        status="info",
        refs=[f"task:{old_uid}", f"task:{outcome.new_uid}"],
        trace_id=meta.get("trace_id"),
        detail=f"frozen {round((now - updated) / 60)} min in toolkit",
    )
    return True


async def ask_free_choice(task: dict) -> None:
    """
    Ask once whether a credit-short transcription may run on the free tier.

    The task stays pending and waits for the tap (see callbacks/free_choice).
    The ledger is marked as asked only after the question was really shown, so
    a failed edit is retried on the next poll and never leaves a silent task.
    """
    from apps.ai import delivery_ledger, free_choice, request_events
    from apps.bots.common import keyboards
    from apps.bots.common.renderer_registry import get_renderer

    task_uid = task["task_uid"]
    if await free_choice.is_awaiting(task_uid):
        await pending_tasks.touch(task_uid)
        return

    meta = task.get("meta_data") or {}
    chat_id = _as_chat_id(meta.get("chat_id"))
    message_id = _as_message_id(meta.get("message_id"))
    bot_name = meta.get("bot_name")
    locale = meta.get("locale", "fa")
    renderer = get_renderer(str(bot_name)) if bot_name else None
    if not (chat_id and renderer and message_id is not None):
        # Nobody can answer: end the task explicitly instead of leaving it waiting.
        logger.error("Poller: free-tier question for %s has no chat to reach", task_uid)
        if await _decline_on_toolkit(task_uid):
            await free_choice.close_declined(task_uid, "free_choice_unreachable")
        return

    try:
        await renderer.edit_message(
            chat_id,
            message_id,
            text("messages.free_choice_question", locale=locale),
            inline_keyboard=keyboards.free_choice_keyboard(task_uid, locale),
        )
    except Exception:
        logger.exception(
            "Poller: could not show the free-tier question for %s", task_uid
        )
        return
    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid}, {"$set": {"processing_state": free_choice.AWAITING}}
    )
    await pending_tasks.touch(task_uid)
    request_events.emit(
        "free_choice.asked",
        status="info",
        refs=[f"task:{task_uid}"],
        trace_id=meta.get("trace_id"),
    )
    logger.info("Poller: free-tier choice asked for task %s", task_uid)


async def _show_declined(task: dict) -> None:
    """Show the decline and top-up button; best effort, the delivery is closed."""
    from apps.bots.common import keyboards
    from apps.bots.common.renderer_registry import get_renderer

    meta = task.get("meta_data") or {}
    chat_id = _as_chat_id(meta.get("chat_id"))
    message_id = _as_message_id(meta.get("message_id"))
    bot_name = meta.get("bot_name")
    renderer = get_renderer(str(bot_name)) if bot_name else None
    if not (chat_id and renderer and message_id is not None):
        return
    try:
        await renderer.edit_message(
            chat_id,
            message_id,
            text(
                "messages.free_choice_declined",
                locale=meta.get("locale", "fa"),
            ),
            inline_keyboard=keyboards.buy_credits_keyboard(),
        )
    except Exception:
        logger.exception(
            "Poller: could not show the declined question for %s", task["task_uid"]
        )


async def _decline_on_toolkit(task_uid: str) -> bool:
    """Tell the toolkit the question is declined; False when not confirmed."""
    try:
        await _send_free_choice_answer(task_uid, "decline")
    except Exception:
        logger.exception(
            "Poller: could not decline free-tier question for %s", task_uid
        )
        return False
    return True


async def _close_overdue(task: dict) -> None:
    """Past the wait limit: an unanswered question is declined, the rest time out."""
    if not await expire_free_choice(task):
        await _notify_timeout(task)


async def expire_free_choice(task: dict) -> bool:
    """
    Close a question nobody answered within the wait limit, as a decline.

    Returns False when the task is not waiting for an answer (or the toolkit
    already has one): the caller then applies the normal timeout.
    """
    from apps.ai import free_choice

    task_uid = task["task_uid"]
    if not await free_choice.is_awaiting(task_uid):
        return False
    try:
        status = await _send_free_choice_answer(task_uid, "decline")
    except Exception:
        logger.exception("Poller: could not expire free-tier question for %s", task_uid)
        return True  # keep the task; the next poll retries
    if status == 409:
        return False
    await _show_declined(task)
    await free_choice.close_declined(task_uid, "free_choice_expired")
    logger.warning("Poller: free-tier question for %s expired unanswered", task_uid)
    return True


async def _handle_free_choice_state(task: dict, data: dict) -> bool:
    """Handle a credit-short transcription waiting for the free-tier answer."""
    from apps.ai import free_choice

    state = data.get("fallback_state")
    if state == "declined":
        # Declined by the tap, or expired by the toolkit while the bot was down.
        # The user must learn the outcome either way; showing it again is a
        # plain edit to the same message.
        await _show_declined(task)
        await free_choice.close_declined(task["task_uid"], free_choice.DECLINED_CODE)
        return True
    if state == "needs_choice":
        await ask_free_choice(task)
        return True
    return False


async def _send_free_choice_answer(task_uid: str, choice: str) -> int:
    from apps.ai.clients import TranscribeClient

    return await TranscribeClient.choose_free_fallback(task_uid, choice)


async def _poll_task(task: dict, now: float) -> None:
    """Check one pending task under the trace ID it was submitted with."""
    from utils.clients.toolkit import toolkit_client

    with work_scope("job.task_poll", (task.get("meta_data") or {}).get("trace_id")):
        submitted_at = task.get("submitted_at", now)
        if now - submitted_at > MAX_TASK_AGE_SECONDS:
            await _close_overdue(task)
            return

        mapped = _FETCH_MAP.get(task["task_type"])
        if not mapped:
            return
        endpoint, label = mapped

        try:
            async with toolkit_client() as c:
                resp = await c.get(f"{endpoint}/{task['task_uid']}")
                resp.raise_for_status()
                data = resp.json()
        except Exception:
            logger.debug("Poller: failed to fetch %s task %s", label, task["task_uid"])
            return

        if await _handle_free_choice_state(task, data):
            return

        status = data.get("task_status")
        if status not in ("completed", "error") and await _resubmit_if_lost(
            task, data, now
        ):
            return
        if status not in ("completed", "error"):
            from apps.ai import delivery_ledger

            state = (
                "queued" if status in {"init", "queued", "pending"} else "processing"
            )
            task["processing_state"] = state
            is_transcription = await _notify_transcription_phase(task, data, now)
            await delivery_ledger.collection().update_one(
                {"task_uid": task["task_uid"]}, {"$set": {"processing_state": state}}
            )
            if is_transcription:
                await pending_tasks.touch(task["task_uid"])
            else:
                await _handle_still_processing(task, submitted_at, now)
            return

        ct = _CONTENT_TYPE_MAP.get(task["task_type"], "document")
        from apps.ai.delivery_order import DeliveryHeld

        try:
            if status == "completed":
                await _handle_poll_completed(task, data, label, ct)
            elif status == "error":
                await _handle_poll_error(task, data, label, ct)
        except DeliveryHeld:
            # An earlier voice reply of this chat goes first; the task stays
            # pending and the next poll round tries again.
            logger.debug("Poller: task %s held for order", task["task_uid"])


async def _poll_once() -> None:
    try:
        tasks = await pending_tasks.all_pending()
    except Exception as exc:
        name = type(exc).__name__
        module = type(exc).__module__ or ""
        if name in {
            "TimeoutError",
            "ConnectionError",
            "ConnectionResetError",
        } or (
            "redis" in module and name.endswith(("Error", "Timeout", "TimeoutError"))
        ):
            logger.warning(
                "Poller: transient redis failure fetching pending tasks: %s: %s",
                name,
                exc,
            )
            return
        logger.exception("Poller: failed to fetch pending tasks")
        return

    now = time.time()
    # Refresh even when nothing is pending, or gauges retain stale non-zero data.
    # An open free-tier question must not age the "stuck task" gauges.
    from apps.ai import free_choice

    try:
        waiting = await free_choice.awaiting_uids()
    except Exception:
        logger.warning("Poller: could not read open questions", exc_info=True)
        waiting = set()
    # Past the wait limit it should have expired, so it shows up again.
    task_lifecycle.observe_pending(
        [
            t
            for t in tasks
            if t.get("task_uid") not in waiting
            or now - t.get("submitted_at", now) > MAX_TASK_AGE_SECONDS
        ],
        now,
    )
    from apps.bots.common.typing_keepalive import release_stale_tasks

    await release_stale_tasks({str(t.get("task_uid")) for t in tasks})
    if not tasks:
        return

    for task in tasks:
        await _poll_task(task, now)


async def run_task_poller() -> None:
    """Long-running coroutine — call from app lifespan."""
    logger.info(
        "Task poller started (interval=%ds, max_age=%ds)",
        POLL_INTERVAL,
        MAX_TASK_AGE_SECONDS,
    )
    while True:
        await asyncio.sleep(POLL_INTERVAL)
        with work_scope("job.task_poller"):
            await _poll_once()


def start_task_poller() -> None:
    """Start the long-running task poller without blocking app startup."""
    task = background.track(
        asyncio.create_task(run_task_poller(), name="ai-task-poller")
    )

    def _log_result(done: asyncio.Task) -> None:
        if done.cancelled():
            return
        try:
            done.result()
        except Exception:
            logger.exception("Task poller failed")

    task.add_done_callback(_log_result)
