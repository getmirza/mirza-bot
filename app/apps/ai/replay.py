"""
Re-run a failed AI Toolkit task and deliver the result to the original user.

A failed task used to be final: the user saw the error message and the
result never arrived, even after the cause was fixed (reported 2026-10-05).
Replaying submits the same source (file, URL, video, or prompt) with the
original routing meta, so the normal webhook delivery replies to the user's
original message. Entry points: the button on the admin error alert, the
admin ``/replay <uid>`` command, and ``scripts/replay_tasks.py``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from apps.ai import task_lifecycle
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext
from server.db import get_redis
from utils.clients.toolkit import toolkit_client
from utils.i18n import text

logger = logging.getLogger(__name__)

# Order matters only for uid lookups without a known type; a uid exists in
# exactly one collection, so a wrong guess is a cheap 404.
TASK_PATHS: dict[str, str] = {
    "transcribe": "/transcribes",
    "ocr": "/ocrs",
    "webpage": "/webpages",
    "youtube": "/youtube",
    "promptic": "/promptic",
}
REPLAY_CALLBACK_PREFIX = "replay:"
_REPLAY_KEY_PREFIX = "task_replayed:"
_REPLAY_KEY_TTL = 7 * 24 * 3600
_FAILED_TASKS_PREFIX = "user_failed_tasks:"
_FAILED_TASKS_TTL = 24 * 3600


async def record_user_failed_task(user_id: str, task_uid: str, task_type: str | None = None) -> None:
    """Track a recent failed task for a user so it can be replayed after recharge."""
    if not user_id or not task_uid:
        return
    redis = get_redis()
    if redis is None:
        return
    key = f"{_FAILED_TASKS_PREFIX}{user_id}"
    item = f"{task_uid}:{task_type or ''}"
    try:
        await redis.zadd(key, {item: time.time()})
        await redis.expire(key, _FAILED_TASKS_TTL)
    except Exception:
        logger.exception("Failed to record failed task %s for user %s", task_uid, user_id)


async def replay_recent_failed_tasks_for_user(
    user_id: str, max_age_seconds: int = 86400
) -> list[ReplayOutcome]:
    """Replay any recent failed tasks for a user after recharge/quota increase."""
    if not user_id:
        return []
    redis = get_redis()
    if redis is None:
        return []
    key = f"{_FAILED_TASKS_PREFIX}{user_id}"
    min_score = time.time() - max_age_seconds
    try:
        raw_items = await redis.zrangebyscore(key, min=min_score, max="+inf")
        if not raw_items:
            return []
        outcomes: list[ReplayOutcome] = []
        for raw in raw_items:
            item_str = raw.decode() if isinstance(raw, bytes) else str(raw)
            parts = item_str.split(":", 1)
            t_uid = parts[0]
            t_type = parts[1] if len(parts) > 1 and parts[1] else None
            try:
                outcome = await replay_task(t_uid, task_type=t_type)
                outcomes.append(outcome)
                await redis.zrem(key, raw)
            except Exception:
                logger.debug("Failed to auto-replay task %s for user %s", t_uid, user_id, exc_info=True)
        return outcomes
    except Exception:
        logger.exception("Error checking recent failed tasks for user %s", user_id)
        return []


class ReplayError(RuntimeError):
    """A task cannot be replayed; the message is shown to the admin."""


@dataclass(frozen=True, slots=True)
class ReplayOutcome:
    """A replayed task and the new Toolkit task that replaces it."""

    original_uid: str
    task_type: str
    new_uid: str
    meta: dict


async def fetch_task(task_uid: str, task_type: str | None = None) -> tuple[str, dict]:
    """Return ``(task_type, task)`` for a Toolkit task uid."""
    kinds = [task_type] if task_type else list(TASK_PATHS)
    async with toolkit_client() as client:
        for kind in kinds:
            path = TASK_PATHS.get(kind)
            if path is None:
                raise ReplayError(f"unknown task type: {kind}")
            response = await client.get(f"{path}/{task_uid}")
            if response.status_code == 404:
                continue
            response.raise_for_status()
            return kind, response.json()
    raise ReplayError(f"task not found: {task_uid}")


async def _submit(
    kind: str, task: dict, meta: dict, *, fresh: bool = False
) -> str | None:
    """Submit the same source again and return the new Toolkit task uid."""
    from apps.ai.clients import PrompticClient, WebpageClient, YoutubeClient
    from apps.bots.common import media_flow
    from apps.bots.common.link_router import aparat_video_id

    user_id = str(task.get("user_id") or meta.get("user_id") or "")
    if not user_id:
        raise ReplayError("task has no user_id")
    workspace_id = task.get("workspace_id") or meta.get("workspace_id") or None
    if kind == "transcribe":
        file_url = task["file_url"]
        if meta.get("source_type") == "aparat_video":
            # The stored link is signed and expires after a few hours.
            video_id = aparat_video_id(str(meta.get("origin_url") or ""))
            if video_id:
                file_url = await media_flow.aparat_video_url(video_id) or file_url
        return await media_flow.submit_transcribe_url(
            file_url, user_id, meta, workspace_id, refresh=fresh
        )
    if kind == "ocr":
        return await media_flow.submit_ocr_url(
            task["file_url"],
            user_id,
            meta,
            workspace_id,
            refresh=fresh,
            # A run of only the first pages is repeated as such.
            max_pages=task.get("max_pages"),
        )
    if kind == "webpage":
        result = await WebpageClient.submit(
            url=task["url"],
            user_id=user_id,
            webhook_url=media_flow.webhook_url_for("webpage_webhook"),
            meta_data=meta,
            workspace_id=workspace_id,
            refresh=fresh,
        )
    elif kind == "youtube":
        result = await YoutubeClient.submit(
            video_id=task["video_id"],
            user_id=user_id,
            webhook_url=media_flow.webhook_url_for("youtube_webhook"),
            meta_data=meta,
            workspace_id=workspace_id,
            refresh=fresh,
        )
    else:
        result = await PrompticClient.execute(
            prompt_name=task["prompt_name"],
            input_variables=task.get("input_variables") or {},
            webhook_url=media_flow.webhook_url_for("promptic_webhook"),
            user_id=user_id,
            meta_data=meta,
            workspace_id=workspace_id,
        )
    return str(result.get("uid") or result.get("id") or "") or None


async def _show_processing(meta: dict) -> None:
    """Turn the user's error message back into "processing" (best effort)."""
    from apps.ai.routes import _as_chat_id, _as_message_id
    from apps.bots.common.renderer_registry import get_renderer

    chat_id = _as_chat_id(meta.get("chat_id"))
    message_id = _as_message_id(meta.get("message_id"))
    renderer = get_renderer(str(meta.get("bot_name") or ""))
    if not (renderer and chat_id and message_id is not None):
        return
    try:
        await renderer.edit_message(
            chat_id,
            message_id,
            text("messages.processing", locale=str(meta.get("locale") or "fa")),
        )
    except Exception:
        logger.debug("replay: could not edit message %s", message_id, exc_info=True)


