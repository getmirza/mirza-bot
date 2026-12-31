"""Webhook endpoints called by internal services when async tasks complete."""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends

from apps.ai import first_pages
from apps.ai import free_offer, task_lifecycle
from apps.ai.clients import failure_kind
from apps.ai.schemas import TaskWebhookPayload
from apps.bots.common import keyboards as kb
from apps.bots.common.audio_export import wants_audio_button
from apps.bots.common.delivery import (
    _result_name,
    deliver_docx_first_result,
    deliver_md_result,
    is_insufficient_credit_error,
    is_upstream_credit_error,
)
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.renderer_registry import BotRenderer, get_renderer
from apps.bots.common.source_line import link_chapter_times, source_line
from apps.bots.common.subtitle_export import wants_subtitle_button
from server.config import Settings
from utils.i18n import text
from utils.tracing import adopt_trace_id
from utils.webhook_auth import require_webhook_api_key
from utils.work_scope import unit_of_work

router = APIRouter(
    prefix="/ai",
    tags=["AI Webhooks"],
    dependencies=[Depends(require_webhook_api_key)],
)
logger = logging.getLogger(__name__)

__all__ = [
    "TaskWebhookPayload",
    "_deliver_result",
    "_notify_task_error",
    "_notify_task_progress",
    "_process_ocr_webhook",
    "_process_transcribe_webhook",
    "router",
]

_PAGE_PROGRESS_RE = re.compile(r"^(\d+)/(\d+)")


class BlogPublishFailedError(RuntimeError):
    """A completed blog draft was not published (retry offered to the admin)."""


