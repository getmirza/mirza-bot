"""Chat-from-result and promptic action callbacks."""

from __future__ import annotations

import logging

from apps.bots.common import actions
from apps.bots.common.callbacks.content import get_content, get_original_content
from apps.bots.common.delivery import deliver_md_result, deliver_plain_text
from apps.bots.common.events import CallbackEvent, MessageEvent, MessageRef
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
    sent_message_id,
)
from apps.bots.common.meaningful_name import is_meaningful_name
from utils.i18n import text
from utils.tracing import get_trace_id, sanitize_trace_id

logger = logging.getLogger(__name__)


def _timed_source(artifact: object | None) -> dict:
    """
    Name the transcript a notes (جزوه) task is made from.

    AI Toolkit uses it to add the time of each section, after it checks that
    the text is still that transcript.
    """
    meta = (getattr(artifact, "meta_data", None) or {}) if artifact else {}
    uid = meta.get("source_task_uid") or meta.get("task_uid")
    return {"timed_source_uid": str(uid)} if uid else {}


# Times in these results jump to that moment of the media they reply to.
_TIMED_ACTIONS = frozenset({"outline", "highlights"})


def _media_reply_target(
    artifact: object | None, action_name: str, platform: str = "telegram"
) -> str | None:
    """
    Return the message of the voice or video a timed result must reply to.

    Telegram makes a time ("1:23") tappable only when the message replies to
    the media itself, not to the text made from it (owner's test, 2026-12-01).
    None when the media is not a message in this chat (a link), so the result
    replies where it did.
    """
    # Only Telegram turns a time into a tap; elsewhere keep the normal reply.
    if platform != "telegram" or action_name not in _TIMED_ACTIONS or artifact is None:
        return None
    media_id = (getattr(artifact, "meta_data", None) or {}).get("media_message_id")
    return str(media_id) if media_id else None


def _source_facts(artifact: object | None) -> dict:
    """
    Name the original a result is made from, and what to say about it.

    The original is the artifact itself, or the one it was made from when it
    is already a result (a summary of a summary). Its address and length go on
    the new result, so a forwarded message still shows its source.
    """
    if artifact is None:
        return {}
    meta = getattr(artifact, "meta_data", None) or {}
    source_id = meta.get("source_artifact_id") or (
        None if meta.get("derived") else str(getattr(artifact, "id", "") or "")
    )
    facts = {
        "source_artifact_id": source_id,
        "origin_url": meta.get("origin_url"),
        "source_duration_seconds": meta.get("source_duration_seconds")
        or meta.get("duration_seconds"),
    }
    return {key: value for key, value in facts.items() if value}


async def _parent_trace(artifact: object | None) -> dict:
    """
    Link a button's task to the request that produced the result it acts on.

    The button starts its own trace; this records the source result's trace
    and task so one case file can show both. Never raises.
    """
    meta = (getattr(artifact, "meta_data", None) or {}) if artifact else {}
    parent_task = meta.get("task_uid")
    parent_trace = sanitize_trace_id(meta.get("trace_id"))
    if parent_task and not parent_trace:
        try:
            from apps.ai import delivery_ledger

            row = await delivery_ledger.get(str(parent_task)) or {}
            row_meta = row.get("meta_data") or {}
            parent_trace = sanitize_trace_id(row_meta.get("trace_id"))
        except Exception:
            logger.debug(
                "parent trace lookup failed task=%s", parent_task, exc_info=True
            )
    if not parent_trace and not parent_task:
        return {}
    logger.info(
        "trace linked: parent=%s child=%s parent_task=%s",
        parent_trace,
        get_trace_id(),
        parent_task,
    )
    return {"parent_trace_id": parent_trace, "parent_task_uid": parent_task}


