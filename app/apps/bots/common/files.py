"""File attachment handling for bot messages."""

from __future__ import annotations

import logging

from apps.bots.common import context, media_flow
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.document_parsers import (
    SUPPORTED_EXTENSIONS,
    DocumentParseError,
    parse_document,
)
from apps.bots.common.events import MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.pricing import (
    document_estimate_line,
    processing_estimate_line,
    with_estimate,
)
from apps.bots.common.progress_heartbeat import await_with_status_heartbeat
from utils.i18n import text

logger = logging.getLogger(__name__)

# Programs, archives and disk images: nothing in them can be read as text or
# speech, so they are refused up front instead of failing as an empty result
# (2026-11-01: an .apk was sent to page reading and came back empty).
UNREADABLE_EXTENSIONS = frozenset({
    "apk",
    "aab",
    "xapk",
    "ipa",
    "exe",
    "msi",
    "dll",
    "so",
    "bin",
    "dmg",
    "iso",
    "img",
    "deb",
    "rpm",
    "jar",
    "zip",
    "rar",
    "7z",
    "tar",
    "gz",
    "tgz",
    "bz2",
    "xz",
})


async def _refuse_unreadable(
    *,
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    response_message_id: int | str,
) -> None:
    """Tell the user this kind of file has nothing to read; nothing is charged."""
    message = text("messages.file_type_unreadable", locale=locale)
    if response_message_id != event.message_id:
        await ctx.renderer.edit_message(event.chat_id, response_message_id, message)
    else:
        await ctx.renderer.send_text(event.chat_id, message, reply_to=event.message_id)


async def _download_attached(
    *,
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    status_message_id: int | str,
    eta_line: str | None = None,
) -> tuple[bytes, str] | None:
    """Download the attachment while keeping the status message alive."""
    return await await_with_status_heartbeat(
        lambda: ctx.renderer.download_attached_file(event),
        renderer=ctx.renderer,
        chat_id=event.chat_id,
        message_id=status_message_id,
        locale=locale,
        status_key="messages.receiving_file",
        timeout_key="messages.receiving_file_timeout",
        keep_line=with_estimate(
            "", processing_estimate_line(event.file, locale), eta_line
        ).strip(),
    )