async def replay_task(
    task_uid: str,
    task_type: str | None = None,
    *,
    force: bool = False,
    fresh: bool = False,
    free_approved: bool = False,
) -> ReplayOutcome:
    """
    Resubmit a failed task with its original delivery routing.

    Only ``error`` tasks are replayed and each one only once, unless
    ``force`` is set (e.g. to re-run a completed task after a prompt fix).
    The user is charged for the new run like any normal request; failed
    runs are not charged.

    The Toolkit reuses earlier work on the same file: a finished result, or
    the pages a failed OCR attempt already paid for. ``fresh`` asks it to
    start over instead; only an admin's explicit forced re-run sets it, never
    an automatic resend.
    """
    kind, task = await fetch_task(task_uid, task_type)
    status = task.get("task_status")
    if status != "error" and not force:
        raise ReplayError(f"task {task_uid} is {status}, not error")
    meta = dict(task.get("meta_data") or {})
    if not (meta.get("chat_id") and meta.get("bot_name")):
        raise ReplayError("task has no bot chat routing")
    if meta.get("blog_publish"):
        raise ReplayError("blog publish tasks have their own retry controls")
    meta.pop("task_uid", None)
    if free_approved:
        meta["free_approved"] = True
    meta["retry_of"] = task_uid
    task_lifecycle.stamp_submission(meta, replay=True)

    redis = get_redis()
    key = f"{_REPLAY_KEY_PREFIX}{task_uid}"
    claimed = (
        redis is None
        or force
        or await redis.set(key, "pending", nx=True, ex=_REPLAY_KEY_TTL)
    )
    if not claimed:
        raise ReplayError(f"already replayed as {await redis.get(key)}")
    try:
        new_uid = await _submit(kind, task, meta, fresh=fresh)
    except Exception:
        new_uid = None
        raise
    finally:
        if not new_uid and redis is not None and not force:
            await redis.delete(key)
    if not new_uid:
        raise ReplayError("toolkit returned no task uid")

    from apps.ai import pending_tasks

    await pending_tasks.add(
        task_uid=new_uid,
        task_type=kind,
        user_id=str(task.get("user_id") or meta.get("user_id")),
        meta_data=meta,
    )
    if redis is not None:
        await redis.set(key, new_uid, ex=_REPLAY_KEY_TTL)
    await _show_processing(meta)
    logger.info("replay: %s task %s -> %s fresh=%s", kind, task_uid, new_uid, fresh)
    return ReplayOutcome(
        original_uid=task_uid, task_type=kind, new_uid=new_uid, meta=meta
    )