def _blog_publish_error_message(error: Exception) -> str:
    response = getattr(error, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code == 402:
        return (
            "انتشار مقاله متوقف شد چون اعتبار سرویس لازم تمام شده است؛ "
            "مقاله منتشر نشد و پیشنهاد شما حفظ شد."
        )
    if status_code in {401, 403}:
        return (
            "انتشار مقاله متوقف شد چون دسترسی سرویس Blog معتبر نیست؛ "
            "پیشنهاد شما حفظ شد."
        )
    if status_code and status_code >= 500:
        return "سرویس Blog موقتاً پاسخ نداد؛ مقاله منتشر نشد و پیشنهاد شما حفظ شد."
    if "image" in str(error).lower() or "تصویر" in str(error):
        return "انتشار مقاله متوقف شد چون تصویر مقاله آماده نشد؛ پیشنهاد شما حفظ شد."
    if "quality" in str(error).lower() or "گیت کیفیت" in str(error):
        return "پیش‌نویس مقاله از گیت کیفیت عبور نکرد؛ پیشنهاد شما حفظ شد تا اصلاح شود."
    return (
        "تکمیل انتشار مقاله با خطا روبه‌رو شد؛ پیشنهاد شما حفظ شد و دوباره قابل‌تلاش است."
    )


def _as_chat_id(value: object) -> int | str | None:
    """Parse a delivery chat id from untyped pending-task meta."""
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value:
        return value
    return None


def _as_message_id(value: object) -> int | str | None:
    """Parse a delivery message id from untyped pending-task meta."""
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value:
        return value
    return None


async def _fetch_task_result(
    payload: TaskWebhookPayload, content_type: str
) -> str | None:
    try:
        if content_type == "document":
            from apps.ai.clients import OCRClient

            return await OCRClient.get_result(payload.uid)
        if content_type == "voice":
            from apps.ai.clients import TranscribeClient

            return await TranscribeClient.get_result(payload.uid)
    except Exception:
        logger.exception("Failed to fetch %s result for %s", content_type, payload.uid)
    return None


async def _resolve_delivery_meta(payload: TaskWebhookPayload) -> dict:
    """
    Delivery routing uses pending-task meta only.

    Missing pending meta for ``payload.uid`` rejects delivery — there is no
    fallback to ``payload.meta_data`` (fail-closed).
    """
    from apps.ai import pending_tasks

    try:
        pending = await pending_tasks.get(payload.uid)
    except Exception:
        logger.exception("Failed to load pending meta for %s", payload.uid)
        return {}

    if not pending:
        logger.error(
            "Webhook %s rejected: no pending meta (payload meta ignored)",
            payload.uid,
        )
        return {}

    pending_meta = dict(pending.get("meta_data") or {})
    adopt_trace_id(pending_meta.get("trace_id"))
    if not pending_meta:
        logger.error(
            "Webhook %s rejected: pending record has empty meta_data",
            payload.uid,
        )
    return pending_meta


async def _empty_result_error(
    payload: TaskWebhookPayload,
    meta: dict,
    report: str = "completed_without_result",
) -> None:
    await _notify_task_error(
        TaskWebhookPayload(
            uid=payload.uid,
            task_status="error",
            meta_data=meta,
            task_report=report,
        )
    )


async def _report_empty_result(
    payload: TaskWebhookPayload,
    meta: dict,
    content_type: str,
    *,
    fetch_failed: bool = False,
) -> None:
    # A failed fetch (None) says nothing about the speech: only an answer that
    # came back empty ("") means there was none.
    if content_type == "voice" and not fetch_failed:
        # An empty transcript is speech to text's answer for a file with no
        # speech (MIRZA-BOT-1V: a silent screen recording), not our failure:
        # tell the user so, without an apology, support code or admin alert.
        logger.info("Transcription of %s has no speech", payload.uid)
        await _empty_result_error(payload, meta, _NO_SPEECH_CODE)
        return
    logger.error("Webhook completed but empty result for %s", payload.uid)
    await _empty_result_error(payload, meta)


async def _apply_user_prompt(
    result: str,
    *,
    user_prompt: str,
    meta: dict,
    locale: str,
    renderer: BotRenderer,
    chat_id: int | str,
) -> str:
    from apps.bots.common.context import (
        InsufficientCreditsError,
        OpenRouterCreditsExhaustedError,
        extracted_content_completion,
        message_for_credit_failure,
    )

    try:
        return await extracted_content_completion(
            result,
            user_prompt,
            sender_id=meta.get("platform_user_id") or meta.get("telegram_user_id"),
            user_id=meta.get("user_id"),
            workspace_id=meta.get("workspace_id") or meta.get("user_id"),
            audit_source=f"{meta.get('content_type') or 'task'}_webhook_prompt",
            locale=str(locale),
        )
    except (InsufficientCreditsError, OpenRouterCreditsExhaustedError) as exc:
        return await message_for_credit_failure(
            exc,
            renderer=renderer,
            chat_id=chat_id,
            locale=str(locale),
        )


async def _transform_completed_result(
    *,
    payload: TaskWebhookPayload,
    content_type: str,
    meta: dict,
    result: str,
    user_prompt: str,
    locale: str,
    renderer: BotRenderer,
    chat_id: int | str,
    user_id: str | None,
) -> tuple[str, str] | None:
    """Apply caption prompt or long-voice جزوه before the first send."""
    if meta.get("auto_structure_source_uid"):
        original = await _original_transcript(meta, user_id)
        if meta.get("auto_summary"):
            # A summary is its own content (translate, convert and listen act
            # on it); the transcript stays reachable through its source id.
            return result, result
        return result, original
    if user_prompt:
        prompted = await _apply_user_prompt(
            result,
            user_prompt=user_prompt,
            meta=meta,
            locale=locale,
            renderer=renderer,
            chat_id=chat_id,
        )
        return prompted, result
    structured = await _maybe_deliver_auto_structure(
        payload=payload,
        content_type=content_type,
        meta=meta,
        result=result,
        locale=locale,
        user_id=user_id,
    )
    if structured is None:
        return None
    if meta.get("auto_structure_submission_failed"):
        try:
            await renderer.send_text(
                chat_id,
                text(
                    "messages.auto_summary_preparing_original"
                    if meta.get("auto_summary")
                    else "messages.auto_structure_preparing_original",
                    locale=locale,
                ),
                reply_to=meta.get("reply_to_message_id"),
            )
        except Exception:
            logger.exception(
                "Could not explain notes submission fallback for %s", payload.uid
            )
    return structured, result


async def _original_transcript(meta: dict, user_id: str | None) -> str:
    """Read a chained task's original transcript inside its trusted account scope."""
    from apps.bots.common.models import Artifact

    artifact = await Artifact.get(str(meta.get("raw_transcript_artifact_id") or ""))
    workspace = str(meta.get("workspace_id") or user_id)
    if (
        not artifact
        or artifact.user_id != str(user_id)
        or artifact.workspace_id != workspace
    ):
        raise RuntimeError(
            "Original transcript is missing or belongs to another account"
        )
    return artifact.content


async def _prepare_completed_result_for_delivery(
    *,
    payload: TaskWebhookPayload,
    content_type: str,
    meta: dict,
    result: str,
    user_prompt: str,
    locale: str,
    renderer: BotRenderer,
    chat_id: int | str,
    user_id: str | None,
) -> tuple[str, str] | None:
    """Reuse a durable prepared output or transform and persist it once."""
    from apps.ai import delivery_ledger
    from apps.bots.common.models import Artifact

    durable = await delivery_ledger.get(payload.uid)
    artifact_content = result
    prepared_artifact = None
    if durable and durable.get("prepared_artifact_id"):
        prepared_artifact = await Artifact.get(durable["prepared_artifact_id"])
        if not prepared_artifact or prepared_artifact.user_id != str(user_id):
            raise RuntimeError("Prepared output is missing or belongs to another owner")
    if prepared_artifact:
        prepared = (prepared_artifact.content, artifact_content)
    else:
        prepared = await _transform_completed_result(
            payload=payload,
            content_type=content_type,
            meta=meta,
            result=result,
            user_prompt=user_prompt,
            locale=locale,
            renderer=renderer,
            chat_id=chat_id,
            user_id=user_id,
        )
    if prepared is None:
        return None

    prepared_result, artifact_content = prepared
    # A failure notice (busy, AI error, credits) is not billable output: keep
    # it out of the durable cache, so a delivery retry asks the model again
    # instead of re-sending a stale notice as plain text that would then be
    # stored as an assistant answer.
    cacheable = not failure_kind(prepared_result)
    if durable and not prepared_artifact and user_id and cacheable:
        saved = Artifact(
            user_id=user_id,
            workspace_id=str(meta.get("workspace_id") or user_id),
            source_type="delivery_prepared",
            content=prepared_result,
        )
        await saved.save()
        await delivery_ledger.collection().update_one(
            {"task_uid": payload.uid},
            {"$set": {"prepared_artifact_id": str(saved.id)}},
        )
    return prepared_result, artifact_content


async def _maybe_deliver_auto_structure(
    *,
    payload: TaskWebhookPayload,
    content_type: str,
    meta: dict,
    result: str,
    locale: str,
    user_id: str | None,
) -> str | None:
    """
    For long voice, deliver جزوه first.

    Returns the text to send, or None when a follow-up Promptic task was
    chained and this transcribe webhook must not send the raw transcript.
    """
    from apps.bots.common.actions import action_file_name_hint, run_promptic_action
    from apps.bots.common.auto_structure import (
        MANUAL_VERIFY_MARKER,
        STRUCTURE_PROMPT_NAME,
        SUMMARY_PROMPT_NAME,
        audio_duration_seconds,
        should_auto_structure_voice,
        should_default_summarize,
        structured_notes_text,
    )

    provider_meta = payload.provider_meta or {}
    duration = audio_duration_seconds(provider_meta=provider_meta, meta=meta)
    from apps.bots.common.keyboard_guard import is_non_video_social_post

    # An X link the toolkit resolved as a text or photo post is not a video.
    source_type = (
        ""
        if is_non_video_social_post(provider_meta)
        else str(meta.get("source_type") or "")
    )
    summarize = should_default_summarize(
        default_action=(
            await _default_action_of(meta)
            if content_type in {"voice", "audio", "video", "youtube"}
            else None
        ),
        content_type=content_type,
        duration_seconds=duration,
        user_prompt="",
        source_type=source_type,
    )
    # A summary is always made by a follow-up task, so the toolkit's own
    # structured notes are not used for it.
    notes = "" if summarize else structured_notes_text(provider_meta)
    if not summarize and not should_auto_structure_voice(
        content_type=content_type,
        duration_seconds=duration,
        user_prompt="",
        structured_notes=notes,
    ):
        return result
    prompt_name = SUMMARY_PROMPT_NAME if summarize else STRUCTURE_PROMPT_NAME

    hint = str(meta.get("file_name_hint") or "") or None
    meta["transcript_file_name_hint"] = hint
    prefixed = action_file_name_hint(prompt_name, hint, locale)
    if prefixed:
        meta["file_name_hint"] = prefixed
    meta["action_name"] = prompt_name
    # Notes (جزوه) hold the transcript itself; a summary is a derived result
    # whose original is the stored transcript (button «متن کامل و خام»).
    meta["auto_structured"] = not summarize
    meta["auto_summary"] = summarize

    if notes:
        logger.info(
            "%s auto_structure deliver task_uid=%s duration_s=%s "
            "source=provider_meta notes_chars=%s",
            MANUAL_VERIFY_MARKER,
            payload.uid,
            duration,
            len(notes),
        )
        return notes

    if not user_id:
        _restore_transcript_meta(meta, hint)
        logger.warning(
            "%s auto_structure_chain_skipped task_uid=%s reason=missing_user",
            MANUAL_VERIFY_MARKER,
            payload.uid,
        )
        return result

    from apps.ai import pending_tasks
    from apps.bots.common.models import Artifact

    original = Artifact(
        user_id=user_id,
        workspace_id=str(meta.get("workspace_id") or user_id),
        source_type="auto_structure_original",
        content=result,
    )
    await original.save()

    from apps.bots.common.keyboard_guard import resolve_delivered_origin

    resolved_ct, resolved_src = resolve_delivered_origin(
        content_type, meta, provider_meta
    )
    origin_ct = (
        resolved_src
        if resolved_ct == "url" and resolved_src
        else resolved_ct
    )
    promptic_meta = {
        **meta,
        "action_name": prompt_name,
        "file_name_hint": meta.get("file_name_hint"),
        "origin_content_type": meta.get("origin_content_type") or origin_ct,
        "auto_structure_source_uid": payload.uid,
        "raw_transcript_artifact_id": str(original.id),
    }
    try:
        submitted = await run_promptic_action(
            prompt_name=prompt_name,
            content=result,
            user_id=user_id,
            # "auto": the output follows the input language (owner rule).
            target_language="auto",
            meta_data=promptic_meta,
            workspace_id=str(meta.get("workspace_id") or "") or None,
        )
    except Exception:
        _restore_transcript_meta(meta, hint)
        logger.exception(
            "%s auto_structure_chain_failed task_uid=%s duration_s=%s",
            MANUAL_VERIFY_MARKER,
            payload.uid,
            duration,
        )
        return result

    promptic_uid = str(submitted.get("uid") or submitted.get("id") or "")
    if not promptic_uid:
        _restore_transcript_meta(meta, hint)
        logger.warning(
            "%s auto_structure_chain_failed task_uid=%s duration_s=%s reason=empty_uid",
            MANUAL_VERIFY_MARKER,
            payload.uid,
            duration,
        )
        return result

    logger.info(
        "%s auto_structure chain task_uid=%s duration_s=%s promptic_uid=%s",
        MANUAL_VERIFY_MARKER,
        payload.uid,
        duration,
        promptic_uid,
    )
    await pending_tasks.remove(payload.uid)
    from apps.ai import delivery_ledger

    await delivery_ledger.collection().update_one(
        {"task_uid": payload.uid},
        {
            "$set": {
                "delivery_state": "chained",
                "processing_state": "chained",
                "linked_child_task_uid": promptic_uid,
                "raw_transcript_artifact_id": str(original.id),
            }
        },
    )
    task_lifecycle.mark_chained()
    return None


async def _default_action_of(meta: dict) -> str | None:
    """The user's own default action (None for almost everyone)."""
    platform_user_id = meta.get("platform_user_id") or meta.get("telegram_user_id")
    if not platform_user_id:
        return None
    try:
        from apps.bots.common.onboarding import get_bot_user

        bot_user = await get_bot_user(str(platform_user_id))
    except Exception:
        logger.exception("Could not read the user's default action")
        return None
    action = getattr(bot_user, "default_action", None) if bot_user else None
    return action if isinstance(action, str) else None


def _restore_transcript_meta(meta: dict, file_name_hint: str | None) -> None:
    """Avoid labeling raw output as notes when notes submission fails."""
    meta["auto_structured"] = False
    meta["auto_structure_submission_failed"] = True
    meta["file_name_hint"] = file_name_hint
    meta.pop("action_name", None)


async def _store_completed_delivery(
    *,
    meta: dict,
    chat_id: object,
    delivered_message_id: object,
    result: str,
    user_id: object,
    content_type: str,
    message_content: str = "",
    toolkit_artifact_id: str | None = None,
    delivery: DeliveryOutcome | None = None,
) -> None:
    from apps.bots.common.context import store_artifact_message

    delivery = delivery or DeliveryOutcome()
    toolkit_id = toolkit_artifact_id or delivery.toolkit_artifact_id
    workspace_id = str(meta.get("workspace_id") or user_id)
    file_name_hint = str(meta.get("file_name_hint") or "") or None
    # Must match the name delivery.py actually used for the delivered file
    # (_result_name, e.g. a title pulled from content when there's no
    # hint) -- otherwise the artifact's stored base_name stays None for
    # any hint-less result (a Google Drive transcription, a webpage...),
    # and every follow-up action (جزوه/خلاصه/...) loses both the prefix
    # and the connection to the original title, since
    # action_file_name_hint() reads base_name from here.
    base_name = delivery.base_name or _result_name(
        content_type, str(user_id), file_name_hint, content=result
    )
    if file_name_hint and base_name == file_name_hint and "." in base_name:
        # Strip only a real trailing extension (pdf/md/...), never a '.'
        # inside a Persian title like "درگاه. آخرین نسخه".
        from apps.bots.common.delivery import _strip_real_extension

        base_name = _strip_real_extension(base_name)
    stored_message, stored_artifact = await store_artifact_message(
        platform=str(meta.get("platform") or "telegram"),
        platform_chat_id=str(chat_id),
        platform_message_id=str(delivered_message_id),
        reply_to_platform_message_id=(
            str(meta.get("reply_to_message_id"))
            if meta.get("reply_to_message_id") is not None
            else None
        ),
        user_id=str(user_id),
        workspace_id=workspace_id,
        source_type=content_type,
        artifact_content=result,
        message_content=message_content,
        original_name=file_name_hint,
        base_name=base_name,
        media_url=delivery.media_url,
        meta_data={
            "task_uid": meta.get("task_uid"),
            # The YouTube/transcription task a structured result was made from.
            "source_task_uid": meta.get("auto_structure_source_uid")
            or meta.get("task_uid"),
            "trace_id": meta.get("trace_id"),
            "source_kind": meta.get("source_type"),
            "origin_content_type": meta.get("origin_content_type") or content_type,
            "action_name": meta.get("action_name"),
            "bot_name": meta.get("bot_name"),
            "derived": bool(meta.get("derived")),
            "auto_structured": bool(meta.get("auto_structured")),
            "duration_seconds": meta.get("duration_seconds"),
            # Where a result came from: the stored original it was made from,
            # its public address and its length (source line, raw text button).
            # The transcript a timed result was made from (the highlight video).
            "timed_source_uid": meta.get("timed_source_uid"),
            "source_artifact_id": meta.get("source_artifact_id")
            or meta.get("raw_transcript_artifact_id"),
            "origin_url": meta.get("origin_url"),
            "source_duration_seconds": meta.get("source_duration_seconds"),
            "media_message_id": meta.get("media_message_id"),
            "platform_file_id": meta.get("platform_file_id"),
            "caption_metadata": meta.get("caption_metadata"),
            "caption_kind": meta.get("caption_kind"),
            "user_prompt": meta.get("user_prompt"),
            "toolkit_artifact_id": toolkit_id,
            "current_format": delivery.current_format,
            "docx_url": delivery.docx_url,
            "media_file_id": delivery.media_file_id,
        },
    )
    # All chunks address the same stored source, including replies to an early chunk.
    from apps.bots.common.context import store_message

    for chunk_id in delivery.message_ids:
        if str(chunk_id) == str(delivered_message_id):
            continue
        await store_message(
            platform=str(meta.get("platform") or "telegram"),
            platform_chat_id=str(chat_id),
            platform_message_id=str(chunk_id),
            role="assistant",
            content="",
            user_id=str(user_id),
            workspace_id=workspace_id,
            content_type=content_type,
            artifact_id=str(stored_artifact.id),
            reply_to_platform_message_id=stored_message.reply_to_platform_message_id,
        )
    from apps.ai.insights import emit_job_event, prompt_title

    task_uid = str(meta.get("task_uid") or "")
    if task_uid:
        await emit_job_event(
            "job_delivered",
            job_id=task_uid,
            user_id=str(user_id),
            workspace_id=workspace_id or None,
            source_type=str(meta.get("source_type") or content_type),
            channel=str(meta.get("platform") or "") or None,
            phone_number=str(meta.get("phone_number") or "") or None,
            telegram_user_id=str(meta.get("telegram_user_id") or "") or None,
            workspace_name=str(meta.get("workspace_name") or "") or None,
            attributes={
                "format": delivery.current_format,
                "has_docx": bool(delivery.docx_url),
                "toolkit_artifact_id": toolkit_id,
                "prompt_title": prompt_title(
                    action_name=meta.get("action_name"),
                    user_prompt=meta.get("user_prompt"),
                ),
            },
        )


_ENDING_LABELS = ("کلیدواژه‌ها:", "ایدهٔ اصلی:", "Keywords:", "Central idea:")


def separate_summary_ending(result: str) -> str:
    """
    Put the summary's keywords and central idea on their own paragraphs.

    A model sometimes writes both labels on one line (owner, 2026-11-22), so
    the layout is fixed here, not left to the prompt alone. Bold markers
    around a label are kept.
    """
    for label in _ENDING_LABELS:
        result = re.sub(
            rf"[ \t]*\n?[ \t]*(\*\*)?{re.escape(label)}",
            lambda m: f"\n\n{m.group(1) or ''}{label}",
            result,
        )
    return re.sub(r"\n{3,}", "\n\n", result).lstrip("\n")


async def _with_action_title(
    result: str,
    *,
    action_name: str,
    locale: str,
    user_id: str | None,
    workspace_id: str | None,
    meta: dict | None = None,
) -> str:
    """
    Put a title line first on a result made by an action (summary, notes...).

    Owner's request (2026-11-22): a message without a file shows no sign of
    what it is, so it opens with "<action>: <topic>". Never blocks delivery:
    without a topic the title is just the action's name.
    """
    from apps.bots.common import actions, titles

    locale = actions.label_locale_for(result, locale)
    label = actions.action_label(action_name, locale)
    meta = meta or {}
    if meta.get("excerpt_none"):
        return result
    if action_name == "summarize":
        result = separate_summary_ending(result)
    if action_name in {"outline", "highlights"}:
        result = link_chapter_times(result, meta.get("origin_url"))
    if not label or result.lstrip().startswith("#"):
        return result
    topic = await titles.suggest_result_title(
        result, user_id=user_id, workspace_id=workspace_id
    )
    if label and not locale.lower().startswith("fa"):
        label = label[:1].upper() + label[1:]
    title = f"# {label}: {topic}" if topic else f"# {label}"
    line = (
        source_line(
            meta.get("origin_content_type"),
            url=meta.get("origin_url"),
            duration_seconds=meta.get("source_duration_seconds"),
            locale=locale,
        )
        if action_name == "summarize"
        else None
    )
    return f"{title}\n{line}\n\n{result}" if line else f"{title}\n\n{result}"


async def _checked_excerpt(result: str, meta: dict, locale: str) -> str:
    """
    «گزیده‌ی سخن»: only passages of the stored text, here and in what is saved.

    Nothing that cannot be checked is shown; a reply with no true passage
    becomes a short note (and the title step leaves it alone).
    """
    from apps.bots.common.excerpt import verified_excerpt

    verified = await verified_excerpt(result, meta.get("excerpt_source_artifact_id"))
    if verified is None:
        meta["excerpt_none"] = True
        return text("messages.excerpt_none", locale=locale)
    return verified


async def _deliver_completed_content(
    *,
    payload: TaskWebhookPayload,
    content_type: str,
    meta: dict,
    renderer: BotRenderer,
    chat_id: int | str,
    response_message_id: int | str | None,
    result: str,
    artifact_content: str,
    user_id: object,
    locale: str,
    user_prompt: str,
) -> None:
    from apps.ai import pending_tasks
    from apps.bots.common.auto_structure import audio_duration_seconds
    from apps.bots.common.keyboard_guard import (
        observe_provider_media_gaps,
        resolve_delivered_origin,
    )

    provider_meta = payload.provider_meta or {}
    if str(meta.get("action_name") or "") == "excerpt":
        result = artifact_content = await _checked_excerpt(result, meta, str(locale))
    content_type, effective_source_type = resolve_delivered_origin(
        content_type, meta, provider_meta
    )
    if effective_source_type:
        meta["source_type"] = effective_source_type
    observe_provider_media_gaps(
        provider_meta, task_uid=payload.uid, source_kind=effective_source_type
    )
    action_name = str(meta.get("action_name") or "")
    auto_structured = bool(meta.get("auto_structured"))
    derived = bool(action_name or auto_structured)
    duration_seconds = audio_duration_seconds(provider_meta=provider_meta, meta=meta)
    button_source_kind = (
        str(meta.get("origin_content_type") or "") or None
        if content_type == "promptic"
        else (
            effective_source_type
            if content_type == "url" and effective_source_type
            else None
        )
    )
    meta["origin_content_type"] = button_source_kind or content_type
    meta["derived"] = derived
    if duration_seconds > 0:
        meta["duration_seconds"] = duration_seconds

    ocr_docx_url = provider_meta.get("docx_url")
    artifact_id = provider_meta.get("artifact_id")
    # Word-first delivery is only for long documents (more than one page) --
    # a single-page OCR (a photo, a receipt) must still come back as the
    # normal short/Markdown result, not a Word file just because one
    # happens to exist.
    ocr_page_count = (provider_meta.get("usage") or {}).get("pages")
    ocr_is_long_document = (
        isinstance(ocr_page_count, (int, float)) and ocr_page_count > 1
    )
    target_id: int | str = response_message_id if response_message_id is not None else 0
    minutes_message_id = _as_message_id(meta.get("reply_to_message_id")) or target_id
    if meta.get("output_format") == "docx" and content_type == "promptic":
        delivery = await deliver_docx_first_result(
            renderer,
            chat_id=chat_id,
            message_id=minutes_message_id,
            result=result,
            content_type=content_type,
            user_id=str(user_id) if user_id else None,
            workspace_id=str(meta.get("workspace_id") or "") or None,
            locale=str(locale),
            file_name_hint=str(meta.get("file_name_hint") or "") or None,
            include_actions=True,
            processing_message_id=response_message_id,
            docx_title=text("buttons.minutes", locale=str(locale)),
            artifact_id=str(artifact_id) if artifact_id else None,
            free_fallback=payload.ran_on_free_fallback,
            derived=derived,
            source_kind=button_source_kind,
            action_name=action_name,
            auto_structured=auto_structured,
            duration_seconds=duration_seconds,
            provider_meta=provider_meta,
            task_uid=payload.uid,
        )
        if delivery:
            task_lifecycle.mark_accepted()
        if delivery and user_id:
            await _store_completed_delivery(
                meta=meta,
                chat_id=chat_id,
                delivered_message_id=delivery.message_id,
                result=artifact_content,
                user_id=user_id,
                content_type=content_type,
                message_content=result
                if user_prompt or meta.get("auto_structured") or meta.get("auto_summary")
                else "",
                toolkit_artifact_id=artifact_id,
                delivery=delivery,
            )
        await pending_tasks.remove(payload.uid)
        return

    # OCR (document_intelligence) already generates and uploads a real DOCX
    # (real tables/OMML formulas from its own AST) alongside the Markdown.
    # When it's available, hand that back as the primary result instead of
    # Markdown -- re-deriving DOCX from the flattened Markdown later would
    # be strictly lower fidelity than the original.
    if (
        meta.get("output_format") == "docx"
        and content_type == "document"
        and ocr_docx_url
        and ocr_is_long_document
    ):
        source_message_id = _as_message_id(meta.get("reply_to_message_id")) or target_id
        delivery = await deliver_docx_first_result(
            renderer,
            chat_id=chat_id,
            message_id=source_message_id,
            result=result,
            content_type=content_type,
            user_id=str(user_id) if user_id else None,
            workspace_id=str(meta.get("workspace_id") or "") or None,
            locale=str(locale),
            file_name_hint=str(meta.get("file_name_hint") or "") or None,
            include_actions=True,
            processing_message_id=response_message_id,
            docx_title=str(meta.get("file_name_hint") or ""),
            docx_url=str(ocr_docx_url) if ocr_docx_url else None,
            artifact_id=str(artifact_id) if artifact_id else None,
            free_fallback=payload.ran_on_free_fallback,
            derived=derived,
            source_kind=button_source_kind,
            action_name=action_name,
            auto_structured=auto_structured,
            duration_seconds=duration_seconds,
            provider_meta=provider_meta,
            task_uid=payload.uid,
        )
        if delivery:
            task_lifecycle.mark_accepted()
        if delivery and user_id:
            await _store_completed_delivery(
                meta=meta,
                chat_id=chat_id,
                delivered_message_id=delivery.message_id,
                result=artifact_content,
                user_id=user_id,
                content_type=content_type,
                message_content=result
                if user_prompt or meta.get("auto_structured") or meta.get("auto_summary")
                else "",
                toolkit_artifact_id=artifact_id,
                delivery=delivery,
            )
        await pending_tasks.remove(payload.uid)
        return

    result = await _with_action_title(
        result,
        action_name=action_name,
        locale=str(locale),
        user_id=str(user_id) if user_id else None,
        workspace_id=str(meta.get("workspace_id") or "") or None,
        meta=meta,
    )
    delivery = await deliver_md_result(
        renderer,
        chat_id=chat_id,
        message_id=target_id,
        result=result,
        content_type=content_type,
        derived=derived,
        source_kind=button_source_kind,
        action_name=action_name,
        auto_structured=auto_structured,
        duration_seconds=duration_seconds,
        provider_meta=provider_meta,
        task_uid=payload.uid,
        user_id=str(user_id) if user_id else None,
        workspace_id=str(meta.get("workspace_id") or "") or None,
        locale=str(locale),
        file_name_hint=str(meta.get("file_name_hint") or "") or None,
        reply_to=_as_message_id(meta.get("reply_to_message_id")),
        include_actions=True,
        processing_message_id=response_message_id,
        docx_url=str(ocr_docx_url) if ocr_docx_url else None,
        artifact_id=str(artifact_id) if artifact_id else None,
        free_fallback=payload.ran_on_free_fallback,
        **(
            {"caption_media_message_id": meta["timed_media_message_id"]}
            if meta.get("timed_media_message_id")
            else {}
        ),
        audio_button=wants_audio_button(content_type, meta.get("source_type")),
        subtitle_button=wants_subtitle_button(content_type, meta.get("source_type")),
    )
    if delivery:
        from apps.ai.delivery_ledger import note_receipt

        await note_receipt(delivery.message_id)
        task_lifecycle.mark_accepted()
    if delivery and user_id:
        await _store_completed_delivery(
            meta=meta,
            chat_id=chat_id,
            delivered_message_id=delivery.message_id,
            result=artifact_content,
            user_id=user_id,
            content_type=content_type,
            message_content=result
            if user_prompt or meta.get("auto_structured") or meta.get("auto_summary")
            else "",
            toolkit_artifact_id=artifact_id,
            delivery=delivery,
        )
    await pending_tasks.remove(payload.uid)


def _apply_provider_file_name(
    meta: dict, payload: TaskWebhookPayload, content_type: str
) -> None:
    """Attach a stable visible filename from provider metadata."""
    from apps.bots.common.meaningful_name import is_meaningful_name

    # A real name the user gave wins; a machine-made one gives way to the
    # provider's title.
    if is_meaningful_name(meta.get("file_name_hint")):
        return
    provider_meta = payload.provider_meta or {}
    title = str(provider_meta.get("title") or "").strip()
    if title:
        # Any provider title (webpage, YouTube, X post via transcribe) beats
        # a name derived from the result's first words.
        meta["file_name_hint"] = title
        return
    if content_type not in {"youtube", "url"}:
        return
    video_id = str(provider_meta.get("video_id") or "").strip()
    meta["file_name_hint"] = f"youtube_{video_id}" if video_id else "webpage"


async def _claim_terminal_delivery_or_skip(payload: TaskWebhookPayload) -> bool:
    """
    Return True if delivery should proceed, False if already claimed.

    A completed/errored task can be noticed twice -- by the ai-toolkit
    webhook (which may itself redeliver) and independently by this bot's
    own poller before the pending record is removed. Claim delivery
    atomically so only the first caller actually sends the result; the
    loser skips instead of sending the user a duplicate file.
    """
    from apps.ai import pending_tasks

    if payload.task_status not in ("completed", "error"):
        return True
    if await pending_tasks.claim_delivery(payload.uid):
        return True
    logger.info(
        "Delivery already claimed for %s (status=%s); skipping duplicate",
        payload.uid,
        payload.task_status,
    )
    return False


async def _handle_non_completed_status(payload: TaskWebhookPayload) -> None:
    """Report progress for a still-running task; log and drop anything else."""
    # Transcription phase callbacks may be duplicated or delayed. The poller
    # reads the task's current persisted phase, so webhooks never drive edits.
    if (
        payload.task_status == "processing"
        and payload.task_progress is not None
        and payload.processing_phase is None
    ):
        await _notify_task_progress(payload)
        return
    if payload.fallback_state == "needs_choice":
        # Ask now instead of waiting for the poller's next round.
        from apps.ai import pending_tasks, task_poller

        pending = await pending_tasks.get(payload.uid)
        if pending:
            await task_poller.ask_free_choice(pending)
        return
    logger.warning("Task %s status=%s ignored", payload.uid, payload.task_status)


async def _handle_delivery_status(payload: TaskWebhookPayload) -> bool:
    """Handle error and in-progress callbacks before completed-result delivery."""
    if payload.task_status == "error":
        await _notify_task_error(payload)
        return True
    if payload.task_status != "completed":
        await _handle_non_completed_status(payload)
        return True
    return False


@unit_of_work("ai.delivery")
async def _deliver_result(
    payload: TaskWebhookPayload, content_type: str, source: str = "webhook"
) -> None:
    """Deliver one task callback; ``source`` is ``webhook`` or ``poll``."""
    from apps.ai import free_choice

    # Checked before any ledger write or message edit: the user's «رد» was
    # answered in the tap handler, and this error only records that decline.
    if payload.task_status == "error" and free_choice.is_declined_report(
        payload.task_report
    ):
        logger.info(
            "Task %s: free-tier question declined; nothing to send", payload.uid
        )
        return
    async with task_lifecycle.delivery_scope(
        payload.uid,
        content_type,
        source,
        status=payload.task_status,
        task_end_at=payload.task_end_at,
    ):
        from apps.ai import delivery_ledger, pending_tasks

        if payload.task_status not in {"completed", "error"}:
            await _handle_non_completed_status(payload)
            return
        record = await pending_tasks.get(payload.uid)
        if not record:
            logger.error("Delivery rejected: missing trusted task %s", payload.uid)
            return
        from apps.ai import delivery_order

        if source == "poll":
            if await delivery_order.hold_for_poller(payload.uid, record):
                raise delivery_order.DeliveryHeld(payload.uid)
        else:
            await delivery_order.wait_for_earlier(payload.uid, record)
        await delivery_ledger.register(
            payload.uid,
            record.get("task_type", content_type),
            str(record.get("user_id") or ""),
            record.get("meta_data") or {},
        )
        token = await delivery_ledger.claim(payload.uid)
        if not token:
            task_lifecycle.mark_duplicate()
            return
        from apps.bots.common.conversation import topic_scope

        meta = record.get("meta_data") or {}
        finished = False
        with (
            delivery_ledger.sending(payload.uid, token),
            topic_scope(meta.get("chat_id"), meta.get("message_thread_id")),
        ):
            try:
                await _notify_task_progress(
                    TaskWebhookPayload(
                        uid=payload.uid,
                        task_status="processing",
                        processing_phase="delivery",
                    )
                )
                from apps.ai import task_case

                await delivery_ledger.collection().update_one(
                    {"task_uid": payload.uid},
                    {
                        "$set": {
                            "processing_state": payload.task_status,
                            **task_case.completion_fields(
                                record.get("task_type", content_type),
                                meta,
                                payload.provider_meta,
                            ),
                        }
                    },
                )
                await _deliver_result_inner(payload, content_type)
                current = await delivery_ledger.get(payload.uid)
                if current and current.get("delivery_state") == "chained":
                    return
                if current and current.get("message_ids"):
                    await delivery_ledger.finish(payload.uid, token)
                    finished = True
                else:
                    await delivery_ledger.failed(
                        payload.uid, token, RuntimeError("No confirmed final output")
                    )
            except Exception as exc:
                # Handled here (the ledger retries), but the attempt still counts
                # as a delivery error in the lifecycle metrics.
                task_lifecycle.mark_errored()
                await delivery_ledger.failed(payload.uid, token, exc)
                logger.exception("Delivery attempt failed for %s", payload.uid)
        if finished:
            # An order sent beside the file («خلاصه کن») runs on its result.
            from apps.bots.agent import waiting

            with topic_scope(meta.get("chat_id"), meta.get("message_thread_id")):
                await waiting.run_for_task(payload.uid)


async def _deliver_blog_publish_result(
    *,
    payload: TaskWebhookPayload,
    result: str,
    meta: dict,
    renderer: BotRenderer,
    chat_id: int | str,
    response_message_id: int | str | None,
) -> bool:
    """Complete blog publishing; True only when the article was published."""
    from apps.bots.blog_automation import finish_async_publish

    try:
        return await finish_async_publish(
            result_text=result,
            meta=meta,
            renderer=renderer,
            chat_id=chat_id,
            message_id=response_message_id,
        )
    except Exception:
        logger.exception("Failed to finish async blog publish for %s", payload.uid)
        try:
            from apps.bots.blog_automation import notify_async_publish_failure

            await notify_async_publish_failure(
                renderer=renderer,
                chat_id=chat_id,
                message_id=response_message_id,
                title=str(meta.get("blog_title") or meta.get("blog_topic") or "مقاله"),
                token=str(meta.get("blog_token") or ""),
            )
        except Exception:
            logger.exception("Failed to notify blog publish error for %s", payload.uid)
        return False


async def _deliver_result_inner(payload: TaskWebhookPayload, content_type: str) -> None:
    from apps.ai import pending_tasks

    if await _handle_delivery_status(payload):
        return

    meta = await _resolve_delivery_meta(payload)
    task_lifecycle.attach_meta(meta)
    # Provider payload metadata is intentionally ignored for routing. This
    # derived id is safe to add after resolving the trusted pending record and
    # lets the event stream correlate delivery with submission.
    meta["task_uid"] = payload.uid
    _apply_provider_file_name(meta, payload, content_type)
    chat_id = _as_chat_id(meta.get("chat_id"))
    response_message_id = _as_message_id(meta.get("message_id"))
    bot_name = meta.get("bot_name")
    user_id = meta.get("user_id")
    locale = meta.get("locale", "fa")
    user_prompt = str(meta.get("user_prompt") or "").strip()

    if not (chat_id and bot_name):
        logger.error("Webhook missing chat_id/bot_name for %s: %s", payload.uid, meta)
        await pending_tasks.remove(payload.uid)
        return

    result = payload.result or ""
    fetch_failed = False
    if not result:
        fetched = await _fetch_task_result(payload, content_type)
        fetch_failed = fetched is None
        result = fetched or ""
    if not result:
        await _report_empty_result(
            payload, meta, content_type, fetch_failed=fetch_failed
        )
        return

    renderer = get_renderer(str(bot_name))
    if not renderer:
        logger.error("No renderer registered for bot %s", bot_name)
        try:
            await _empty_result_error(payload, meta)
        except Exception:
            logger.exception("Failed to notify missing-renderer for %s", payload.uid)
            await pending_tasks.remove(payload.uid)
        return

    if meta.get("blog_publish"):
        published = await _deliver_blog_publish_result(
            payload=payload,
            result=result,
            meta=meta,
            renderer=renderer,
            chat_id=chat_id,
            response_message_id=response_message_id,
        )
        await pending_tasks.remove(payload.uid)
        if not published:
            # The admin already has retry controls; escalate this task once.
            raise BlogPublishFailedError(f"Blog article {payload.uid} not published")
        # The admin status edit is not a send, so it leaves no messenger
        # receipt. Record the published outcome so the ledger ends delivered
        # instead of escalating "No confirmed final output".
        from apps.ai.delivery_ledger import note_receipt

        await note_receipt(
            response_message_id
            if response_message_id is not None
            else f"blog:{payload.uid}"
        )
        return

    prepared = await _prepare_completed_result_for_delivery(
        payload=payload,
        content_type=content_type,
        meta=meta,
        result=result,
        user_prompt=user_prompt,
        locale=str(locale),
        renderer=renderer,
        chat_id=chat_id,
        user_id=str(user_id) if user_id else None,
    )
    if prepared is None:
        return
    prepared_result, artifact_content = prepared
    await _deliver_completed_content(
        payload=payload,
        content_type=content_type,
        meta=meta,
        renderer=renderer,
        chat_id=chat_id,
        response_message_id=response_message_id,
        result=prepared_result,
        artifact_content=artifact_content,
        user_id=user_id,
        locale=str(locale),
        user_prompt=user_prompt,
    )
    await _send_result_notes(renderer, chat_id, payload, meta, str(locale))


async def _send_result_notes(
    renderer: BotRenderer,
    chat_id: int | str,
    payload: TaskWebhookPayload,
    meta: dict,
    locale: str,
) -> None:
    """After a transcript: say if the backup or the standard model wrote it."""
    if payload.ran_on_hedge:
        await _send_hedge_notice(renderer, chat_id, meta, locale)
    elif language := (payload.meta_data or {}).get("economy_language"):
        await _send_notice(
            renderer,
            chat_id,
            meta,
            text(
                "messages.economy_other_language_notice",
                locale=locale,
                language=language_name(str(language), locale),
            ),
        )


# Names for the languages users send most, for the economy notice; anything
# else is shown as its code.
_LANGUAGE_NAMES = {
    "fa": {
        "ar": "عربی", "tr": "ترکی", "de": "آلمانی", "fr": "فرانسوی",
        "ru": "روسی", "es": "اسپانیایی", "it": "ایتالیایی", "pt": "پرتغالی",
        "ur": "اردو", "hi": "هندی", "ps": "پشتو", "az": "آذربایجانی",
        "tg": "تاجیکی", "zh": "چینی", "ja": "ژاپنی", "ko": "کره‌ای",
        "nl": "هلندی", "he": "عبری", "hy": "ارمنی", "ka": "گرجی",
    },
    "en": {
        "ar": "Arabic", "tr": "Turkish", "de": "German", "fr": "French",
        "ru": "Russian", "es": "Spanish", "it": "Italian", "pt": "Portuguese",
        "ur": "Urdu", "hi": "Hindi", "ps": "Pashto", "az": "Azerbaijani",
        "tg": "Tajik", "zh": "Chinese", "ja": "Japanese", "ko": "Korean",
        "nl": "Dutch", "he": "Hebrew", "hy": "Armenian", "ka": "Georgian",
    },
}  # fmt: skip


def language_name(code: str, locale: str) -> str:
    """Return the language name for ``code`` in the user's locale."""
    names = _LANGUAGE_NAMES.get(locale) or _LANGUAGE_NAMES["fa"]
    return names.get(code, code)


async def _send_notice(
    renderer: BotRenderer, chat_id: int | str, meta: dict, body: str
) -> None:
    """Send a short note after a delivered result. Best effort."""
    try:
        await renderer.send_text(
            chat_id, body, reply_to=_as_message_id(meta.get("reply_to_message_id"))
        )
    except Exception:
        logger.warning("notice not sent chat=%s", chat_id, exc_info=True)


async def _send_hedge_notice(
    renderer: BotRenderer, chat_id: int | str, meta: dict, locale: str
) -> None:
    """
    Tell the user the transcript came from the backup engine (owner, 2026-10-29).

    A separate short message, so the stored transcript (used by every later
    button) stays the text alone. Best effort: the result is already sent.
    """
    try:
        await renderer.send_text(
            chat_id,
            text("messages.hedge_notice", locale=locale),
            reply_to=_as_message_id(meta.get("reply_to_message_id")),
        )
    except Exception:
        logger.warning("hedge notice not sent chat=%s", chat_id, exc_info=True)


_INSUFFICIENT_QUOTA_DETAIL_RE = re.compile(r"insufficient_quota:([\d.]+):([\d.]+)")


async def _insufficient_quota_message(
    user_id: str | None,
    locale: str,
    workspace_id: str | None = None,
    raw_error: str = "",
) -> str:
    """
    Friendly, actionable message for an insufficient-quota task failure.

    Reports the balance of whichever account was actually charged for the
    task -- the workspace's shared pool when the task ran under an active
    workspace, otherwise the user's personal balance. Showing the wrong
    one (e.g. always personal balance) misleads the user about why the
    task failed and how much they need to add.

    When the processing service embedded the actual required amount in
    its error code (``insufficient_quota:{had}:{needed}`` -- not every
    task type does this yet), also reports how much more the user needs
    to charge, instead of leaving them to guess.
    """
    if not user_id:
        return text("messages.insufficient_credits", locale=locale)
    from decimal import Decimal, InvalidOperation

    from apps.bots.common.billing import format_quota
    from utils.clients.finance import SaasClient

    try:
        data = await SaasClient.get_quota("coin", user_id, workspace_id=workspace_id)
        billing_mode = data.get("billing_mode") or "postpaid"
        quota_raw = data.get("available", data.get("quota", 0))
        quota = format_quota(quota_raw)
        unit = data.get("unit") or text("labels.coin_unit", locale=locale)
        headroom = format_quota(data.get("remaining_headroom", quota_raw))
        debt = format_quota(data.get("outstanding_debt", 0))
    except Exception:
        logger.exception("Failed to fetch quota for insufficient-quota message")
        return text("messages.insufficient_credits", locale=locale)

    if billing_mode == "postpaid" and data.get("overdue") is True:
        return text("messages.credit_overdue", locale=locale)

    match = _INSUFFICIENT_QUOTA_DETAIL_RE.search(raw_error)
    if match:
        try:
            required_amount = Decimal(match.group(2))
            shortfall = format_quota(
                max(required_amount - Decimal(str(quota_raw)), Decimal("0"))
            )
            required = format_quota(required_amount)
        except InvalidOperation:
            match = None
    if match:
        if billing_mode == "postpaid":
            return text(
                "messages.insufficient_quota_postpaid_detailed",
                locale=locale,
                headroom=headroom,
                debt=debt,
                quota=quota,
                required=required,
                shortfall=shortfall,
                unit=unit,
            )
        return text(
            "messages.insufficient_quota_task_detailed",
            locale=locale,
            quota=quota,
            required=required,
            shortfall=shortfall,
            unit=unit,
        )
    if billing_mode == "postpaid":
        return text(
            "messages.insufficient_quota_postpaid",
            locale=locale,
            headroom=headroom,
            debt=debt,
            quota=quota,
            unit=unit,
        )
    return text(
        "messages.insufficient_quota_task", locale=locale, quota=quota, unit=unit
    )


def _admin_chat_id_for_platform(platform: str | None) -> int | str | None:
    """Pick Telegram vs Bale admin chat for operational alerts."""
    if platform == "bale":
        admin_id = Settings.bale_admin_chat_id or Settings.admin_chat_id
    else:
        admin_id = Settings.admin_chat_id
    if not admin_id:
        return None
    if isinstance(admin_id, str) and admin_id.isdecimal():
        return int(admin_id)
    return admin_id


async def _notify_admin_task_error(
    renderer: BotRenderer,
    *,
    payload: TaskWebhookPayload,
    meta: dict,
    raw_error: str,
    user_chat_id: int | str | None,
) -> None:
    """Forward the user's request to admin, then send technical failure context."""
    from apps.bots.common.admin_notify import notify_admin_with_user_message

    platform = str(meta.get("platform") or "telegram")
    admin_id = _admin_chat_id_for_platform(platform)
    if not admin_id:
        return
    if user_chat_id is not None and str(admin_id) == str(user_chat_id):
        return

    detail = (raw_error or "(empty)").strip()
    if len(detail) > 1500:
        detail = detail[:1500] + "…"

    lines = [
        "⚠️ خطای تسک AI",
        f"bot: {meta.get('bot_name') or '?'}",
        f"uid: {payload.uid}",
        f"user: {meta.get('user_id') or '?'}",
        f"chat: {user_chat_id or '?'}",
    ]
    username = meta.get("username") or meta.get("platform_user_id")
    if username:
        lines.append(f"username: {username}")
    action = meta.get("action_name") or meta.get("prompt_name")
    if action:
        lines.append(f"action: {action}")
    content_type = meta.get("content_type") or meta.get("source_type")
    if content_type:
        lines.append(f"type: {content_type}")
    lines.extend(["error:", detail])
    from apps.ai.recovery import failure_ref

    # The same code the user sees, so a forwarded notice and this alert meet.
    lines.append(f"پرونده: /trace_{failure_ref({**meta, 'task_uid': payload.uid})}")
    context = "\n".join(lines)

    user_message_id = meta.get("reply_to_message_id")
    await notify_admin_with_user_message(
        renderer,
        admin_id=admin_id,
        user_chat_id=user_chat_id,
        user_message_id=user_message_id,
        context_text=context,
        platform=platform,
        inline_keyboard=kb.replay_task_keyboard(payload.uid),
    )


# Our own fixed failure codes; anything else stays out of the stored reason.
_PLAIN_FAILURE_CODES = frozenset(
    {
        "completed_without_result",
        "unsupported_language",
        "no_clear_speech",
        "transcript_language_mismatch",
        "no_transcript",
        "no_speech",
    }
)
# Our code for a transcription that came back empty (no speech in the file).
_NO_SPEECH_CODE = "no_speech"
# ai-toolkit codes for files the local speech model refused, and their text.
_LOCAL_STT_REFUSALS = {
    "unsupported_language": "messages.stt_language_unsupported",
    "no_clear_speech": "messages.stt_no_clear_speech",
    # YouTube: only a translated track exists, or no transcript at all.
    "transcript_language_mismatch": "messages.youtube_transcript_language_mismatch",
    "no_transcript": "messages.youtube_no_transcript",
    _NO_SPEECH_CODE: "messages.transcribe_no_speech",
}
_NO_TRANSCRIPT_PREFIX = "No transcript found for video ID"


def _refusal_code(raw_error: str) -> str:
    """Canonical code of a deliberate refusal; the toolkit words one as a sentence."""
    code = raw_error.strip()
    return "no_transcript" if code.startswith(_NO_TRANSCRIPT_PREFIX) else code


async def _show_local_stt_refusal(
    renderer: BotRenderer | None,
    payload: TaskWebhookPayload,
    meta: dict,
    raw_error: str,
) -> bool:
    """
    Explain a file the local speech model refused; True when it was one.

    The codes: another language without credit for the standard model, or
    almost no words for the audio length.
    """
    key = _LOCAL_STT_REFUSALS.get(_refusal_code(raw_error))
    if not key:
        return False
    await _show_task_error(
        renderer,
        payload=payload,
        meta=meta,
        error_text=text(key, locale=str(meta.get("locale") or "fa")),
        raw_error=raw_error,
        upstream_credit=False,
        insufficient=False,
        notify_admin=False,
    )
    return True


# Toolkit code for a link that only leads to a sign-in page.
_LINK_LOGIN_CODE = "link_login_required"
# Toolkit code for a YouTube video whose transcript is not in the spoken language.
_TRANSCRIPT_MISMATCH_CODE = "transcript_language_mismatch"


def _task_failure_reason(
    *,
    upstream_credit: bool,
    insufficient: bool,
    reader_access_denied: bool,
    transcript_mismatch: bool = False,
    login_required: bool = False,
) -> str:
    """Keep actionable failure categories distinct in the event stream."""
    if upstream_credit:
        return "upstream_credit"
    if insufficient:
        return "insufficient_quota"
    if reader_access_denied:
        return "link_access_denied"
    if login_required:
        return _LINK_LOGIN_CODE
    if transcript_mismatch:
        return _TRANSCRIPT_MISMATCH_CODE
    return "processing_error"


async def _notify_task_error(payload: TaskWebhookPayload) -> None:
    from apps.ai import pending_tasks

    meta = await _resolve_delivery_meta(payload)
    task_lifecycle.attach_meta(meta)

    bot_name = meta.get("bot_name")
    user_id = meta.get("user_id")

    # task_report/error come straight from the processing service as raw
    # codes (e.g. "insufficient_quota"), not user-facing text -- showing
    # them verbatim is meaningless (and often unsafe) to a user. Swap in a
    # real explanation for the one actionable case (quota); everything else
    # uses the generic task_error message and forwards the raw detail to
    # the admin.
    raw_error = payload.task_report or payload.error or ""
    if not raw_error and payload.task_status == "error" and payload.result:
        raw_error = str(payload.result)
    upstream_credit = bool(raw_error) and is_upstream_credit_error(raw_error)
    insufficient = bool(raw_error) and is_insufficient_credit_error(raw_error)
    reader_access_denied = bool(
        re.fullmatch(r"Jina Reader error:\s*403", raw_error.strip(), re.IGNORECASE)
    )
    transcript_mismatch = raw_error.strip() == _TRANSCRIPT_MISMATCH_CODE
    login_required = raw_error.strip() == _LINK_LOGIN_CODE
    should_notify_admin = not insufficient and not upstream_credit

    failure_reason = _task_failure_reason(
        upstream_credit=upstream_credit,
        insufficient=insufficient,
        reader_access_denied=reader_access_denied,
        transcript_mismatch=transcript_mismatch,
        login_required=login_required,
    )

    from apps.ai import task_case

    await task_case.note_failure(payload.uid, failure_reason, raw_error)

    from apps.ai import delivery_ledger as _ledger

    try:
        await _ledger.note_failed(
            payload.uid,
            failure_reason
            + (
                f":{_refusal_code(raw_error)}"
                if _refusal_code(raw_error) in _PLAIN_FAILURE_CODES
                else ""
            ),
        )
    except Exception:
        logger.warning("could not record failed outcome for %s", payload.uid)

    if user_id:
        from apps.ai.insights import emit_job_event, prompt_title
        from apps.ai.replay import record_user_failed_task

        if insufficient or upstream_credit:
            await record_user_failed_task(str(user_id), payload.uid)

        await emit_job_event(
            "job_failed",
            job_id=payload.uid,
            user_id=str(user_id),
            workspace_id=str(meta.get("workspace_id") or "") or None,
            source_type=str(
                meta.get("source_type") or meta.get("content_type") or "unknown"
            ),
            channel=str(meta.get("platform") or "") or None,
            phone_number=str(meta.get("phone_number") or "") or None,
            telegram_user_id=str(meta.get("telegram_user_id") or "") or None,
            workspace_name=str(meta.get("workspace_name") or "") or None,
            attributes={
                "reason": _task_failure_reason(
                    upstream_credit=upstream_credit,
                    insufficient=insufficient,
                    reader_access_denied=reader_access_denied,
                    transcript_mismatch=transcript_mismatch,
                    login_required=login_required,
                ),
                "provider_report_present": bool(raw_error),
                "prompt_title": prompt_title(
                    action_name=meta.get("action_name"),
                    user_prompt=meta.get("user_prompt"),
                ),
            },
        )

    renderer = get_renderer(str(bot_name)) if bot_name else None
    # A file the local speech model refused on purpose (ai-toolkit 0.1.115):
    # nothing was billed and a retry gives the same answer.
    if await _handle_auxiliary_task_error(
        payload, meta, renderer, raw_error=raw_error, insufficient=insufficient
    ) or await _show_local_stt_refusal(renderer, payload, meta, raw_error):
        await pending_tasks.remove(payload.uid)
        return

    # Without credit but with a free model at hand: ask. The top-up path is
    # the replay recorded above; the free path is the offer's button.
    if insufficient and free_offer.TASK_MARKER in raw_error:
        locale = str(meta.get("locale") or "fa")
        await _show_task_error(
            renderer,
            payload=payload,
            meta=meta,
            error_text=text("messages.free_offer_question", locale=locale),
            raw_error=raw_error,
            upstream_credit=False,
            insufficient=True,
            notify_admin=False,
            keyboard=kb.free_offer_keyboard(f"t:{payload.uid}", locale),
        )
        await pending_tasks.remove(payload.uid)
        return

    # Quota is an account action, not a transient processing failure. Show the
    # actual billing scope and payment controls without submitting another task.
    if insufficient:
        await _show_task_error(
            renderer,
            payload=payload,
            meta=meta,
            error_text=await _insufficient_quota_message(
                str(user_id) if user_id else None,
                str(meta.get("locale") or "fa"),
                workspace_id=str(meta.get("workspace_id") or "") or None,
                raw_error=raw_error,
            )
            + first_pages.note(raw_error, meta, str(meta.get("locale") or "fa")),
            raw_error=raw_error,
            upstream_credit=False,
            insufficient=True,
            notify_admin=False,
            keyboard=first_pages.keyboard(
                raw_error, payload.uid, meta, str(meta.get("locale") or "fa")
            ),
        )
        await pending_tasks.remove(payload.uid)
        return

    # Neither provider funding nor Reader access denial is fixed by charging
    # the user or submitting the same request again. A Reader 403 also does
    # not imply that the entire site is unsupported.
    if upstream_credit or reader_access_denied or transcript_mismatch or login_required:
        await _show_task_error(
            renderer,
            payload=payload,
            meta=meta,
            error_text=text(
                "messages.openrouter_unavailable"
                if upstream_credit
                else "messages.youtube_transcript_language"
                if transcript_mismatch
                else "messages.link_login_required"
                if login_required
                else "messages.link_access_denied",
                locale=str(meta.get("locale") or "fa"),
            ),
            raw_error=raw_error,
            upstream_credit=upstream_credit,
            insufficient=False,
            notify_admin=False,
        )
        await pending_tasks.remove(payload.uid)
        return

    # Delivery retries must not create another billable provider task.
    from apps.ai import recovery

    recovery_text = await recovery.recover_failed_task(payload.uid, meta)
    from apps.ai import delivery_ledger
    from apps.bots.common import feedback_cases

    durable = await delivery_ledger.get(payload.uid)
    if durable:
        await feedback_cases.for_task(durable)
    if recovery_text is not None:
        await _show_task_error(
            renderer,
            payload=payload,
            meta=meta,
            error_text=recovery_text,
            raw_error=raw_error,
            upstream_credit=upstream_credit,
            insufficient=insufficient,
            notify_admin=should_notify_admin,
        )
    await pending_tasks.remove(payload.uid)


async def _handle_auxiliary_task_error(
    payload: TaskWebhookPayload,
    meta: dict,
    renderer: BotRenderer | None,
    *,
    raw_error: str,
    insufficient: bool,
) -> bool:
    """Keep notes/blog failures within their own user-facing recovery paths."""
    chat_id = _as_chat_id(meta.get("chat_id"))
    if not renderer or chat_id is None:
        return False
    if meta.get("auto_structure_source_uid"):
        await _deliver_original_after_notes_failure(
            payload, meta, renderer, raw_error=raw_error, insufficient=insufficient
        )
        return True
    if not meta.get("blog_publish"):
        return False
    from apps.bots.blog_automation import notify_async_publish_failure

    try:
        await notify_async_publish_failure(
            renderer=renderer,
            chat_id=chat_id,
            message_id=_as_message_id(meta.get("message_id")),
            title=str(meta.get("blog_title") or meta.get("blog_topic") or "مقاله"),
            token=str(meta.get("blog_token") or ""),
        )
    except Exception:
        logger.exception("Failed to notify blog retry controls for %s", payload.uid)
    return True


async def _deliver_original_after_notes_failure(
    payload: TaskWebhookPayload,
    meta: dict,
    renderer: BotRenderer,
    *,
    raw_error: str,
    insufficient: bool,
) -> None:
    """Keep a successful transcript usable even if the optional notes job fails."""
    from apps.ai import delivery_ledger

    user_id = str(meta.get("user_id") or "")
    chat_id = _as_chat_id(meta.get("chat_id"))
    if chat_id is None:
        raise RuntimeError("Missing transcript delivery chat")
    raw = await _original_transcript(meta, user_id)
    fallback_meta = {
        **{k: v for k, v in meta.items() if k not in {"action_name", "derived"}},
        "auto_structured": False,
        "auto_summary": False,
        "auto_structure_failed": True,
        "file_name_hint": meta.get("transcript_file_name_hint"),
        "task_uid": payload.uid,
    }
    await delivery_ledger.collection().update_one(
        {"task_uid": payload.uid},
        {
            "$set": {
                "meta_data": fallback_meta,
                "prepared_artifact_id": meta["raw_transcript_artifact_id"],
            }
        },
    )
    await _deliver_completed_content(
        payload=payload.model_copy(update={"provider_meta": {}}),
        content_type="voice",
        meta=fallback_meta,
        renderer=renderer,
        chat_id=chat_id,
        response_message_id=_as_message_id(meta.get("message_id")),
        result=raw,
        artifact_content=raw,
        user_id=user_id,
        locale=str(meta.get("locale") or "fa"),
        user_prompt="",
    )
    delivered = await delivery_ledger.get(payload.uid)
    if not delivered or not delivered.get("message_ids"):
        return
    notice = text(
        "messages.auto_summary_unavailable"
        if meta.get("auto_summary")
        else "messages.auto_structure_unavailable",
        locale=str(meta.get("locale") or "fa"),
    )
    if insufficient:
        notice += "\n\n" + await _insufficient_quota_message(
            user_id,
            str(meta.get("locale") or "fa"),
            workspace_id=meta.get("workspace_id"),
            raw_error=raw_error,
        )
    try:
        if insufficient and not notice.endswith(text("messages.credit_overdue", locale=str(meta.get("locale") or "fa"))):
            await renderer.send_inline_text(
                chat_id,
                notice,
                kb.buy_credits_keyboard(),
                reply_to=meta.get("reply_to_message_id"),
            )
        else:
            await renderer.send_text(
                chat_id,
                notice,
                reply_to=meta.get("reply_to_message_id"),
            )
    except Exception:
        logger.exception("Could not explain notes fallback for %s", payload.uid)


async def _repeat_if_scrolled_away(
    renderer: BotRenderer,
    task_uid: str,
    meta: dict,
    error_text: str,
    keyboard: object,
) -> None:
    """
    Say why the request stopped again, as a new message, if the chat moved on.

    An edit sends no notification: whoever wrote meanwhile never scrolls back
    to the old progress message and believes the file did not arrive.
    """
    from apps.ai import delivery_ledger, request_events
    from apps.bots.common.models import MessageLog

    row = await delivery_ledger.get(task_uid)
    if not row or not row.get("submitted_at"):
        return
    wrote_since = await MessageLog.get_pymongo_collection().find_one({
        "platform": str(meta.get("platform") or "telegram"),
        "chat_id": str(meta.get("chat_id")),
        "direction": "inbound",
        "bot_name": str(meta.get("bot_name")),
        # Only words count: the next files of a batch are not «moved on».
        "file_id": None,
        "created_at": {"$gt": datetime.fromtimestamp(row["submitted_at"], UTC)},
    })
    if wrote_since:
        request_events.emit(
            "task.stop_repeated",
            status="ok",
            refs=[f"task:{task_uid}"],
            trace_id=meta.get("trace_id"),
        )
        await renderer.send_inline_text(
            _as_chat_id(meta.get("chat_id")),
            error_text,
            keyboard,
            reply_to=_as_message_id(meta.get("reply_to_message_id")),
        )


async def _show_task_error(
    renderer: BotRenderer | None,
    *,
    payload: TaskWebhookPayload,
    meta: dict,
    error_text: str,
    raw_error: str,
    upstream_credit: bool,
    insufficient: bool,
    notify_admin: bool,
    keyboard: object | None = None,
) -> None:
    """Replace the user's processing message with the error and alert admin."""
    chat_id = _as_chat_id(meta.get("chat_id"))
    message_id = _as_message_id(meta.get("message_id"))
    bot_name = meta.get("bot_name")
    if not (chat_id and bot_name):
        return
    if renderer is None or message_id is None:
        logger.error("No renderer registered for bot %s (task error)", bot_name)
        return
    try:
        if upstream_credit:
            from apps.bots.common.context import (
                notify_admin_openrouter_credits_exhausted,
            )

            await notify_admin_openrouter_credits_exhausted(renderer, chat_id)
        show_purchase = insufficient and error_text != text(
            "messages.credit_overdue", locale=str(meta.get("locale") or "fa")
        )
        if keyboard is None and show_purchase:
            keyboard = kb.buy_credits_keyboard()
        await renderer.edit_message(
            chat_id,
            message_id,
            error_text,
            inline_keyboard=keyboard,
        )
        from apps.ai.delivery_ledger import note_receipt

        await note_receipt(message_id)
        task_lifecycle.mark_accepted()
        if show_purchase and free_offer.TASK_MARKER not in raw_error:
            try:
                await _repeat_if_scrolled_away(
                    renderer, payload.uid, meta, error_text, keyboard
                )
            except Exception:
                logger.warning("stop reason not repeated for %s", payload.uid)
    except Exception:
        logger.exception("Failed to notify task error for %s", payload.uid)
    if notify_admin:
        await _notify_admin_task_error(
            renderer,
            payload=payload,
            meta=meta,
            raw_error=raw_error,
            user_chat_id=chat_id,
        )


async def _notify_task_progress(payload: TaskWebhookPayload) -> None:
    """
    Edit the "processing..." message to show progress on a long task.

    Unlike ``_notify_task_error``, the task is still running -- the
    pending record must survive (touched, not removed) so the eventual
    completed/error webhook can still find its routing meta.
    """
    from apps.ai import pending_tasks

    meta = await _resolve_delivery_meta(payload)
    phase = payload.processing_phase
    phase_keys = {
        "queued": "messages.transcribe_queued",
        "video_audio_extraction": "messages.transcribe_extracting_audio",
        "soniox_transcription": "messages.transcribe_running",
        "economy_transcription": "messages.transcribe_running",
        "structuring": "messages.transcribe_structuring",
        "delivery": "messages.transcribe_delivering",
    }
    if phase:
        from apps.ai import delivery_ledger

        try:
            if not await delivery_ledger.advance_progress(payload.uid, phase):
                return
        except Exception:
            logger.exception("Failed to persist phase for task %s", payload.uid)
            return
    chat_id = _as_chat_id(meta.get("chat_id"))
    message_id = _as_message_id(meta.get("message_id"))
    bot_name = meta.get("bot_name")
    locale = str(meta.get("locale", "fa"))

    renderer = get_renderer(str(bot_name)) if bot_name else None
    if chat_id and bot_name and renderer and message_id is not None:
        match = _PAGE_PROGRESS_RE.match(payload.task_report or "")
        if phase in phase_keys:
            progress_text = text(phase_keys[phase], locale=locale)
        elif match:
            # Same line the 30-second heartbeat shows: pages, elapsed, left.
            from apps.bots.common.progress_text import page_status_text

            done, total = int(match.group(1)), int(match.group(2))
            pending = await pending_tasks.get(payload.uid) or {}
            submitted = float(pending.get("submitted_at") or time.time())
            progress_text = page_status_text(
                done, total, time.time() - submitted, locale
            )
            try:
                await pending_tasks.set_page_progress(payload.uid, done, total)
            except Exception:
                logger.warning("could not store page progress for %s", payload.uid)
        else:
            progress_text = (
                text(
                    "messages.processing_progress_percent",
                    locale=locale,
                    progress=payload.task_progress,
                )
            )
        try:
            from apps.bots.common.pricing import with_estimate

            await renderer.edit_message(
                chat_id,
                message_id,
                with_estimate(
                    progress_text, meta.get("estimate_line"), meta.get("eta_line")
                ),
            )
        except Exception:
            logger.exception("Failed to notify task progress for %s", payload.uid)
    elif chat_id and bot_name:
        logger.error("No renderer registered for bot %s (task progress)", bot_name)

    try:
        await pending_tasks.touch(payload.uid)
        await pending_tasks.mark_real_progress(payload.uid, time.time())
    except Exception:
        logger.exception("Failed to record progress activity for %s", payload.uid)


async def _process_ocr_webhook(payload: TaskWebhookPayload) -> None:
    await _deliver_result(payload, "document")


async def _process_transcribe_webhook(payload: TaskWebhookPayload) -> None:
    await _deliver_result(payload, "voice")


@router.post("/ocr/webhook/")
async def ocr_webhook(
    payload: TaskWebhookPayload, background_tasks: BackgroundTasks
) -> dict:
    background_tasks.add_task(_deliver_result, payload, "document")
    return {"status": "accepted"}


@router.post("/transcribe/webhook/")
async def transcribe_webhook(
    payload: TaskWebhookPayload, background_tasks: BackgroundTasks
) -> dict:
    background_tasks.add_task(_deliver_result, payload, "voice")
    return {"status": "accepted"}


@router.post("/webpage/webhook/")
async def webpage_webhook(
    payload: TaskWebhookPayload, background_tasks: BackgroundTasks
) -> dict:
    background_tasks.add_task(_deliver_result, payload, "url")
    return {"status": "accepted"}


@router.post("/youtube/webhook/")
async def youtube_webhook(
    payload: TaskWebhookPayload, background_tasks: BackgroundTasks
) -> dict:
    background_tasks.add_task(_deliver_result, payload, "youtube")
    return {"status": "accepted"}


@router.post("/promptic/webhook/")
async def promptic_webhook(
    payload: TaskWebhookPayload, background_tasks: BackgroundTasks
) -> dict:
    background_tasks.add_task(_deliver_result, payload, "promptic")
    return {"status": "accepted"}


@router.post("/blog/trigger-proposal/")
async def trigger_blog_proposal() -> dict:
    from apps.bots.blog_automation import trigger_daily_proposal

    success = await trigger_daily_proposal()
    return {"status": "ok" if success else "failed"}
