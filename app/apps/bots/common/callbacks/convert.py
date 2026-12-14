"""Convert-to-file callback handlers."""

from __future__ import annotations

import logging
from urllib.parse import urlencode

import httpx

from apps.bots.common import context
from apps.bots.common import keyboards as kb
from apps.bots.common.audio_export import wants_audio_button
from apps.bots.common.callbacks.content import (
    get_content,
    looks_like_decoded_binary,
)
from apps.bots.common.delivery import _named_file, resolve_result_base_name
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.listen import wants_listen_button
from apps.bots.common.markdown_images import (
    inline_media_images,
    prepare_user_markdown,
    publish_media_images,
)
from apps.bots.common.subtitle_export import wants_subtitle_button
from server.config import Settings
from utils.clients.media import MediaClient
from utils.clients.toolkit import MediaContentUnavailableError, ToolkitRequestError
from utils.i18n import text
from utils.tracing import trace_ref

logger = logging.getLogger(__name__)

_FORMAT_LABELS = {"docx": "Word", "pdf": "PDF"}


def _convert_failure_stage(exc: BaseException) -> str:
    """Name the step that failed, as shown to the user and in the log."""
    if isinstance(exc, MediaContentUnavailableError):
        return "download"
    if isinstance(exc, ToolkitRequestError | httpx.TransportError):
        return "service"
    return "unknown"


async def _notify_convert_failure(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    *,
    label: str,
    stage: str,
    exc: BaseException,
) -> None:
    """
    Record why convert failed and tell the user (callback was answered with ⏳).

    The message names the failed step and carries a short reference (the end
    of the trace ID) instead of blaming the user's file.
    """
    ref = trace_ref()
    logger.error(
        "task.convert.manual_verify convert_failed label=%s stage=%s ref=%s cause=%s",
        label,
        stage,
        ref or "-",
        f"{type(exc).__name__}: {exc}"[:300],
        exc_info=exc,
    )
    await ctx.renderer.send_text(
        event.chat_id,
        text(
            f"messages.convert_failed_{stage}",
            locale=locale,
            format=_FORMAT_LABELS.get(label, label),
            ref=ref or "-",
        ),
        reply_to=event.message_id,
    )


async def _result_metadata(
    event: CallbackEvent, user_id: str | None
) -> dict[str, str | None]:
    """Load delivery metadata from the workspace Artifact in Mongo."""
    if not user_id or not event.message_id:
        return {}
    try:
        return await context.get_result_delivery_metadata(
            event.platform,
            str(event.chat_id),
            str(event.message_id),
            user_id=user_id,
        )
    except Exception:
        logger.debug("Result metadata lookup failed for %s", event.message_id)
        return {}


def _format_from_attachment(event: CallbackEvent) -> str | None:
    """Infer the delivered file format from the callback's attached document."""
    file_ref = event.file
    if not file_ref:
        return None
    name = (file_ref.file_name or "").lower()
    mime = (file_ref.mime_type or "").lower()
    if name.endswith(".docx") or "wordprocessingml" in mime:
        return "docx"
    if name.endswith(".pdf") or mime == "application/pdf":
        return "pdf"
    if name.endswith((".md", ".markdown")) or "markdown" in mime:
        return "md"
    return None


def _resolve_current_format(
    event: CallbackEvent, metadata: dict[str, str | None]
) -> str | None:
    """Format currently on the result message."""
    current = metadata.get("current_format")
    if current:
        return current
    return _format_from_attachment(event)


async def _local_artifact_markdown(
    event: CallbackEvent, user_id: str | None
) -> tuple[str, str | None]:
    """Load Markdown hub and toolkit artifact id from Mongo."""
    if not user_id or not event.message_id:
        return "", None
    try:
        artifact = await context.get_artifact_by_platform_message(
            event.platform,
            str(event.chat_id),
            str(event.message_id),
            user_id=user_id,
            workspace_id=None,
        )
    except Exception:
        logger.debug("Local artifact lookup failed for %s", event.message_id)
        return "", None
    if not artifact:
        return "", None
    meta = artifact.meta_data or {}
    toolkit_id = meta.get("toolkit_artifact_id")
    return artifact.content or "", toolkit_id if isinstance(toolkit_id, str) else None


