"""URL message handling through metered AI Toolkit tasks."""

from __future__ import annotations

import logging

from apps.ai.clients import (
    InsufficientCreditsError,
    OpenRouterCreditsExhaustedError,
)
from apps.bots.common import context, media_flow
from apps.bots.common.caption_classify import classify_attachment_caption
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.events import MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext, sent_message_id
from apps.bots.common.link_router import (
    LinkKind,
    classify_url,
    classify_urls_in_text,
    aparat_video_id,
    is_castbox_url,
    social_platform_for_url,
)
from utils.i18n import text

logger = logging.getLogger(__name__)


async def _reply_webpage_completion(
    *,
    event: MessageEvent,
    ctx: BotRuntimeContext,
    combined: str,
    user_text: str,
    user_id: str,
    locale: str,
    edit_message_id: int | str | None,
    workspace_id: str | None = None,
) -> None:
    """Complete against fetched page text, or deliver Markdown when no prompt."""
    if user_text:
        try:
            response = await context.extracted_content_completion(
                combined,
                user_text,
                sender_id=event.sender.id if event.sender else None,
                user_id=user_id,
                workspace_id=workspace_id or user_id,
                audit_source="webpage_prompt",
                ask_free=True,
                locale=locale,
            )
        except (InsufficientCreditsError, OpenRouterCreditsExhaustedError) as exc:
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
            content_type="url",
            user_id=user_id,
            workspace_id=workspace_id,
            locale=locale,
            include_actions=False,
            processing_message_id=edit_message_id,
        )
        if not delivery:
            return
        await context.store_artifact_message(
            platform=event.platform,
            platform_chat_id=str(event.chat_id),
            platform_message_id=str(delivery.message_id),
            reply_to_platform_message_id=str(event.message_id),
            user_id=user_id,
            workspace_id=workspace_id,
            source_type="url",
            artifact_content=combined,
            message_content=response,
            base_name=delivery.base_name,
        )
        return

    delivery = await deliver_md_result(
        ctx.renderer,
        chat_id=event.chat_id,
        message_id=edit_message_id if edit_message_id is not None else event.message_id,
        result=combined,
        content_type="url",
        user_id=user_id,
        workspace_id=workspace_id,
        locale=locale,
    )
    if delivery:
        await context.store_artifact_message(
            platform=event.platform,
            platform_chat_id=str(event.chat_id),
            platform_message_id=str(delivery.message_id),
            reply_to_platform_message_id=str(event.message_id),
            user_id=user_id,
            workspace_id=workspace_id,
            source_type="url",
            artifact_content=combined,
            base_name=delivery.base_name,
        )


async def _handle_webpage_only(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    webpage_urls: list[str],
    user_text: str,
    user_id: str,
    locale: str,
    workspace_id: str | None = None,
) -> None:
    """Sync-fetch webpages and reply (edit the reading placeholder)."""
    reading_msg = await ctx.renderer.send_text(
        event.chat_id,
        text("messages.reading_link", locale=locale),
        reply_to=event.message_id,
    )
    contents = await media_flow.fetch_webpages_parallel(webpage_urls)
    combined = "\n\n".join(contents)
    msg_id = sent_message_id(reading_msg, event.message_id)
    await _reply_webpage_completion(
        event=event,
        ctx=ctx,
        combined=combined,
        user_text=user_text,
        user_id=user_id,
        locale=locale,
        edit_message_id=msg_id,
        workspace_id=workspace_id,
    )


