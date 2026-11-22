"""
The "subtitles" button: an SRT file of a video, in its own language or translated.

Source: product request 2026-10-28. The result message of a video (attachment,
YouTube, X or Instagram link) carries a button. A tap asks which language; the
user picks the original language (free) or a translation (billed by AI Toolkit,
once per language). The file comes back as a document in the same chat. The
language is always the user's choice, never assumed.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from apps.bots.common.context import get_artifact_by_platform_message
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from utils.clients.toolkit import toolkit_client
from utils.i18n import button, text

logger = logging.getLogger(__name__)

MENU_CALLBACK = "subtitle:menu"
# "sub:<language>:<result message id>"; the language picker is a new message,
# so the result it belongs to travels in the button.
GET_PREFIX = "sub:"
ORIGINAL = "orig"
# Same codes AI Toolkit accepts (apps/transcribe/subtitle_export.LANGUAGES).
LANGUAGES = ("fa", "en", "ar", "tr", "de", "fr", "es", "ru")
VIDEO_CONTENT_TYPES = frozenset({"video"})
# source_kind of a video: a link kind, or the extension of an attached file.
VIDEO_SOURCE_KINDS = frozenset({
    "youtube",
    "x_video",
    "instagram_video",
    "mp4",
    "mov",
    "mkv",
    "webm",
    "avi",
    "m4v",
})
EXPORT_TIMEOUT_SECONDS = 600.0


class SubtitleExportError(RuntimeError):
    """Toolkit could not produce the file; ``key`` names the user message."""

    def __init__(self, key: str) -> None:
        """Keep the text key for the reply."""
        super().__init__(key)
        self.key = key


def wants_subtitle_button(content_type: str, source_kind: str | None) -> bool:
    """Return whether a result of this origin offers the subtitle button."""
    return content_type in VIDEO_CONTENT_TYPES or (source_kind or "") in (
        VIDEO_SOURCE_KINDS
    )


def language_keyboard(result_message_id: int | str, locale: str) -> InlineKeyboard:
    """Build the language picker: original first, then translations, two per row."""
    rows = [
        [
            InlineButton(
                button("subtitle_original", locale),
                callback_data=f"{GET_PREFIX}{ORIGINAL}:{result_message_id}",
            )
        ]
    ]
    choices = [
        InlineButton(
            button(f"subtitle_lang_{code}", locale),
            callback_data=f"{GET_PREFIX}{code}:{result_message_id}",
        )
        for code in LANGUAGES
    ]
    rows.extend(choices[i : i + 2] for i in range(0, len(choices), 2))
    return InlineKeyboard(rows=rows)


def _failure_key(status_code: int) -> str:
    if status_code == 402:
        return "messages.subtitle_no_credit"
    if status_code in {404, 422}:
        return "messages.subtitle_unavailable"
    return "messages.subtitle_failed"


async def request_subtitles(
    task_type: str, task_uid: str, user_id: str, language: str | None
) -> dict[str, Any]:
    """Ask AI Toolkit for the SRT of a task; the answer always has content."""
    try:
        async with toolkit_client(request_timeout=EXPORT_TIMEOUT_SECONDS) as client:
            response = await client.post(
                "/subtitle-exports",
                json={
                    "task_type": task_type,
                    "task_uid": task_uid,
                    "user_id": user_id,
                    "language": language,
                },
            )
            response.raise_for_status()
            body = response.json()
    except httpx.HTTPStatusError as exc:
        from apps.bots.common.keyboard_guard import record_button_refused

        if exc.response.status_code in {404, 422}:
            record_button_refused("subtitle", exc.response.status_code)
        logger.warning("subtitle export refused: %s", exc.response.status_code)
        raise SubtitleExportError(_failure_key(exc.response.status_code)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("subtitle export unavailable", exc_info=True)
        raise SubtitleExportError("messages.subtitle_failed") from exc
    if not isinstance(body, dict) or not str(body.get("content") or "").strip():
        raise SubtitleExportError("messages.subtitle_failed")
    return body


async def _source_task(
    event: CallbackEvent, message_id: str, usso_uid: str, workspace_id: str | None
) -> tuple[str, str] | None:
    """
    Return (task_type, task_uid) of the video behind a result message.

    A structured result (جزوه) is a promptic task; ``source_task_uid`` names the
    YouTube or transcription task it was made from.
    """
    artifact = await get_artifact_by_platform_message(
        event.platform,
        str(event.chat_id),
        message_id,
        user_id=usso_uid,
        workspace_id=workspace_id,
    )
    if artifact is None:
        return None
    meta = artifact.meta_data or {}
    source_kind = meta.get("source_kind")
    task_uid = str(meta.get("source_task_uid") or meta.get("task_uid") or "")
    if not task_uid or not wants_subtitle_button(artifact.source_type, source_kind):
        return None
    return ("youtube" if source_kind == "youtube" else "transcribe"), task_uid


def _message_id(value: str) -> int | str:
    return int(value) if value.isdigit() else value


async def handle_subtitle_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle ``subtitle:menu`` and ``sub:<lang>:<id>``; return True when ours."""
    if data != MENU_CALLBACK and not data.startswith(GET_PREFIX):
        return False
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, bot_user = verified
    ui_locale = (bot_user.preferred_language if bot_user else None) or locale or "fa"
    workspace_id = bot_user.telegram_workspace_id if bot_user else None

    if data == MENU_CALLBACK:
        result_id = str(event.message_id)
        language = None
    else:
        _, language, result_id = [*data.split(":", 2), "", ""][:3]
        if language != ORIGINAL and language not in LANGUAGES:
            language = None
            result_id = ""

    source = (
        await _source_task(event, result_id, usso_uid, workspace_id)
        if result_id
        else None
    )
    if source is None:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.subtitle_unavailable", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True

    if data == MENU_CALLBACK:
        await ctx.renderer.send_inline_text(
            event.chat_id,
            text("messages.subtitle_choose_language", locale=ui_locale),
            language_keyboard(result_id, ui_locale),
            reply_to=event.message_id,
        )
        return True

    # Replace the picker so a second tap cannot start a second export.
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        text=text("messages.subtitle_preparing", locale=ui_locale),
    )
    task_type, task_uid = source
    try:
        export = await request_subtitles(
            task_type,
            task_uid,
            usso_uid,
            None if language == ORIGINAL else language,
        )
    except SubtitleExportError as exc:
        await ctx.renderer.edit_message(
            event.chat_id, event.message_id, text=text(exc.key, locale=ui_locale)
        )
        return True

    caption = (
        text("messages.subtitle_caption_original", locale=ui_locale)
        if language == ORIGINAL
        else text(
            "messages.subtitle_caption_translated",
            locale=ui_locale,
            language=button(f"subtitle_lang_{language}", ui_locale),
        )
    )
    await ctx.renderer.send_document(
        event.chat_id,
        str(export["content"]).encode("utf-8"),
        str(export.get("filename") or f"subtitles.{language}.srt"),
        caption=caption,
        reply_to=_message_id(result_id),
    )
    try:
        await ctx.renderer.delete_message(event.chat_id, event.message_id)
    except Exception:
        logger.debug("subtitle picker not deleted", exc_info=True)
    return True