def _is_admin_chat(platform: str | None, chat_id: int | str) -> bool:
    from apps.ai.routes import _admin_chat_id_for_platform

    admin_id = _admin_chat_id_for_platform(platform)
    return admin_id is not None and str(admin_id) == str(chat_id)


async def _replay_and_report(task_uid: str, *, force: bool) -> str:
    """
    Run a replay and return the admin-facing result line.

    ``force`` is the admin explicitly asking for a re-run, so it also runs
    fresh: the Toolkit must not hand back the earlier result or pages.
    """
    try:
        outcome = await replay_task(task_uid, force=force, fresh=force)
    except ReplayError as exc:
        return f"⛔️ پردازش دوباره انجام نشد: {exc}"
    except Exception as exc:
        logger.exception("replay failed for %s", task_uid)
        return f"⛔️ پردازش دوباره خطا داد: {type(exc).__name__}"
    return (
        f"🔁 دوباره ارسال شد ({outcome.task_type})\n"
        f"قبلی: {outcome.original_uid}\nجدید: {outcome.new_uid}\n"
        + ("از اول اجرا می‌شود، بدون استفاده از نتیجهٔ قبلی.\n" if force else "")
        + "نتیجه به همان پیام کاربر جواب داده می‌شود."
    )


async def handle_replay_command(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str
) -> bool:
    """Admin ``/replay <uid> [force]``; non-admins fall through."""
    if not _is_admin_chat(event.platform, event.chat_id):
        return False
    parts = text_value.split()
    if len(parts) < 2:
        reply = "استفاده: /replay <task_uid> [force]"
    else:
        reply = await _replay_and_report(
            parts[1], force=len(parts) > 2 and parts[2] == "force"
        )
    await ctx.renderer.send_text(event.chat_id, reply, reply_to=event.message_id)
    return True


async def handle_replay_callback(event: CallbackEvent, ctx: BotRuntimeContext) -> bool:
    """Admin alert button ``replay:<uid>``."""
    data = event.data or ""
    if not data.startswith(REPLAY_CALLBACK_PREFIX):
        return False
    if not _is_admin_chat(event.platform, event.chat_id):
        return True
    task_uid = data.removeprefix(REPLAY_CALLBACK_PREFIX)
    reply = await _replay_and_report(task_uid, force=False)
    await ctx.renderer.send_text(event.chat_id, reply, reply_to=event.message_id)
    return True
