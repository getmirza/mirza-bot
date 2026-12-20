"""
The "subtitles" button: an SRT file of a video, in its own language or translated.

Source: product request 2026-10-28. The result message of a video (attachment,
YouTube, X or Instagram link) carries a button. A tap asks which language; the
user picks the original language (free) or a translation (billed by AI Toolkit,
once per language). The file comes back as a document in the same chat. The
language is always the user's choice, never assumed.

Source: product request 2026-12-20. For a video the user sent as a file, the
picker also offers the video itself with the subtitles burned in (AI Toolkit
``/subtitle-videos``); the language picker then comes a second time with the
``subv:`` prefix. Links keep their sound only, so they get the file alone.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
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
# "subv:menu:<id>" opens the picker for the video; "subv:<language>:<id>" asks for it.
VIDEO_PREFIX = "subv:"
VIDEO_MENU = "menu"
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
# Burnable: a video the user sent as a file (kept in Media) and an X or
# Instagram post (the toolkit fetches the post again). YouTube is not offered.
BURNABLE_SOURCE_KINDS = frozenset({
    "mp4",
    "mov",
    "mkv",
    "webm",
    "avi",
    "m4v",
    "x_video",
    "instagram_video",
})
EXPORT_TIMEOUT_SECONDS = 600.0
# One local re-encode of up to one hour, queued behind others.
VIDEO_TIMEOUT_SECONDS = 2700.0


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


def wants_video_option(source_kind: str | None) -> bool:
    """Return whether the video itself can be given with the subtitles on it."""
    return (source_kind or "") in BURNABLE_SOURCE_KINDS


def language_keyboard(
    result_message_id: int | str,
    locale: str,
    *,
    video: bool = False,
    video_option: bool = False,
) -> InlineKeyboard:
    """
    Build the language picker: original first, then translations, two per row.

    ``video`` makes every button ask for the subtitled video; ``video_option``
    adds the button that opens that picker (for a file video, SRT picker only).
    """
    prefix = VIDEO_PREFIX if video else GET_PREFIX
    rows = [
        [
            InlineButton(
                button("subtitle_original", locale),
                callback_data=f"{prefix}{ORIGINAL}:{result_message_id}",
            )
        ]
    ]
    choices = [
        InlineButton(
            button(f"subtitle_lang_{code}", locale),
            callback_data=f"{prefix}{code}:{result_message_id}",
        )
        for code in LANGUAGES
    ]
    rows.extend(choices[i : i + 2] for i in range(0, len(choices), 2))
    if video_option and not video:
        rows.append([
            InlineButton(
                button("subtitle_video", locale),
                callback_data=f"{VIDEO_PREFIX}{VIDEO_MENU}:{result_message_id}",
            )
        ])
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
) -> tuple[str, str, str | None] | None:
    """
    Return (task_type, task_uid, source_kind) of the video behind a result message.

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
    task_type = "youtube" if source_kind == "youtube" else "transcribe"
    return task_type, task_uid, source_kind


def _message_id(value: str) -> int | str:
    return int(value) if value.isdigit() else value