async def _get_source_markdown(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    metadata: dict[str, str | None],
    user_id: str | None,
) -> tuple[str, str | None]:
    """
    Resolve the Markdown hub for Convert, never a UTF-8-decoded DOCX.

    Source of truth is the workspace Artifact (and toolkit Artifact id).
    """
    toolkit_id = metadata.get("artifact_id")

    local_content, local_toolkit_id = await _local_artifact_markdown(event, user_id)
    toolkit_id = toolkit_id or local_toolkit_id
    if local_content:
        logger.info(
            "task.convert.manual_verify convert_md source=artifact "
            "message_id=%s artifact_id=%s",
            event.message_id,
            toolkit_id,
        )
        return local_content, toolkit_id

    if toolkit_id:
        try:
            from utils.clients.toolkit import download_markdown_artifact

            content = await download_markdown_artifact(toolkit_id)
            if content:
                logger.info(
                    "task.convert.manual_verify convert_md source=toolkit "
                    "artifact_id=%s",
                    toolkit_id,
                )
                return content, toolkit_id
        except Exception:
            logger.debug("Toolkit markdown download failed for %s", toolkit_id)
        return "", toolkit_id

    fallback = await get_content(event, ctx, user_id=user_id)
    if fallback and not looks_like_decoded_binary(fallback):
        return fallback, toolkit_id
    logger.info(
        "task.convert.manual_verify convert_md miss message_id=%s "
        "user_id=%s toolkit_id=%s",
        event.message_id,
        user_id,
        toolkit_id,
    )
    return "", toolkit_id


def _viewer_media_url(
    media_url: str | None, file_id: str | None
) -> str | None:
    """Pick a Media HTTPS URL for the viewer (?url=), never raw S3/RFS."""
    if media_url and "media." in media_url and "AWSAccessKeyId" not in media_url:
        return media_url
    if file_id:
        return MediaClient.media_file_url(str(file_id))
    if media_url and "AWSAccessKeyId" not in media_url and "rfs." not in media_url:
        return media_url
    return None


async def _ensure_viewer_media_url(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    metadata: dict[str, str | None],
    user_id: str | None,
) -> tuple[str | None, str | None]:
    """
    Return a durable Media HTTPS URL for the Convert keyboard.

    Prefer Artifact media_url/file_id. Otherwise upload Markdown once.
    """
    media_url = _viewer_media_url(metadata.get("media_url"), metadata.get("file_id"))
    file_id = metadata.get("file_id")
    if media_url:
        return media_url, file_id
    if not user_id:
        return None, file_id

    content, toolkit_id = await _get_source_markdown(event, ctx, metadata, user_id)
    if not content:
        return None, file_id

    media_url, file_id = await MediaClient.upload_with_id(
        content.encode("utf-8"),
        "result.md",
        user_id=user_id,
    )
    try:
        await context.patch_result_delivery_metadata(
            event.platform,
            str(event.chat_id),
            str(event.message_id),
            user_id=user_id,
            media_url=media_url,
            media_file_id=file_id,
            current_format=_resolve_current_format(event, metadata),
            toolkit_artifact_id=metadata.get("artifact_id") or toolkit_id,
        )
    except Exception:
        logger.debug("Failed to persist viewer media_url on artifact")
    return media_url, file_id