async def _submit_async_urls(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    async_urls: list[str],
    user_prompt: str | None,
    caption_metadata: str | None,
    user_id: str,
    locale: str,
    workspace_id: str | None = None,
) -> None:
    """Enqueue file/YouTube toolkit tasks for each async URL."""
    for url in async_urls:
        # Completed Toolkit tasks, 2026-12-18: YouTube p90 19.7s (64), X median 57s (49).
        source = "youtube" if classify_url(url) == LinkKind.youtube else social_platform_for_url(url)
        if aparat_video_id(url):
            source = "aparat"
        notice, err_key = {
            "youtube": ("messages.wait_youtube", "messages.youtube_link_error"),
            "x": ("messages.wait_x", "messages.x_video_link_error"),
            "instagram": ("messages.wait_instagram", "messages.instagram_link_error"),
            "aparat": ("messages.wait_aparat", "messages.aparat_link_error"),
        }.get(source, ("messages.processing", "messages.file_processing_error"))
        processing_msg = await ctx.renderer.send_text(
            event.chat_id,
            text(notice, locale=locale),
            reply_to=event.message_id,
        )
        task_uid = await media_flow.submit_url(
            event=event,
            bot_name=ctx.bot_name,
            url=url,
            response_message_id=sent_message_id(processing_msg, event.message_id),
            user_id=user_id,
            locale=locale,
            user_prompt=user_prompt,
            caption_metadata=caption_metadata,
            workspace_id=workspace_id,
        )
        if task_uid:
            continue
        await ctx.renderer.edit_message(
            event.chat_id,
            sent_message_id(processing_msg, event.message_id),
            text(err_key, locale=locale),
        )


async def handle_urls_message(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    text_value: str,
    user_id: str,
    locale: str,
    workspace_id: str | None = None,
) -> None:
    """
    Route links in a message.

    Pure webpage URLs → sync Jina fetch + chat completion (canonical path).
    File/YouTube/Google Drive URLs → async toolkit tasks (webhook/poller).
    Mixed messages process async URLs first, then webpage chat if any.
    """
    classified = classify_urls_in_text(text_value)
    unsupported = [url for url, kind in classified if kind == "unsupported"]
    if unsupported:
        await ctx.renderer.send_text(
            event.chat_id,
            "این نوع پیوند پشتیبانی نمی‌شود. پیوند عمومیِ یک پست یا خود فایل را بفرست."
            if locale == "fa"
            else (
                "This link type is not supported. "
                "Send a public post URL or the file itself."
            ),
            reply_to=event.message_id,
        )
        classified = [(url, kind) for url, kind in classified if kind != "unsupported"]
        if not classified:
            return
    async_urls = [url for url, _kind in classified]

    user_text = text_value
    for url, _ in classified:
        user_text = user_text.replace(url, "").strip()

    classification = await classify_attachment_caption(
        user_text,
        user_id=user_id,
        workspace_id=workspace_id,
    )
    user_prompt = (
        classification.caption if classification.kind == "instruction" else None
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
                user_id=user_id,
                content_type="url",
                workspace_id=workspace_id,
                meta_data={
                    "caption_kind": classification.kind,
                    "urls": async_urls,
                },
            )
        except Exception:
            # URL extraction should continue even when the audit trail is unavailable.
            logger.exception("Failed to store URL caption trail")

    remaining_urls = []
    for url in async_urls:
        if is_castbox_url(url) or aparat_video_id(url):
            # Earlier replies for these links were summaries of the page text.
            remaining_urls.append(url)
            continue
        try:
            cached = await context.get_cached_link_content(
                event.platform,
                event.chat_id,
                url,
                chat_type=event.chat_type,
                user_id=user_id,
                workspace_id=workspace_id,
            )
        except Exception:
            logger.exception("Failed to look up prior link content")
            cached = None
        if cached:
            await _reply_webpage_completion(
                event=event,
                ctx=ctx,
                combined=cached,
                user_text=user_prompt or "",
                user_id=user_id,
                locale=locale,
                edit_message_id=event.message_id,
                workspace_id=workspace_id,
            )
        else:
            remaining_urls.append(url)

    if remaining_urls:
        await _submit_async_urls(
            event,
            ctx,
            remaining_urls,
            user_prompt,
            caption_metadata,
            user_id,
            locale,
            workspace_id,
        )