async def handle_subtitle_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle ``subtitle:menu``, ``sub:<lang>:<id>`` and ``subv:…``; True when ours."""
    video = data.startswith(VIDEO_PREFIX)
    if data != MENU_CALLBACK and not data.startswith(GET_PREFIX) and not video:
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
        if language == VIDEO_MENU and video:
            pass
        elif language != ORIGINAL and language not in LANGUAGES:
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

    if data == MENU_CALLBACK or language == VIDEO_MENU:
        await ctx.renderer.send_inline_text(
            event.chat_id,
            text(
                "messages.subtitle_video_choose_language"
                if video
                else "messages.subtitle_choose_language",
                locale=ui_locale,
            ),
            language_keyboard(
                result_id,
                ui_locale,
                video=video,
                video_option=wants_video_option(source[2]),
            ),
            reply_to=event.message_id,
        )
        return True
    if video:
        if not wants_video_option(source[2]):
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.subtitle_video_unavailable", locale=ui_locale),
                reply_to=event.message_id,
            )
            return True
        return await _send_subtitle_video(
            event, ctx, ui_locale, usso_uid, source[1], str(language), result_id
        )

    # Replace the picker so a second tap cannot start a second export.
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        text=text("messages.subtitle_preparing", locale=ui_locale),
    )
    task_type, task_uid, _ = source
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


def _video_failure_key(status_code: int) -> str:
    return {
        402: "messages.subtitle_video_no_credit",
        404: "messages.subtitle_video_unavailable",
        429: "messages.subtitle_video_rate_limited",
        422: "messages.subtitle_video_unsuitable",
    }.get(status_code, "messages.subtitle_video_failed")


async def request_subtitle_video(
    task_uid: str, user_id: str, language: str | None
) -> dict[str, Any]:
    """Ask AI Toolkit for the video of a transcribe task with its subtitles burned in."""
    try:
        async with toolkit_client(request_timeout=VIDEO_TIMEOUT_SECONDS) as client:
            response = await client.post(
                "/subtitle-videos",
                json={"task_uid": task_uid, "user_id": user_id, "language": language},
            )
            response.raise_for_status()
            body = response.json()
    except httpx.HTTPStatusError as exc:
        logger.warning("subtitle video refused: %s", exc.response.status_code)
        raise SubtitleExportError(_video_failure_key(exc.response.status_code)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("subtitle video unavailable", exc_info=True)
        raise SubtitleExportError("messages.subtitle_video_failed") from exc
    if not isinstance(body, dict) or not body.get("url"):
        raise SubtitleExportError("messages.subtitle_video_failed")
    return body


async def _send_subtitle_video(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    ui_locale: str,
    usso_uid: str,
    task_uid: str,
    language: str,
    result_id: str,
) -> bool:
    """Make the subtitled video and send it to the result; a failure gets a reply."""
    from apps.bots.common import action_requests
    from apps.bots.common.highlight_clip import download_to_file

    # One at a time per result and language: the picker is replaced, and a
    # repeated tap on an old picker must not start a second encode.
    action_key = action_requests.key(
        event.platform,
        ctx.bot_name,
        event.chat_id,
        result_id,
        usso_uid,
        f"subtitle_video:{language}",
    )
    if not await action_requests.claim(action_key):
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.subtitle_video_already", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True
    try:
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text=text("messages.subtitle_video_preparing", locale=ui_locale),
        )
        # The video can be large: it goes to disk and from disk, never into memory.
        with tempfile.TemporaryDirectory(prefix="subtitle-video-") as directory:
            video = Path(directory) / "subtitled.mp4"
            try:
                export = await request_subtitle_video(
                    task_uid, usso_uid, None if language == ORIGINAL else language
                )
                await download_to_file(str(export["url"]), video)
            except Exception as exc:
                if isinstance(exc, SubtitleExportError):
                    key = exc.key
                else:
                    key = "messages.subtitle_video_failed"
                    logger.warning("subtitle video failed", exc_info=True)
                await ctx.renderer.edit_message(
                    event.chat_id, event.message_id, text=text(key, locale=ui_locale)
                )
                return True
            return await _deliver_subtitle_video(
                event, ctx, ui_locale, export, video, result_id
            )
    finally:
        await action_requests.release(action_key)


async def _deliver_subtitle_video(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    ui_locale: str,
    export: dict[str, Any],
    video: Path,
    result_id: str,
) -> bool:
    """Send the finished file, then remove the "preparing" message."""
    language = str(export.get("language") or ORIGINAL)
    caption = text("messages.subtitle_video_caption", locale=ui_locale)
    if language != ORIGINAL and language in LANGUAGES:
        caption += "\n" + text(
            "messages.subtitle_caption_translated",
            locale=ui_locale,
            language=button(f"subtitle_lang_{language}", ui_locale),
        )
    amount = export.get("usage_amount")
    if isinstance(amount, int | float) and amount > 0:
        caption += "\n" + text(
            "messages.clip_cost", locale=ui_locale, amount=f"{amount:g}"
        )
    name = str(export.get("filename") or "subtitled.mp4")
    try:
        send_video = getattr(ctx.renderer, "send_video", None)
        if send_video is not None:
            await send_video(
                event.chat_id,
                video,
                name,
                caption=caption,
                reply_to=_message_id(result_id),
                duration=export.get("duration_s"),
            )
        else:
            await ctx.renderer.send_document(
                event.chat_id,
                video.read_bytes(),
                name,
                caption=caption,
                reply_to=_message_id(result_id),
            )
    except Exception:
        logger.warning("subtitle video could not be sent", exc_info=True)
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text=text("messages.subtitle_video_send_failed", locale=ui_locale),
        )
        return True
    try:
        await ctx.renderer.delete_message(event.chat_id, event.message_id)
    except Exception:
        logger.debug("subtitle video picker not deleted", exc_info=True)
    return True