async def handle_convert_callback(  # ruff: ignore[complex-structure]
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    user_id: str | None,
) -> bool:
    """Handle convert:* callbacks. Returns True when handled."""
    if data.startswith("convert:menu"):
        parts = data.split(":", 2)
        content_type = parts[2] if len(parts) > 2 else ""
        metadata = await _result_metadata(event, user_id)
        current_format = _resolve_current_format(event, metadata)
        try:
            media_url, file_id = await _ensure_viewer_media_url(
                event, ctx, metadata, user_id
            )
        except Exception:
            logger.exception("Failed to prepare viewer media URL for convert menu")
            media_url, file_id = None, metadata.get("file_id")

        if user_id and event.message_id:
            try:
                await context.patch_result_delivery_metadata(
                    event.platform,
                    str(event.chat_id),
                    str(event.message_id),
                    user_id=user_id,
                    media_url=media_url or metadata.get("media_url"),
                    media_file_id=file_id or metadata.get("file_id"),
                    current_format=current_format,
                    toolkit_artifact_id=metadata.get("artifact_id"),
                )
            except Exception:
                logger.debug("Failed to persist convert menu metadata")

        logger.info(
            "task.1_3.manual_verify convert_menu media_url=%s",
            media_url,
        )
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text=None,
            inline_keyboard=kb.convert_keyboard(
                content_type=content_type or metadata.get("content_type") or "document",
                media_url=media_url,
                current_format=current_format,
                subtitle_button=wants_subtitle_button(
                    metadata.get("content_type") or content_type,
                    metadata.get("source_kind"),
                ),
                tree_buttons=_is_tree_result(metadata),
            ),
        )
        return True

    if data == "convert:back":
        from apps.bots.common.keyboard_guard import (
            audit_and_sanitize_keyboard,
            wants_quiz_button,
        )

        content_type = "document"
        metadata = await _result_metadata(event, user_id)
        content_type = metadata.get("content_type") or content_type
        media_url = metadata.get("media_url")
        docx_url = metadata.get("docx_url")
        source_kind = metadata.get("source_kind")
        origin_content_type = metadata.get("origin_content_type")
        action_name = metadata.get("action_name")
        derived = content_type == "promptic"
        auto_structured = False
        duration_seconds = 0.0
        result_text = ""
        try:
            artifact = await context.get_artifact_by_platform_message(
                event.platform,
                str(event.chat_id),
                str(event.message_id),
                user_id=user_id or "",
                workspace_id=None,
            )
            if artifact:
                art_meta = artifact.meta_data or {}
                content_type = artifact.source_type or content_type
                source_kind = source_kind or art_meta.get("source_kind")
                origin_content_type = origin_content_type or art_meta.get(
                    "origin_content_type"
                )
                action_name = action_name or art_meta.get("action_name")
                if "derived" in art_meta:
                    derived = bool(art_meta["derived"])
                else:
                    derived = content_type == "promptic" or bool(
                        art_meta.get("auto_structured")
                    )
                auto_structured = bool(art_meta.get("auto_structured"))
                raw_duration = art_meta.get("duration_seconds")
                if isinstance(raw_duration, (int, float)) and not isinstance(
                    raw_duration, bool
                ):
                    duration_seconds = float(raw_duration)
                result_text = str(getattr(artifact, "content", "") or "")
                media_url = media_url or artifact.media_url
                docx_url = docx_url or art_meta.get("docx_url")
        except Exception:
            logger.debug("Could not restore result metadata for %s", event.message_id)
        button_origin = (
            origin_content_type
            or (source_kind if content_type == "url" and source_kind else None)
            or content_type
        )
        audio_ok = wants_audio_button(content_type, source_kind)
        subtitle_ok = wants_subtitle_button(content_type, source_kind)
        quiz_ok = wants_quiz_button(
            content_type=content_type,
            source_kind=button_origin,
            action_name=action_name,
            auto_structured=auto_structured,
            duration_seconds=duration_seconds,
            result=result_text,
        )
        from apps.bots.common.highlight_clip import wants_clip_button

        # Chapters, key moments and the highlight video come back with Back too.
        timed_ok = kb.is_speech_source(button_origin) and not derived
        clip_ok = wants_clip_button(
            action_name=action_name,
            source_kind=button_origin,
            result=result_text,
            user_id=user_id,
        )
        # Same deterministic buttons as the delivered result: Back must neither
        # drop valid video buttons nor resurrect hidden irrelevant buttons.
        keyboard = kb.md_result_keyboard(
            content_type,
            media_url=media_url,
            docx_url=docx_url,
            audio_button=audio_ok,
            subtitle_button=subtitle_ok,
            result=result_text,
            has_original=derived,
            minutes_button=kb.is_speech_source(button_origin),
            quiz_button=quiz_ok,
            outline_button=timed_ok,
            highlights_button=timed_ok,
            clip_button=clip_ok,
            listen_button=wants_listen_button(result_text),
        )
        keyboard, _ = audit_and_sanitize_keyboard(
            keyboard,
            content_type=content_type,
            source_kind=button_origin,
            result=result_text,
            has_original=derived,
            audio_allowed=audio_ok,
            subtitle_allowed=subtitle_ok,
            quiz_allowed=quiz_ok,
        )
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text=None,
            inline_keyboard=keyboard,
        )
        return True

    if data == "convert:view":
        metadata = await _result_metadata(event, user_id)
        try:
            media_url, _file_id = await _ensure_viewer_media_url(
                event, ctx, metadata, user_id
            )
            if not media_url:
                await ctx.renderer.answer_callback(
                    event.callback_id, "خطا در ساخت لینک"
                )
                return True
            viewer_url = (
                f"{Settings.viewer_base_url}?{urlencode({'url': media_url})}"
            )
            logger.info(
                "task.1_3.manual_verify convert_view media_host_url=%s",
                media_url,
            )
            await ctx.renderer.edit_message(
                event.chat_id,
                event.message_id,
                text=None,
                inline_keyboard=kb.convert_keyboard(
                    content_type=metadata.get("content_type") or "document",
                    media_url=media_url,
                    current_format=_resolve_current_format(event, metadata),
                    tree_buttons=_is_tree_result(metadata),
                ),
            )
            await ctx.renderer.answer_callback(
                event.callback_id,
                "لینک مشاهده آماده است",
                raw_event=event.raw,
            )
            await ctx.renderer.send_text(
                event.chat_id,
                f"🔗 مشاهده آنلاین:\n{viewer_url}",
                reply_to=event.message_id,
            )
        except Exception:
            logger.exception("Failed to prepare viewer link")
            await ctx.renderer.answer_callback(event.callback_id, "خطا در ساخت لینک")
        return True

    if data == "convert:docx":
        await _handle_convert_docx(event, ctx, locale, user_id)
        return True

    if data == "convert:pdf":
        await _handle_convert_pdf(event, ctx, locale, user_id)
        return True

    if data == "convert:markdown":
        await _handle_convert_markdown(event, ctx, locale, user_id)
        return True

    if data in ("convert:tree_png", "convert:tree_pdf"):
        await _handle_convert_tree(event, ctx, locale, user_id, data.split("_")[-1])
        return True

    return False