async def handle_chat_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle chat:transcript / chat:voice. Returns True when handled."""
    if data == "chat:transcript":
        verified = await require_verified_callback(event, ctx, locale)
        if not verified:
            return True
        usso_uid, bot_user = verified
        workspace_id = getattr(bot_user, "telegram_workspace_id", None)
        await _handle_transcript_chat(
            event, ctx, locale, usso_uid, workspace_id=workspace_id
        )
        return True

    if data == "chat:voice":
        verified = await require_verified_callback(event, ctx, locale)
        if not verified:
            return True
        usso_uid, bot_user = verified
        workspace_id = getattr(bot_user, "telegram_workspace_id", None)
        await _handle_voice_chat(
            event, ctx, locale, usso_uid, workspace_id=workspace_id
        )
        return True

    return False


async def handle_action_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    user_id: str | None,
) -> bool:
    """Handle action:* promptic callbacks. Returns True when handled."""
    if not data.startswith("action:"):
        return False

    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, bot_user = verified
    action_name = data.split(":", 1)[1]
    ui_locale = (bot_user.preferred_language if bot_user else None) or locale or "fa"

    if action_name == "raw_transcript" and user_id:
        await _send_raw_transcript(event, ctx, user_id, ui_locale)
        return True

    prompt = actions.map_callback_action(action_name)
    if prompt and user_id:
        await _submit_promptic_action(
            event=event,
            ctx=ctx,
            action_name=action_name,
            prompt=prompt,
            ui_locale=ui_locale,
            user_id=usso_uid,
            bot_user=bot_user,
        )
    return True


async def _send_raw_transcript(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    user_id: str,
    locale: str,
) -> None:
    """
    Deliver the stored transcript without invoking a model.

    Transcripts are often longer than one message (MIRZA-BOT-7): send the
    escaped text in parts, never as raw HTML in a single message.
    """
    content = await get_original_content(event, ctx, user_id=user_id)
    if not content or not content.strip():
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=locale),
            reply_to=event.message_id,
        )
        return
    outcome = await deliver_plain_text(
        ctx.renderer,
        chat_id=event.chat_id,
        message_id=event.message_id,
        text_value=content,
        locale=locale,
        user_id=user_id,
    )
    logger.info(
        "raw_transcript delivered chat_id=%s message_id=%s chars=%s parts=%s",
        event.chat_id,
        event.message_id,
        len(content),
        len(outcome.message_ids),
    )


async def _excerpt_source_id(event: CallbackEvent, user_id: str) -> str | None:
    """Return the stored text an excerpt is checked against: the one read."""
    from apps.bots.common.context import get_artifact_by_platform_message

    artifact = await get_artifact_by_platform_message(
        event.platform,
        str(event.chat_id),
        str(event.message_id),
        user_id=user_id,
        workspace_id=None,
    )
    return str(artifact.id) if artifact is not None else None


async def _submit_promptic_action(
    *,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    action_name: str,
    prompt: str,
    ui_locale: str,
    user_id: str,
    bot_user: object | None,
) -> None:
    """Submit one deduplicated prompt action against its stored source."""
    from apps.bots.common import action_requests
    from apps.bots.common.context import get_artifact_by_platform_message

    workspace_id = getattr(bot_user, "telegram_workspace_id", None)
    content = await get_content(event, ctx, user_id=user_id)
    if not content:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=ui_locale),
            reply_to=event.message_id,
        )
        return
    if action_name == "translate":
        target_lang = actions.resolve_translate_target_language(content, ui_locale)
    elif action_name == "summarize":
        # The user's language, like the automatic summary; "auto" would
        # summarize an English text in English.
        target_lang = ui_locale
    else:
        target_lang = "auto"
    action_key = action_requests.key(
        event.platform,
        ctx.bot_name,
        event.chat_id,
        event.message_id,
        user_id,
        workspace_id,
        action_name,
    )
    if not await action_requests.claim(action_key):
        await ctx.renderer.send_text(
            event.chat_id,
            "این رو قبلاً زدی و دارم انجامش می‌دم؛ لازم نیست دوباره بزنی.",
            reply_to=event.message_id,
        )
        return
    processing_msg = await ctx.renderer.send_text(
        event.chat_id,
        actions.processing_status_text(action_name, locale=ui_locale),
        reply_to=event.message_id,
    )
    processing_msg_id = sent_message_id(processing_msg, event.message_id)
    artifact = await get_artifact_by_platform_message(
        event.platform,
        str(event.chat_id),
        str(event.message_id),
        user_id=user_id,
        workspace_id=workspace_id,
    )
    source_name = None
    if artifact:
        # The delivered title first; a machine-made name ("voice") is skipped.
        source_name = next(
            (
                name
                for name in (artifact.base_name, artifact.original_name)
                if is_meaningful_name(name)
            ),
            None,
        )
        caption_metadata = (getattr(artifact, "meta_data", None) or {}).get(
            "caption_metadata"
        )
        if isinstance(caption_metadata, str) and caption_metadata.strip():
            content = (
                f"[متادیتای فایل]\n{caption_metadata.strip()}\n\n[محتوا]\n{content}"
            )
            if action_name == "translate":
                target_lang = actions.resolve_translate_target_language(
                    content, ui_locale
                )
    name_locale = target_lang if action_name == "translate" else ui_locale
    meta = {
        **dict(event.metadata),
        "action_key": action_key,
        "chat_id": event.chat_id,
        "message_id": processing_msg_id,
        "reply_to_message_id": event.message_id,
        "bot_name": ctx.bot_name,
        "platform": event.platform,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "locale": ui_locale,
        "action_name": action_name,
        "file_name_hint": actions.action_file_name_hint(
            action_name, source_name, name_locale
        ),
        "target_language": target_lang,
        # What the text came from (voice, video, document, x_post...): decides
        # whether follow-up results offer "minutes".
        "origin_content_type": (
            (getattr(artifact, "meta_data", None) or {}).get("origin_content_type")
            or getattr(artifact, "source_type", "")
            or ""
        ),
        **await _parent_trace(artifact),
        **_timed_source(artifact),
        **_source_facts(artifact),
        # «گزیده‌ی سخن» is checked against this exact text when it comes back.
        **(
            {"excerpt_source_artifact_id": await _excerpt_source_id(event, user_id)}
            if action_name == "excerpt"
            else {}
        ),
    }
    if reply_to_media := _media_reply_target(
        artifact, action_name, event.platform
    ):
        meta["reply_to_message_id"] = reply_to_media
        meta["timed_media_message_id"] = reply_to_media
    await _run_promptic_action(
        event=event,
        ctx=ctx,
        action_name=action_name,
        prompt=prompt,
        content=content,
        target_lang=target_lang,
        action_key=action_key,
        processing_msg_id=processing_msg_id,
        meta=meta,
        user_id=user_id,
        workspace_id=workspace_id,
    )


async def _run_promptic_action(
    *,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    action_name: str,
    prompt: str,
    content: str,
    target_lang: str,
    action_key: str,
    processing_msg_id: int | str,
    meta: dict,
    user_id: str,
    workspace_id: str | None,
) -> None:
    """Submit the prompt task and open a case if its acceptance is unclear."""
    from apps.bots.common import action_requests

    try:
        result = await actions.run_promptic_action(
            prompt_name=prompt,
            content=content,
            user_id=user_id,
            target_language=target_lang,
            meta_data=meta,
            workspace_id=workspace_id,
        )
        task_uid = str(result.get("uid") or result.get("id") or "")
        if task_uid:
            await action_requests.submitted(action_key, task_uid)
    except Exception:
        logger.exception("Promptic action %s submission failed", action_name)
        task_uid = ""
    if not task_uid:
        await _report_unconfirmed_action(
            event=event,
            ctx=ctx,
            processing_msg_id=processing_msg_id,
            action_key=action_key,
            meta=meta,
            user_id=user_id,
        )


async def _report_unconfirmed_action(
    *,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    processing_msg_id: int | str,
    action_key: str,
    meta: dict,
    user_id: str,
) -> None:
    """Create a support case when task submission was not confirmed."""
    from apps.bots.common import feedback_cases

    case = await feedback_cases.for_task(
        {
            "task_uid": f"action-{action_key}",
            "user_id": user_id,
            "meta_data": {
                **meta,
                "platform_user_id": str(event.sender.id) if event.sender else "",
            },
        },
        kind="delivery_uncertain",
    )
    await ctx.renderer.edit_message(
        event.chat_id,
        processing_msg_id,
        "مطمئن نیستم درخواستت ثبت شده یا نه؛ برای اینکه دوبار ازت هزینه کم نشه، "
        "دوباره نفرستادمش و دارم پیگیریش می‌کنم. لازم نیست دوباره بزنی.\n"
        f"کد پیگیری: {case['case_id']}",
    )


async def _handle_voice_chat(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    usso_uid: str,
    *,
    workspace_id: str | None = None,
) -> None:
    """Send a transcribed voice result directly to chat with reply-chain context."""
    from apps.bots.common import context

    transcript = await get_content(event, ctx, user_id=usso_uid)
    if not transcript:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=locale),
            reply_to=event.message_id,
        )
        return

    stored = await context.get_message_by_platform_id(
        event.platform,
        str(event.chat_id),
        str(event.message_id),
    )
    reply_to = (
        MessageRef(message_id=stored.reply_to_platform_message_id)
        if stored and stored.reply_to_platform_message_id
        else None
    )
    chat_event = MessageEvent(
        platform=event.platform,
        chat_id=event.chat_id,
        message_id=event.message_id,
        sender=event.sender,
        reply_to=reply_to,
    )
    try:
        response = await context.chat_completion(
            chat_event,
            transcript,
            locale=locale,
            renderer=ctx.renderer,
            usso_uid=usso_uid,
            workspace_id=workspace_id,
        )
    except (
        context.InsufficientCreditsError,
        context.OpenRouterCreditsExhaustedError,
    ) as exc:
        response = await context.message_for_credit_failure(
            exc,
            renderer=ctx.renderer,
            chat_id=event.chat_id,
            locale=locale,
        )

    delivery = await deliver_md_result(
        ctx.renderer,
        chat_id=event.chat_id,
        message_id=event.message_id,
        result=response,
        content_type="chat",
        user_id=usso_uid,
        workspace_id=workspace_id,
        locale=locale,
        include_actions=False,
        free_fallback=bool(getattr(response, "free_fallback", False)),
    )
    response_message_id = delivery.message_id or event.message_id
    if str(response_message_id) == str(event.message_id):
        logger.warning("Assistant message id matched voice chat %s", event.message_id)
        return
    await context.store_message(
        platform=event.platform,
        platform_chat_id=str(event.chat_id),
        platform_message_id=str(response_message_id),
        role="assistant",
        content=response,
        user_id=usso_uid,
        reply_to_platform_message_id=str(event.message_id),
        content_type="text",
    )


async def _handle_transcript_chat(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    usso_uid: str,
    *,
    workspace_id: str | None = None,
) -> None:
    """Send a transcribed voice message to chat with its reply-chain context."""
    from apps.bots.common import context

    transcript = await get_content(event, ctx, user_id=usso_uid)
    if not transcript:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=locale),
            reply_to=event.message_id,
        )
        return

    stored = await context.get_message_by_platform_id(
        event.platform,
        str(event.chat_id),
        str(event.message_id),
    )
    reply_to = (
        MessageRef(message_id=stored.reply_to_platform_message_id)
        if stored and stored.reply_to_platform_message_id
        else None
    )
    chat_event = MessageEvent(
        platform=event.platform,
        chat_id=event.chat_id,
        message_id=event.message_id,
        sender=event.sender,
        reply_to=reply_to,
    )
    try:
        response = await context.chat_completion(
            chat_event,
            transcript,
            locale=locale,
            renderer=ctx.renderer,
            usso_uid=usso_uid,
            workspace_id=workspace_id,
        )
    except (
        context.InsufficientCreditsError,
        context.OpenRouterCreditsExhaustedError,
    ) as exc:
        response = await context.message_for_credit_failure(
            exc,
            renderer=ctx.renderer,
            chat_id=event.chat_id,
            locale=locale,
        )

    delivery = await deliver_md_result(
        ctx.renderer,
        chat_id=event.chat_id,
        message_id=event.message_id,
        result=response,
        content_type="chat",
        user_id=usso_uid,
        workspace_id=workspace_id,
        locale=locale,
        include_actions=False,
        free_fallback=bool(getattr(response, "free_fallback", False)),
    )
    response_message_id = delivery.message_id or event.message_id
    if str(response_message_id) == str(event.message_id):
        logger.warning("Assistant message id matched transcript %s", event.message_id)
        return
    await context.store_message(
        platform=event.platform,
        platform_chat_id=str(event.chat_id),
        platform_message_id=str(response_message_id),
        role="assistant",
        content=response,
        user_id=usso_uid,
        reply_to_platform_message_id=str(event.message_id),
    )