async def handle_file_event(  # ruff: ignore[complex-structure]
    *,
    event: MessageEvent,
    ctx: BotRuntimeContext,
    user_id: str,
    locale: str,
    response_message_id: int | str,
    user_prompt: str | None = None,
    caption_metadata: str | None = None,
    workspace_id: str | None = None,
    eta_line: str | None = None,
) -> None:
    """Process an attached file (text ingest or async OCR/transcribe)."""
    from apps.bots.runtime.inbox import progress_text

    if not event.file:
        return

    file_name = event.file.file_name or "file.bin"
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    if ext in UNREADABLE_EXTENSIONS:
        await _refuse_unreadable(
            event=event,
            ctx=ctx,
            locale=locale,
            response_message_id=response_message_id,
        )
        return
    if ext in SUPPORTED_EXTENSIONS:
        downloaded = await _download_attached(
            event=event,
            ctx=ctx,
            locale=locale,
            status_message_id=response_message_id,
            eta_line=eta_line,
        )
        if downloaded:
            try:
                content = parse_document(downloaded[0], ext)
            except DocumentParseError as exc:
                logger.warning("Document parsing failed: %s", exc)
                await ctx.renderer.send_text(
                    event.chat_id,
                    text("messages.file_processing_error", locale=locale),
                    reply_to=event.message_id,
                )
                return
            await context.store_message(
                platform=event.platform,
                platform_chat_id=str(event.chat_id),
                platform_message_id=str(event.message_id),
                role="user",
                content=content,
                user_id=user_id,
                content_type="document",
                workspace_id=workspace_id,
            )
            if user_prompt:
                try:
                    response = await context.extracted_content_completion(
                        content,
                        user_prompt,
                        sender_id=event.sender.id if event.sender else None,
                        user_id=user_id,
                        workspace_id=workspace_id or user_id,
                        audit_source="file_caption",
                        ask_free=True,
                        locale=locale,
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
                delivered = await deliver_md_result(
                    ctx.renderer,
                    chat_id=event.chat_id,
                    message_id=event.message_id,
                    result=response,
                    content_type="document",
                    user_id=user_id,
                    workspace_id=workspace_id,
                    locale=locale,
                    file_name_hint=file_name,
                )
                if delivered:
                    await context.store_artifact_message(
                        platform=event.platform,
                        platform_chat_id=str(event.chat_id),
                        platform_message_id=str(delivered.message_id),
                        reply_to_platform_message_id=str(event.message_id),
                        user_id=user_id,
                        workspace_id=workspace_id,
                        source_type="document",
                        artifact_content=content,
                        message_content=response,
                        original_name=file_name,
                        base_name=file_name.rsplit(".", 1)[0],
                        mime_type=event.file.mime_type or None,
                    )
            else:
                delivered = await deliver_md_result(
                    ctx.renderer,
                    chat_id=event.chat_id,
                    message_id=response_message_id,
                    result=content,
                    content_type="document",
                    user_id=user_id,
                    workspace_id=workspace_id,
                    locale=locale,
                    file_name_hint=file_name,
                )
                if delivered:
                    await context.store_artifact_message(
                        platform=event.platform,
                        platform_chat_id=str(event.chat_id),
                        platform_message_id=str(delivered.message_id),
                        reply_to_platform_message_id=str(event.message_id),
                        user_id=user_id,
                        workspace_id=workspace_id,
                        source_type="document",
                        artifact_content=content,
                        original_name=file_name,
                        base_name=file_name.rsplit(".", 1)[0],
                        mime_type=event.file.mime_type or None,
                        meta_data=(
                            {
                                "caption_metadata": caption_metadata,
                                "caption_kind": "metadata",
                            }
                            if caption_metadata
                            else None
                        ),
                    )
                    from apps.bots.agent import waiting

                    try:
                        await waiting.run_for_file(
                            user_id=user_id,
                            platform=event.platform,
                            bot_name=ctx.bot_name,
                            chat_id=event.chat_id,
                            file_message_id=str(event.message_id),
                            result_message_ids=[str(delivered.message_id)],
                            sender_id=event.sender.id if event.sender else None,
                            workspace_id=workspace_id,
                            locale=locale,
                        )
                    except Exception:
                        logger.exception("agent.waiting_failed file")
        return

    downloaded = await _download_attached(
        event=event,
        ctx=ctx,
        locale=locale,
        status_message_id=response_message_id,
        eta_line=eta_line,
    )
    if not downloaded:
        raise RuntimeError("Could not download attached file")

    file_bytes, resolved_name = downloaded
    if eta_line is None:
        # A PDF's page count is known once it is here: say how long to wait.
        eta_line = document_estimate_line(file_bytes, locale)
    try:
        with progress_text():
            await ctx.renderer.edit_message(
                event.chat_id,
                response_message_id,
                with_estimate(
                    text("messages.processing", locale=locale),
                    processing_estimate_line(event.file, locale),
                    eta_line,
                ),
            )
    except Exception:
        logger.debug("Could not reset status to processing after download")

    task_uid = await media_flow.submit_file_bytes(
        event=event,
        bot_name=ctx.bot_name,
        file_bytes=file_bytes,
        file_name=resolved_name or file_name,
        response_message_id=response_message_id,
        content_type=event.content_type,
        user_id=user_id,
        locale=locale,
        user_prompt=user_prompt,
        caption_metadata=caption_metadata,
        workspace_id=workspace_id,
        eta_line=eta_line,
    )
    if not task_uid:
        raise RuntimeError("AI Toolkit did not return a task identifier")
