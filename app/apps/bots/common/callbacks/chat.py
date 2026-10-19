"""Chat-from-result and promptic action callbacks."""

from __future__ import annotations

import logging

from apps.bots.common import actions
from apps.bots.common.callbacks.content import get_content
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.events import CallbackEvent, MessageEvent, MessageRef
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
    sent_message_id,
)
from utils.i18n import text

logger = logging.getLogger(__name__)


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

    # Raw Transcript action: delivers the full raw text directly without LLM summarization
    if action_name == "raw_transcript" and user_id:
        content = await get_content(event, ctx, user_id=user_id)
        if not content:
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.no_content", locale=ui_locale),
                reply_to=event.message_id,
            )
            return True
        await ctx.renderer.send_text(
            event.chat_id,
            content,
            reply_to=event.message_id,
        )
        return True

    prompt = actions.map_callback_action(action_name)
    if prompt and user_id:
        ui_locale = (
            (bot_user.preferred_language if bot_user else None) or locale or "fa"
        )
        content = await get_content(event, ctx, user_id=user_id)
        if not content:
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.no_content", locale=ui_locale),
                reply_to=event.message_id,
            )
            return True
        target_lang = (
            actions.resolve_translate_target_language(content, ui_locale)
            if action_name == "translate"
            else "auto"
        )
        from apps.bots.common import action_requests

        action_key = action_requests.key(
            event.platform,
            ctx.bot_name,
            event.chat_id,
            event.message_id,
            usso_uid,
            bot_user.telegram_workspace_id if bot_user else None,
            action_name,
        )
        if not await action_requests.claim(action_key):
            await ctx.renderer.send_text(
                event.chat_id,
                "این اقدام قبلاً ثبت شده و هنوز در حال پیگیری است.",
                reply_to=event.message_id,
            )
            return True
        processing_msg = await ctx.renderer.send_text(
            event.chat_id,
            actions.processing_status_text(action_name, locale=ui_locale),
            reply_to=event.message_id,
        )
        processing_msg_id = sent_message_id(processing_msg, event.message_id)
        from apps.bots.common.context import get_artifact_by_platform_message

        artifact = await get_artifact_by_platform_message(
            event.platform,
            str(event.chat_id),
            str(event.message_id),
            user_id=usso_uid,
            workspace_id=(bot_user.telegram_workspace_id if bot_user else None),
        )
        source_name = None
        if artifact:
            source_name = artifact.base_name or artifact.original_name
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
        # Name the file from the translation target (EN→translation-, FA→ترجمه-).
        name_locale = target_lang if action_name == "translate" else ui_locale
        output_name = actions.action_file_name_hint(
            action_name, source_name, name_locale
        )
        meta = {
            **dict(event.metadata),
            "action_key": action_key,
            "chat_id": event.chat_id,
            "message_id": processing_msg_id,
            "reply_to_message_id": event.message_id,
            "bot_name": ctx.bot_name,
            "platform": event.platform,
            "user_id": usso_uid,
            "workspace_id": (bot_user.telegram_workspace_id if bot_user else None),
            "locale": ui_locale,
            "action_name": action_name,
            "file_name_hint": output_name,
            "target_language": target_lang,
        }
        try:
            result = await actions.run_promptic_action(
                prompt_name=prompt,
                content=content,
                user_id=usso_uid,
                target_language=target_lang,
                meta_data=meta,
                workspace_id=(bot_user.telegram_workspace_id if bot_user else None),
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
                user_id=usso_uid,
            )
    return True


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
        f"ثبت درخواست تأیید نشد؛ برای جلوگیری از هزینهٔ تکراری در حال پیگیری است. "
        f"گزارش: {case['case_id']}",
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
