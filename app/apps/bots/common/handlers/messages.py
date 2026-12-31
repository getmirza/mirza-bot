"""Inbound text / file / URL message orchestration."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace

from apps.ai.clients import (
    InsufficientCreditsError,
    OpenRouterCreditsExhaustedError,
)
from apps.bots.common import context, outreach, referrals, support, team_invites
from apps.bots.common import keyboards as kb
from apps.bots.common.auth_gate import VerifiedUserStatus, resolve_verified_user
from apps.bots.common.caption_classify import (
    CaptionClassification,
    classify_attachment_caption,
    is_long_caption,
    is_transcription_request,
)
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.document_parsers import SUPPORTED_EXTENSIONS
from apps.bots.common.events import FileRef, MessageEvent, media_source_message_id
from apps.bots.common.feedback import is_feedback_text
from apps.bots.common.files import handle_file_event
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    _reject_bot_sender,
    bot_return_url,
    event_user_id,
    is_command,
    onboard_or_prompt,
    require_verified_user,
    sent_message_id,
    strip_bot_mention,
)
from apps.bots.common.handlers.menu import (
    handle_menu_action,
    resolve_locale,
    send_main_menu,
    send_pricing,
)
from apps.bots.common.menu import resolve_menu_action
from apps.bots.common.models import BotUser
from apps.bots.common.onboarding import (
    allows_contactless_signup,
    is_typed_phone_rejection,
    typed_phone_rejection_message,
)
from apps.bots.common.pricing import (
    credit_short_text,
    processing_estimate_line,
    processing_eta_line,
)
from apps.bots.common.typing_keepalive import keep_typing
from apps.bots.common.urls import handle_urls_message
from server.config import Settings
from utils.clients.finance import ShopClient
from utils.i18n import text
from utils.texttools import contains_valid_urls
from utils.version import app_version

logger = logging.getLogger(__name__)


def _attach_insight_identity(
    event: MessageEvent,
    *,
    bot_user: BotUser,
    usso_uid: str,
    workspace_id: str | None,
) -> None:
    """Attach the readable identity snapshot used by the internal event stream."""
    workspace_name = (bot_user.known_workspaces or {}).get(workspace_id or "")
    if not workspace_name and workspace_id in {None, usso_uid}:
        workspace_name = "شخصی"
    event.metadata.update({
        "insight_phone_number": bot_user.phone_number,
        "insight_telegram_user_id": (
            str(event.sender.id)
            if event.platform == "telegram" and event.sender is not None
            else None
        ),
        "insight_workspace_name": workspace_name,
    })


async def _accept_invite_and_notify(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    invite_token: str,
    usso_uid: str,
    bot_user: BotUser,
    *,
    announce: bool = True,
) -> str | None:
    """
    Redeem a team-invite token and tell the user the outcome.

    Returns the team name on success. With ``announce=False`` the caller
    announces the success itself; a failure is always reported here.
    """
    success, name_or_error, _workspace_id = await team_invites.accept_invite(
        token=invite_token, invitee_usso_uid=usso_uid, bot_user=bot_user
    )
    if success:
        if announce:
            await ctx.renderer.send_text(
                event.chat_id,
                text(
                    "messages.team_invite_accepted", locale=locale, name=name_or_error
                ),
            )
        return name_or_error
    else:
        await ctx.renderer.send_text(
            event.chat_id,
            text(f"messages.{name_or_error}", locale=locale),
        )
        return None


async def _redeem_gift_and_notify(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    gift_code: str,
    usso_uid: str,
    workspace_id: str | None = None,
) -> str | None:
    """
    Redeem a gift code and tell the user a failed outcome.

    When the gift was granted, returns the new balance line and sends nothing:
    the caller sends it under its welcome message.
    """
    try:
        result = await ShopClient.redeem_gift_code(
            gift_code, usso_uid, workspace_id=workspace_id
        )
    except Exception:
        logger.exception("Failed to redeem gift code for %s", usso_uid)
        message_key = "messages.gift_redeem_error"
    else:
        status = result.get("status")
        message_key = {
            "rewarded": "messages.gift_redeemed",
            "already_redeemed": "messages.gift_already_redeemed",
            "invalid_code": "messages.gift_invalid_code",
            "code_exhausted": "messages.gift_code_exhausted",
        }.get(status if isinstance(status, str) else "", "messages.gift_redeem_error")
    if message_key == "messages.gift_redeemed":
        from apps.bots.common.billing import fetch_balance

        return await fetch_balance(usso_uid, locale=locale, workspace_id=workspace_id)
    await ctx.renderer.send_text(
        event.chat_id,
        text(message_key, locale=locale),
        reply_to=event.message_id,
    )
    return None


async def _handle_start_command(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    text_value: str,
    locale: str,
) -> None:
    """Resolve the user, optionally redeem an invite token, show the menu."""
    await outreach.note_start(event, ctx.bot_name)
    invite_token = team_invites.parse_start_payload(text_value)
    referral_code = referrals.parse_start_payload(text_value)
    gift_code = referrals.parse_gift_payload(text_value)
    status, verified = await resolve_verified_user(event)
    if status == VerifiedUserStatus.needs_contact:
        messenger_id = event_user_id(event)
        if invite_token and messenger_id:
            await team_invites.stash_pending_invite(
                event.platform, messenger_id, invite_token
            )
        if referral_code and messenger_id:
            await referrals.stash_pending_referral(
                event.platform, messenger_id, referral_code
            )
        if gift_code and messenger_id:
            await referrals.stash_pending_gift(event.platform, messenger_id, gift_code)
        await onboard_or_prompt(ctx, event, locale)
        return
    if status == VerifiedUserStatus.no_platform_user:
        await ctx.renderer.send_text(
            event.chat_id, text("messages.no_user", locale=locale)
        )
        return
    if invite_token and verified is not None:
        await _accept_invite_and_notify(
            event, ctx, locale, invite_token, verified.usso_uid, verified.bot_user
        )
    balance_line = None
    if gift_code and verified is not None:
        balance_line = await _redeem_gift_and_notify(
            event,
            ctx,
            locale,
            gift_code,
            verified.usso_uid,
            getattr(verified.bot_user, "telegram_workspace_id", None),
        )
    await send_main_menu(
        ctx,
        event.chat_id,
        locale,
        reply_to=event.message_id,
        message_key=(
            "messages.start" if balance_line is None else "messages.gift_received"
        ),
        extra=balance_line or "",
    )
    from apps.bots.common import trial

    if trial.is_start_payload(text_value):
        await trial.send_offer(ctx, event.chat_id, locale)


async def _handle_gift_command(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    text_value: str,
    locale: str,
) -> None:
    """Mint a gift-code deep link for the configured platform admin."""
    admin_id: int | str | None = (
        Settings.bale_admin_chat_id
        if event.platform == "bale"
        else Settings.admin_chat_id
    )
    if not admin_id:
        return
    if isinstance(admin_id, str) and admin_id.isdecimal():
        admin_id = int(admin_id)
    if str(admin_id) != str(event.chat_id):
        return

    parts = text_value.strip().split()
    if len(parts) < 2:
        # No value after /gift: assume a single-use gift, not a usage error.
        max_uses = 1
    else:
        try:
            max_uses = int(parts[1])
        except ValueError:
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.gift_usage", locale=locale),
                reply_to=event.message_id,
            )
            return

    try:
        result = await ShopClient.create_gift_code(max_uses)
    except Exception:
        logger.exception("Failed to create gift code")
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.gift_create_error", locale=locale),
            reply_to=event.message_id,
        )
        return

    code = result.get("code")
    if not code:
        logger.warning("Shop response did not contain a gift code")
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.gift_create_error", locale=locale),
            reply_to=event.message_id,
        )
        return

    link = f"{bot_return_url(ctx)}?start=gift_{code}"
    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.gift_created", locale=locale, link=link),
        reply_to=event.message_id,
    )


async def _handle_slash_commands(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    text_value: str,
    locale: str,
) -> bool:
    """Handle built-in slash commands. Return True if consumed."""
    if admin_command := _admin_task_command(text_value):
        return await admin_command(event, ctx, text_value)
    if is_command(text_value, "/start"):
        await _handle_start_command(event, ctx, text_value, locale)
        return True
    if is_command(text_value, "/gift"):
        await _handle_gift_command(event, ctx, text_value, locale)
        return True
    if is_command(text_value, "/help"):
        await _send_help(event, ctx, locale)
        return True
    if is_command(text_value, "/pricing"):
        await send_pricing(event, ctx, locale)
        return True
    if is_command(text_value, "/settings"):
        await _send_settings(event, ctx, locale)
        return True
    if is_command(text_value, "/info"):
        await _send_info(event, ctx, locale)
        return True
    if is_command(text_value, "/version"):
        await _send_version(event, ctx, locale)
        return True
    if is_command(text_value, "/models"):
        # The model picker is gone; old habits land on settings.
        await _send_settings(event, ctx, locale)
        return True
    return False


def _admin_task_command(
    text_value: str,
) -> Callable[[MessageEvent, BotRuntimeContext, str], Awaitable[bool]] | None:
    """Return the handler of an admin task command (/replay, /track), if any."""
    if is_command(text_value, "/replay"):
        return _handle_replay_command
    if is_command(text_value, "/track"):
        return _handle_track_command
    return None


async def _handle_replay_command(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str
) -> bool:
    """Dispatch a replay command when the task UID is valid."""
    from apps.ai.replay import handle_replay_command

    return await handle_replay_command(event, ctx, text_value)


async def _handle_track_command(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str
) -> bool:
    """Open a task file for the admin (``/track <code>``)."""
    from apps.ai.task_case import handle_track_command

    return await handle_track_command(event, ctx, text_value)


async def _send_help(event: MessageEvent, ctx: BotRuntimeContext, locale: str) -> None:
    """Send the localized help text and main menu."""
    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.help", locale=locale),
        reply_to=event.message_id,
        reply_keyboard=kb.main_menu_keyboard(),
    )


async def _send_settings(
    event: MessageEvent, ctx: BotRuntimeContext, locale: str
) -> None:
    """Send the language settings prompt."""
    await ctx.renderer.send_inline_text(
        event.chat_id,
        text("messages.settings_prompt", locale=locale),
        kb.settings_language_keyboard(
            current_lang=locale, message_format=event.platform == "telegram"
        ),
        reply_to=event.message_id,
    )


async def _send_info(event: MessageEvent, ctx: BotRuntimeContext, locale: str) -> None:
    """Send product info and the main menu keyboard."""
    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.info", locale=locale, version=app_version()),
        reply_to=event.message_id,
        reply_keyboard=kb.main_menu_keyboard(),
    )


async def _send_version(
    event: MessageEvent, ctx: BotRuntimeContext, locale: str
) -> None:
    """Send the currently installed bot version."""
    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.version", locale=locale, version=app_version()),
        reply_to=event.message_id,
    )


async def _processing_text(event: MessageEvent, locale: str) -> tuple[str, str | None]:
    """Acknowledge text, with duration, coin estimate and time estimate when known."""
    lines = [
        "دارم فایلت رو دریافت می‌کنم."
        if locale == "fa"
        else "Request received; receiving the file."
    ]
    estimate = processing_estimate_line(event.file, locale)
    if estimate:
        lines.append(estimate)
    eta = await processing_eta_line(event.file, locale)
    if eta:
        lines.append(eta)
    return "\n".join(lines), eta


async def _acknowledge_file(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    extension: str,
    *,
    user_id: str,
    workspace_id: str | None,
) -> tuple[int | str, str | None]:
    """
    Send the initial async-media message and return its fixed ETA line.

    A user without enough credit reads that first, not "I am working on it";
    the free-model question then replaces the message.
    """
    from apps.bots.runtime.inbox import progress_text

    if extension in SUPPORTED_EXTENSIONS:
        return event.message_id, None
    if hasattr(ctx.renderer, "send_upload_action"):
        await ctx.renderer.send_upload_action(event.chat_id)
    short = await credit_short_text(
        event, user_id=user_id, workspace_id=workspace_id, locale=locale
    )
    if short:
        event.metadata["credit_short"] = short
        body, eta_line = short, None
    else:
        body, eta_line = await _processing_text(event, locale)
    with progress_text():
        sent = await ctx.renderer.send_text(
            event.chat_id, body, reply_to=event.message_id
        )
    return sent_message_id(sent, event.message_id), eta_line


async def _handle_inbound_file(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    *,
    usso_uid: str,
    locale: str,
    text_value: str,
    workspace_id: str | None = None,
    prompt_context: str | None = None,
) -> None:
    """
    Process an attached file (text extract or async OCR/transcribe).

    ``prompt_context`` is earlier reply-chain text; it is prepended to a
    question so the answer can use the conversation, not only the file.
    """
    if event.file is None:
        return
    file_name = event.file.file_name or "file.bin"
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""

    # Acknowledge immediately for async media so a stuck Telegram download
    # never looks like a silent hang (poller progress only starts after submit).
    response_id, eta_line = await _acknowledge_file(
        event, ctx, locale, ext, user_id=usso_uid, workspace_id=workspace_id
    )

    try:
        classification = await _classify_caption(
            event, text_value, ctx, user_id=usso_uid, workspace_id=workspace_id
        )
        user_prompt = _with_chain_context(
            classification.caption if classification.kind == "instruction" else None,
            prompt_context,
        )
        caption_metadata = (
            classification.caption
            if classification.kind == "metadata" and classification.caption
            else None
        )
        if classification.caption:
            try:
                await context.store_message(
                    platform=event.platform,
                    platform_chat_id=str(event.chat_id),
                    platform_message_id=str(event.message_id),
                    role="user",
                    content=classification.caption,
                    user_id=usso_uid,
                    reply_to_platform_message_id=(
                        str(event.reply_to.message_id) if event.reply_to else None
                    ),
                    content_type=event.content_type or "document",
                    workspace_id=workspace_id,
                    meta_data={
                        "caption_kind": classification.kind,
                        "file_name": file_name,
                        "platform_file_id": event.file.file_id,
                        "media_message_id": media_source_message_id(event),
                    },
                )
            except Exception:
                logger.exception("Failed to store attachment caption trail")

        await handle_file_event(
            event=event,
            ctx=ctx,
            user_id=usso_uid,
            locale=locale,
            response_message_id=response_id,
            user_prompt=user_prompt,
            caption_metadata=caption_metadata,
            workspace_id=workspace_id,
            eta_line=eta_line,
        )
    except TimeoutError:
        logger.warning(
            "Timed out receiving attached file for message %s",
            event.message_id,
        )
        if response_id != event.message_id:
            await ctx.renderer.edit_message(
                event.chat_id,
                response_id,
                text("messages.receiving_file_timeout", locale=locale),
            )
        else:
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.receiving_file_timeout", locale=locale),
                reply_to=event.message_id,
            )
    except Exception as exc:
        logger.exception("File processing failed")
        from apps.ai.insights import emit_job_event

        if usso_uid:
            await emit_job_event(
                "job_failed",
                job_id=f"inbound-file-{event.message_id}",
                user_id=str(usso_uid),
                workspace_id=str(workspace_id or "") or None,
                source_type=str(event.content_type or "file"),
                channel=str(event.platform or "telegram"),
                attributes={"error": str(exc)[:200]},
            )
        if response_id != event.message_id:
            await ctx.renderer.edit_message(
                event.chat_id,
                response_id,
                text("messages.file_processing_error", locale=locale),
            )
        else:
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.file_processing_error", locale=locale),
                reply_to=event.message_id,
            )


def _with_chain_context(prompt: str | None, chain_context: str | None) -> str | None:
    """Prefix a question with earlier reply-chain text when both exist."""
    if not (prompt and chain_context):
        return prompt
    return f"[گفتگوی قبلی]\n{chain_context}\n\n{prompt}"


def _attachment_caption(text_value: str, ctx: BotRuntimeContext) -> str:
    """Caption without the bot mention; plain "write it" requests become empty."""
    caption = strip_bot_mention(text_value, ctx.bot_username)
    return "" if is_transcription_request(caption) else caption


async def _classify_caption(
    event: MessageEvent,
    text_value: str,
    ctx: BotRuntimeContext,
    *,
    user_id: str | None,
    workspace_id: str | None,
) -> CaptionClassification:
    """
    Decide whether a file's caption is a request or just describes the file.

    A forwarded post keeps its author's caption (a channel title, a handle),
    so it is never the user's request (incident 2026-11-04).
    """
    caption = _attachment_caption(text_value, ctx)
    if event.metadata.get("forwarded") and caption.strip():
        return CaptionClassification(
            kind="metadata", caption=caption.strip(), source="forwarded"
        )
    # Only for a file sent in this very message: a long typed reply to an earlier
    # file (or a long question beside a link) is still a question to answer.
    own_file = event.file is not None and media_source_message_id(event) == str(
        event.message_id
    )
    if own_file and is_long_caption(caption):
        return CaptionClassification(
            kind="metadata", caption=caption.strip(), source="long"
        )
    return await classify_attachment_caption(
        caption, user_id=user_id, workspace_id=workspace_id
    )


async def _answer_from_cached_transcript(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    *,
    usso_uid: str,
    locale: str,
    text_value: str,
    workspace_id: str | None = None,
) -> bool:
    """
    Reuse extracted content for a repeated attachment or replied-to file.

    Returns False when the voice was never transcribed, so the caller
    transcribes it (Case B/C). Reuse avoids a second paid transcription.
    """
    media_id = media_source_message_id(event)
    if (
        event.file is None
        or not event.file.file_id
    ):
        return False
    transcript = await context.get_cached_transcript(
        event.platform,
        event.chat_id,
        str(media_id),
        chat_type=event.chat_type,
        user_id=usso_uid,
        workspace_id=workspace_id,
        platform_file_id=event.file.file_id,
    )
    if not transcript:
        return False

    classification = await _classify_caption(
        event, text_value, ctx, user_id=usso_uid, workspace_id=workspace_id
    )
    prompt = classification.caption if classification.kind == "instruction" else None
    result = transcript
    if prompt:
        try:
            result = await context.extracted_content_completion(
                transcript,
                prompt,
                sender_id=event.sender.id if event.sender else None,
                user_id=usso_uid,
                workspace_id=workspace_id or usso_uid,
                audit_source="cached_transcript_prompt",
                ask_free=True,
                locale=locale,
            )
        except (InsufficientCreditsError, OpenRouterCreditsExhaustedError) as exc:
            result = await context.message_for_credit_failure(
                exc, renderer=ctx.renderer, chat_id=event.chat_id, locale=locale
            )

    delivery = await deliver_md_result(
        ctx.renderer,
        chat_id=event.chat_id,
        message_id=event.message_id,
        result=result,
        content_type=event.content_type,
        user_id=usso_uid,
        workspace_id=workspace_id,
        locale=locale,
        include_actions=True,
    )
    if delivery and delivery.message_id:
        await context.store_artifact_message(
            platform=event.platform,
            platform_chat_id=str(event.chat_id),
            platform_message_id=str(delivery.message_id),
            reply_to_platform_message_id=str(event.message_id),
            user_id=usso_uid,
            workspace_id=workspace_id,
            source_type=event.content_type,
            artifact_content=transcript,
            message_content=result if prompt else "",
            base_name=delivery.base_name,
            meta_data={
                "media_message_id": str(media_id),
                "user_prompt": prompt,
                "transcript_reused": True,
            },
        )
        from apps.bots.agent import waiting

        await waiting.run_for_event(
            event,
            ctx,
            delivery.message_id,
            user_id=usso_uid,
            workspace_id=workspace_id,
            locale=locale,
            captioned=bool(prompt),
        )
    return True


async def _handle_attachment(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    *,
    usso_uid: str,
    locale: str,
    text_value: str,
    workspace_id: str | None,
) -> None:
    """Reuse a cached transcript when possible, else process the file."""
    if await _answer_from_cached_transcript(
        event,
        ctx,
        usso_uid=usso_uid,
        locale=locale,
        text_value=text_value,
        workspace_id=workspace_id,
    ):
        return
    await _handle_inbound_file(
        event,
        ctx,
        usso_uid=usso_uid,
        locale=locale,
        text_value=text_value,
        workspace_id=workspace_id,
    )


async def _transcribe_chain_media(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    media: context.ChainMedia,
    *,
    chain: context.ReplyChain,
    usso_uid: str,
    locale: str,
    question: str,
    workspace_id: str | None,
) -> None:
    """
    Transcribe an earlier voice in the thread, then answer (spec Case B).

    The voice is not the replied message, so it is downloaded by file id.
    """
    media_event = replace(
        event,
        content_type=media.content_type,
        file=FileRef(
            file_id=media.file_id,
            file_name=media.file_name,
            metadata={
                "content_type": media.content_type,
                "source_message_id": media.message_id,
                "download_by_file_id": True,
            },
        ),
    )
    earlier = "\n".join(m["content"] for m in chain.messages[:-1])
    await _handle_inbound_file(
        media_event,
        ctx,
        usso_uid=usso_uid,
        locale=locale,
        text_value=question,
        workspace_id=workspace_id,
        prompt_context=earlier or None,
    )


# Dashes, tatweel, underscores, equals, stars and box lines; at least three.
_SEPARATOR = re.compile("[-\\s\u2010-\u2015\u2212\u0640_=*~\u2500\u2501\u2550]{3,}")


async def _handle_chat_text(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    *,
    usso_uid: str,
    locale: str,
    text_value: str,
    workspace_id: str | None = None,
    bot_user: BotUser | None = None,
) -> None:
    """
    Store user text, complete via AI, and store the assistant reply.

    Long pasted content (e.g. a Twitter thread copy-paste) is stored as an
    artifact with action buttons so the user can summarize without relying
    on free-form chat.
    """
    cleaned = strip_bot_mention(text_value, ctx.bot_username)
    if _SEPARATOR.fullmatch(cleaned):
        # A line drawn between two groups of forwarded messages asks nothing;
        # answering it was a paid guess about some older file.
        logger.info("bot.separator_ignored platform=%s", event.platform)
        return
    await context.store_message(
        platform=event.platform,
        platform_chat_id=str(event.chat_id),
        platform_message_id=str(event.message_id),
        role="user",
        content=cleaned,
        user_id=usso_uid,
        reply_to_platform_message_id=(
            str(event.reply_to.message_id) if event.reply_to else None
        ),
    )

    if is_feedback_text(cleaned):
        await _acknowledge_feedback(event, ctx, cleaned, locale, user_id=usso_uid)
        return

    from apps.bots.agent import core as agent_core
    from apps.bots.agent import waiting

    beside_a_file = agent_core.enabled_for(usso_uid) and await waiting.concerns(
        event, ctx.bot_name, usso_uid, cleaned
    )
    if not beside_a_file and await agent_core.try_handle(
        event,
        ctx,
        sentence=cleaned,
        usso_uid=usso_uid,
        bot_user=bot_user,
        workspace_id=workspace_id,
        locale=locale,
    ):
        return

    if _is_long_paste_for_actions(cleaned):
        delivery = await deliver_md_result(
            ctx.renderer,
            chat_id=event.chat_id,
            message_id=event.message_id,
            result=cleaned,
            content_type="text",
            user_id=usso_uid,
            workspace_id=workspace_id,
            locale=locale,
            include_actions=True,
        )
        if delivery and delivery.message_id:
            await context.store_artifact_message(
                platform=event.platform,
                platform_chat_id=str(event.chat_id),
                platform_message_id=str(delivery.message_id),
                reply_to_platform_message_id=str(event.message_id),
                user_id=usso_uid,
                workspace_id=workspace_id,
                source_type="text",
                artifact_content=cleaned,
                base_name=delivery.base_name,
            )
            try:
                await ctx.renderer.send_text(
                    event.chat_id,
                    text("messages.long_text_actions_hint", locale=locale),
                    reply_to=delivery.message_id,
                )
            except Exception:
                logger.debug(
                    "long-text actions hint failed chat=%s",
                    event.chat_id,
                    exc_info=True,
                )
        return

    from apps.bots.agent import runner as agent_runner

    if await agent_runner.try_handle(
        event,
        ctx,
        sentence=cleaned,
        usso_uid=usso_uid,
        bot_user=bot_user,
        workspace_id=workspace_id,
        locale=locale,
    ):
        return

    # Not an order for the file after all: a question like any other.
    if beside_a_file and await agent_core.try_handle(
        event,
        ctx,
        sentence=cleaned,
        usso_uid=usso_uid,
        bot_user=bot_user,
        workspace_id=workspace_id,
        locale=locale,
    ):
        return

    # Only group threads pass a prebuilt chain; private chats keep the
    # completion's own reply-chain lookup.
    prebuilt: dict[str, list[dict[str, str]]] = {}
    if event.chat_type in context.GROUP_CHAT_TYPES and event.reply_to:
        chain = await context.resolve_reply_chain(
            event,
            cleaned,
            ctx.renderer,
            user_id=usso_uid,
            workspace_id=workspace_id or usso_uid,
        )
        if chain.untranscribed:
            await _transcribe_chain_media(
                event,
                ctx,
                chain.untranscribed[0],
                chain=chain,
                usso_uid=usso_uid,
                locale=locale,
                question=cleaned,
                workspace_id=workspace_id,
            )
            return
        prebuilt["messages"] = chain.messages
    elif summary := await context.recent_summary(
        event, cleaned, ctx.bot_name, usso_uid, workspace_id or usso_uid
    ):
        prebuilt["messages"] = [
            {"role": "assistant", "content": summary},
            {"role": "user", "content": cleaned},
        ]
    elif not event.reply_to and (
        note := await context.recent_activity_note(event, usso_uid)
    ):
        prebuilt["messages"] = [
            {"role": "system", "content": note},
            {"role": "user", "content": cleaned},
        ]

    try:
        response = await context.chat_completion(
            event,
            cleaned,
            locale=locale,
            renderer=ctx.renderer,
            usso_uid=usso_uid,
            workspace_id=workspace_id,
            **prebuilt,
        )
    except (InsufficientCreditsError, OpenRouterCreditsExhaustedError) as exc:
        response = await context.message_for_credit_failure(
            exc,
            renderer=ctx.renderer,
            chat_id=event.chat_id,
            locale=locale,
        )

    if not (response or "").strip():
        logger.warning(
            "Empty chat response from model for chat_id=%s, fallback to fallback text",
            event.chat_id,
        )
        response = context.failure_reply(
            text("messages.ai_error", locale=locale), "empty_reply"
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
    sent_id = delivery.message_id or event.message_id
    if str(sent_id) == str(event.message_id):
        logger.warning(
            "Assistant message id matched inbound id; skipping assistant store"
        )
        return
    await context.store_message(
        platform=event.platform,
        platform_chat_id=str(event.chat_id),
        platform_message_id=str(sent_id),
        role="assistant",
        content=response,
        user_id=usso_uid,
        reply_to_platform_message_id=str(event.message_id),
    )


async def _acknowledge_feedback(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    cleaned: str,
    locale: str,
    *,
    user_id: str = "",
) -> None:
    """
    Route a feedback-keyword message into the user's support case.

    Same path as the «💬 پشتیبانی» button: case number, forward to the admin
    chat, confirmation, and the owner's reply comes back here.
    """
    linked = None
    if event.reply_to:
        try:
            linked = await context.get_artifact_by_platform_message(
                event.platform,
                str(event.chat_id),
                str(event.reply_to.message_id),
                user_id=user_id,
                workspace_id=None,
            )
        except Exception:
            logger.debug("feedback: artifact lookup failed", exc_info=True)
    await support.submit(
        event,
        ctx,
        locale,
        text_value=cleaned,
        user_id=user_id,
        task_uid=(linked.meta_data or {}).get("task_uid") if linked else None,
    )


# An order written on its own line above or below a pasted text.
_LANGUAGE = (
    r"(?:زبان\s+)?(?:فارسی|انگلیسی|انگیسی|عربی|ترکی|آلمانی|فرانسوی|فرانسه|روسی|کردی)"
)
_ORDER_LINE_RE = re.compile(
    r"^(?:(?:لطفا|لطفاً|please)\s+)?(?:(?:این|متن|اینو)\s+){0,2}(?:(?:رو|را)\s+)?"
    r"(?:"
    rf"(?:(?:به|ب)\s+{_LANGUAGE}\s*)?ترجمه(?:\s*اش|ش)?\s+(?:کن\w*|بشه|شود)"
    rf"(?:\s+(?:به|ب)\s+{_LANGUAGE})?"
    rf"|ترجمه\s+(?:(?:به|ب)\s+)?{_LANGUAGE}|(?:به|ب)\s+{_LANGUAGE}\s+ترجمه"
    rf"|(?:به|ب)\s+{_LANGUAGE}(?:\s+(?:کن\w*|بنویس\w*|برگردون))?"
    r"|خلاصه(?:\s*اش|ش)?\s+(?:کن\w*|بنویس\w*|بده)"
    r"|(?:ترجم|ترجمه|ترجمة|ترجمي)\s+(?:لل|إلى |الى )\w+(?:\s+\w+)?"
    r"|(?:translate|summari[sz]e)(?:\s+(?:this|it|the text))?(?:\s+(?:in)?to\s+\w+)?"
    r")(?:\s+(?:لطفا|لطفاً|please))?\s*[.!؟?]*$",
    re.IGNORECASE,
)
_ORDER_LINE_MAX_CHARS = 60


def _carries_an_order(text_value: str) -> bool:
    """Return whether the first or last line says what to do with the rest."""
    lines = [ln.strip() for ln in text_value.splitlines() if ln.strip()]
    if len(lines) < 2:
        return False
    # A bare «ترجمه» under the text is an order; above it, a title.
    return lines[-1].rstrip(" .!") == "ترجمه" or any(
        len(line) <= _ORDER_LINE_MAX_CHARS
        and _ORDER_LINE_RE.search(line.replace("\u200c", " "))
        for line in (lines[0], lines[-1])
    )


def _is_long_paste_for_actions(cleaned: str) -> bool:
    """Heuristic: long paste / thread dump should get summarize buttons."""
    text_value = (cleaned or "").strip()
    if _carries_an_order(text_value):
        return False
    if len(text_value) >= 500:
        return True
    lines = [ln for ln in text_value.splitlines() if ln.strip()]
    return len(text_value) >= 180 and len(lines) >= 6


def _is_own_sticker(event: MessageEvent) -> bool:
    """True for a sticker the user sent; a sticker borrowed by a reply is not."""
    return (
        event.content_type == "sticker"
        and event.file is not None
        and "source_message_id" not in event.file.metadata
    )


async def handle_message_event(event: MessageEvent, ctx: BotRuntimeContext) -> None:
    """Route one message with task-local topic context."""
    from apps.bots.common.conversation import topic_scope

    with topic_scope(event.chat_id, event.metadata.get("message_thread_id")):
        await _handle_message_event(event, ctx)


async def _handle_message_event(
    event: MessageEvent,
    ctx: BotRuntimeContext,
) -> None:
    """Handle a normalized inbound user message."""
    from apps.bots.common.message_log import log_inbound

    if await _reject_bot_sender(event, ctx, await resolve_locale(event)):
        return
    await log_inbound(event, bot_name=ctx.bot_name)
    if _is_own_sticker(event):
        return
    text_value = (event.text or event.caption or "").strip()
    locale = await resolve_locale(event)
    # Support channel first: the owner's replies in the admin chat, the
    # «💬 پشتیبانی» button and a pending support message (any user, even one
    # who has not shared a phone number yet).
    if await support.handle_message(event, ctx, text_value, locale):
        return
    from apps.bots.common import account_link

    if await account_link.handle_message(event, ctx, locale):
        return
    if await _handle_early_message(event, ctx, text_value, locale):
        return
    if not context.should_respond_in_group(
        event, ctx.bot_username or "", ctx.bot_user_id
    ):
        return
    if not text_value and not event.file:
        return
    async with keep_typing(ctx.renderer, event.chat_id, bot_name=ctx.bot_name):
        await _handle_verified_message(event, ctx, text_value, locale)


async def _handle_early_message(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    text_value: str,
    locale: str,
) -> bool:
    """Handle automation and phone-rejection paths before normal routing."""
    from apps.bots.blog_automation import handle_message as handle_blog_message

    if await handle_blog_message(event, ctx):
        return True
    if allows_contactless_signup(event.platform) or not is_typed_phone_rejection(
        text_value
    ):
        return False
    rejection = typed_phone_rejection_message(locale)
    if event.chat_type == "private":
        await ctx.renderer.send_contact_request(
            event.chat_id, rejection, reply_to=event.message_id
        )
    else:
        await ctx.renderer.send_text(
            event.chat_id, rejection, reply_to=event.message_id
        )
    return True


async def _handle_verified_message(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    text_value: str,
    locale: str,
) -> None:
    """Apply commands and dispatch a verified user's message intent."""
    if await _handle_slash_commands(event, ctx, text_value, locale):
        return
    verified = await require_verified_user(event, ctx, locale)
    if not verified:
        return
    usso_uid, bot_user = verified
    workspace_id = getattr(bot_user, "telegram_workspace_id", None)
    _attach_insight_identity(
        event,
        bot_user=bot_user,
        usso_uid=usso_uid,
        workspace_id=workspace_id,
    )
    if await _route_verified_message(
        event,
        ctx,
        text_value,
        locale=locale,
        usso_uid=usso_uid,
        bot_user=bot_user,
        workspace_id=workspace_id,
    ):
        return