async def _handle_convert_docx(
    event: CallbackEvent, ctx: BotRuntimeContext, locale: str, user_id: str | None
) -> None:
    """Convert a Markdown Artifact to DOCX via AI Toolkit."""
    await ctx.renderer.answer_callback(event.callback_id, "⏳")
    metadata = await _result_metadata(event, user_id)
    content, artifact_id = await _get_source_markdown(event, ctx, metadata, user_id)
    if not content and not artifact_id:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=locale),
            reply_to=event.message_id,
        )
        return

    base_name = resolve_result_base_name(
        hint=metadata.get("file_name_hint"), content=content
    )
    file_name = _named_file(base_name, ".docx")
    try:
        from utils.clients.toolkit import convert_markdown_to_format

        content, inlined = await inline_media_images(content)
        convert_id = None if inlined else artifact_id
        logger.info(
            "task.convert.manual_verify convert_docx artifact_id=%s inlined=%s",
            convert_id,
            inlined,
        )
        docx_bytes = await convert_markdown_to_format(
            content or "",
            "docx",
            title=base_name,
            artifact_id=convert_id,
            user_id=user_id,
        )
    except Exception as exc:
        await _notify_convert_failure(
            event,
            ctx,
            locale,
            label="docx",
            stage=_convert_failure_stage(exc),
            exc=exc,
        )
        return
    try:
        await ctx.renderer.send_document(
            event.chat_id,
            file_data=docx_bytes,
            file_name=file_name,
            caption="📄 فایل Word",
            reply_to=event.message_id,
        )
    except Exception as exc:
        await _notify_convert_failure(
            event, ctx, locale, label="docx", stage="send", exc=exc
        )


