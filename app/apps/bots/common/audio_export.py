"""
The "get audio" button: send the audio of a video or a video link as a file.

Source: product request 2026-10-17. The result message of a video attachment or of
an X / Instagram video link carries a button. A tap asks AI Toolkit for a
messenger-sized mp3 (free, cached by task) and sends it back as a document in the
same chat.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from apps.bots.common.context import get_artifact_by_platform_message
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from utils.clients.toolkit import toolkit_client
from utils.i18n import text

logger = logging.getLogger(__name__)

CALLBACK_DATA = "audio:get"
VIDEO_CONTENT_TYPES = frozenset({"video"})
SOCIAL_SOURCE_TYPES = frozenset({"x_video", "instagram_video"})
FETCH_ATTEMPTS = 5
FETCH_RETRY_SECONDS = 2.0
DOWNLOAD_TIMEOUT_SECONDS = 180.0
EXPORT_TIMEOUT_SECONDS = 600.0


class AudioExportError(RuntimeError):
    """Toolkit could not produce the audio; ``key`` names the user message."""

    def __init__(self, key: str) -> None:
        """Keep the text key for the reply."""
        super().__init__(key)
        self.key = key


def wants_audio_button(content_type: str, source_type: str | None) -> bool:
    """
    Return whether a result of this origin offers the audio button.

    YouTube is left out on purpose: the server is asked to sign in to confirm it is
    not a bot (Cobalt ``error.api.youtube.login``, yt-dlp the same), so the audio
    cannot be fetched. A button that cannot work is not shown.
    """
    return content_type in VIDEO_CONTENT_TYPES or source_type in SOCIAL_SOURCE_TYPES


def _failure_key(status_code: int) -> str:
    if status_code == 429:
        return "messages.audio_rate_limited"
    if status_code == 422:
        return "messages.audio_too_long"
    return "messages.audio_failed"


async def request_audio(task_type: str, task_uid: str, user_id: str) -> dict[str, Any]:
    """Ask AI Toolkit for the audio export of a task."""
    try:
        async with toolkit_client(request_timeout=EXPORT_TIMEOUT_SECONDS) as client:
            response = await client.post(
                "/audio-exports",
                json={"task_type": task_type, "task_uid": task_uid, "user_id": user_id},
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        from apps.bots.common.keyboard_guard import record_button_refused

        if exc.response.status_code in {404, 422}:
            record_button_refused("audio", exc.response.status_code)
        logger.warning("audio export refused: %s", exc.response.status_code)
        raise AudioExportError(_failure_key(exc.response.status_code)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("audio export unavailable", exc_info=True)
        raise AudioExportError("messages.audio_failed") from exc


async def fetch_audio(url: str) -> bytes:
    """
    Download the exported mp3 from Media.

    Source: live check 2026-10-17. Media answered 404 for the first seconds after
    an upload, so a 404 or a dropped connection is retried a few times.
    """
    last: httpx.HTTPError | None = None
    async with httpx.AsyncClient(
        timeout=DOWNLOAD_TIMEOUT_SECONDS, follow_redirects=True
    ) as client:
        for attempt in range(FETCH_ATTEMPTS):
            if attempt:
                await asyncio.sleep(FETCH_RETRY_SECONDS)
            try:
                response = await client.get(url)
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                last = exc
                if exc.response.status_code != 404:
                    break
            except httpx.TransportError as exc:
                last = exc
            else:
                return response.content
    logger.warning("audio download failed", exc_info=last)
    raise AudioExportError("messages.audio_failed") from last


async def handle_audio_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle ``audio:get``; return True when the callback was ours."""
    if data != CALLBACK_DATA:
        return False
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, bot_user = verified
    ui_locale = (bot_user.preferred_language if bot_user else None) or locale or "fa"

    artifact = await get_artifact_by_platform_message(
        event.platform,
        str(event.chat_id),
        str(event.message_id),
        user_id=usso_uid,
        workspace_id=(bot_user.telegram_workspace_id if bot_user else None),
    )
    meta = (artifact.meta_data if artifact else None) or {}
    task_uid = str(meta.get("task_uid") or "")
    content_type = artifact.source_type if artifact else ""
    if not task_uid or not wants_audio_button(content_type, meta.get("source_kind")):
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True

    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.audio_preparing", locale=ui_locale),
        reply_to=event.message_id,
    )
    try:
        export = await request_audio("transcribe", task_uid, usso_uid)
        audio = await fetch_audio(str(export["url"]))
    except AudioExportError as exc:
        await ctx.renderer.send_text(
            event.chat_id, text(exc.key, locale=ui_locale), reply_to=event.message_id
        )
        return True
    await ctx.renderer.send_document(
        event.chat_id,
        audio,
        str(export.get("filename") or "audio.mp3"),
        caption=text("messages.audio_caption", locale=ui_locale),
        reply_to=event.message_id,
    )
    return True