async def _route_verified_message(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    text_value: str,
    *,
    locale: str,
    usso_uid: str,
    bot_user: BotUser,
    workspace_id: str | None,
) -> bool:
    """Dispatch menu, file, URL, or chat requests in their original priority."""
    menu_action = resolve_menu_action(text_value)
    if menu_action and await handle_menu_action(
        menu_action, event, ctx, locale, usso_uid, bot_user
    ):
        return True
    # Pending consent is checked before classification, downloads or paid work.
    if event.chat_type == "private" and getattr(bot_user, "confirm_media", False) is True and (event.file or contains_valid_urls(text_value)):
        from apps.bots.common.processing_confirmation import ask

        await ask(event, ctx, text_value, usso_uid, workspace_id, locale)
        return True
    if event.file:
        await _handle_attachment(
            event,
            ctx,
            usso_uid=usso_uid,
            locale=locale,
            text_value=text_value,
            workspace_id=workspace_id,
        )
        return True
    if contains_valid_urls(text_value):
        await handle_urls_message(
            event, ctx, text_value, usso_uid, locale, workspace_id=workspace_id
        )
        return True
    if text_value:
        await _handle_chat_text(
            event,
            ctx,
            usso_uid=usso_uid,
            locale=locale,
            text_value=text_value,
            workspace_id=workspace_id,
            bot_user=bot_user,
        )
        return True
    return False