async def _handle_convert_pdf(
    event: CallbackEvent, ctx: BotRuntimeContext, locale: str, user_id: str | None
) -> None:
    """Convert a Markdown Artifact to PDF via AI Toolkit."""
    await ctx.renderer.answer_callback(event.callback_id, "⏳")
    metadata = await _result_metadata(event, user_id)
    content, artifact_id = await _get_source_markdown(event, ctx, metadata, user_id)
    if not content and not artifact_id:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=locale),
            reply_to=event.message_id,
        )
        return

    base_name = resolve_result_base_name(
        hint=metadata.get("file_name_hint"), content=content
    )
    file_name = _named_file(base_name, ".pdf")
    try:
        from utils.clients.toolkit import convert_markdown_to_format

        published = await publish_media_images(content or "")
        logger.info(
            "task.convert.manual_verify convert_pdf artifact_id=%s "
            "has_md=%s public_images=%s",
            artifact_id,
            bool(content),
            published,
        )
        pdf_bytes = await convert_markdown_to_format(
            content or "",
            "pdf",
            title=base_name,
            artifact_id=artifact_id,
            user_id=user_id,
        )
    except Exception as exc:
        await _notify_convert_failure(
            event,
            ctx,
            locale,
            label="pdf",
            stage=_convert_failure_stage(exc),
            exc=exc,
        )
        return
    try:
        await ctx.renderer.send_document(
            event.chat_id,
            file_data=pdf_bytes,
            file_name=file_name,
            caption="📄 فایل PDF",
            reply_to=event.message_id,
        )
    except Exception as exc:
        await _notify_convert_failure(
            event, ctx, locale, label="pdf", stage="send", exc=exc
        )


def _is_tree_result(metadata: dict[str, str | None]) -> bool:
    """A meaning tree: by its action, or by its delivered name as a fallback."""
    if metadata.get("action_name") == "tree":
        return True
    hint = (metadata.get("file_name_hint") or "").lower()
    return hint.startswith(("درخت معنا", "meaning tree"))


async def _handle_convert_tree(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    user_id: str | None,
    fmt: str,
) -> None:
    """Send the meaning tree as a PNG file or a PDF (full size, zoomable)."""
    await ctx.renderer.answer_callback(event.callback_id, "⏳")
    metadata = await _result_metadata(event, user_id)
    content, _artifact_id = await _get_source_markdown(event, ctx, metadata, user_id)
    if not content:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=locale),
            reply_to=event.message_id,
        )
        return
    base_name = resolve_result_base_name(
        hint=metadata.get("file_name_hint"), content=content
    )
    try:
        from utils.clients.toolkit import render_meaning_tree_image

        from apps.bots.common.delivery import _tree_title

        body = await render_meaning_tree_image(
            content, _tree_title(base_name), fmt=fmt
        )
        if not body:
            raise ValueError("no tree to draw")
    except Exception as exc:
        await _notify_convert_failure(
            event, ctx, locale, label=fmt, stage=_convert_failure_stage(exc), exc=exc
        )
        return
    try:
        await ctx.renderer.send_document(
            event.chat_id,
            file_data=body,
            file_name=_named_file(base_name, f".{fmt}"),
            caption="📄 PDF" if fmt == "pdf" else "🖼 PNG",
            reply_to=event.message_id,
        )
    except Exception as exc:
        await _notify_convert_failure(
            event, ctx, locale, label=fmt, stage="send", exc=exc
        )


async def _handle_convert_markdown(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    user_id: str | None,
) -> None:
    """Send the Markdown hub as a .md file, never a decoded DOCX attachment."""
    await ctx.renderer.answer_callback(event.callback_id, "⏳")
    metadata = await _result_metadata(event, user_id)
    content, artifact_id = await _get_source_markdown(event, ctx, metadata, user_id)
    if not content:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=locale),
            reply_to=event.message_id,
        )
        return
    base_name = resolve_result_base_name(
        hint=metadata.get("file_name_hint"), content=content
    )
    file_name = _named_file(base_name, ".md")
    try:
        md_bytes, file_name, published = await prepare_user_markdown(
            content, md_name=file_name
        )
        logger.info(
            "task.convert.manual_verify convert_md artifact_id=%s "
            "bytes=%s public_images=%s",
            artifact_id,
            len(md_bytes),
            published,
        )
        await ctx.renderer.send_document(
            event.chat_id,
            file_data=md_bytes,
            file_name=file_name,
            caption="📝 فایل Markdown",
            reply_to=event.message_id,
        )
    except Exception:
        logger.exception("MD upload failed")
        await ctx.renderer.send_text(
            event.chat_id,
            "❌ خطا در ارسال فایل",
            reply_to=event.message_id,
        )
