"""
The "highlight video" button: one short video made of the key moments.

Source: owner's request 2026-12-01. Under the key-moments result of a video the
user sent, a button (for the people listed in ``HIGHLIGHT_CLIP_USERS``) asks AI
Toolkit to cut the video at those moments and sends the result back as a video.
The times are the ones in the key-moments text, made by code from the
transcript; nothing here asks a model.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from apps.bots.common.audio_export import fetch_audio
from apps.bots.common.context import get_artifact_by_platform_message
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from server.config import Settings
from utils.clients.toolkit import toolkit_client
from utils.i18n import text

logger = logging.getLogger(__name__)

CALLBACK_DATA = "clip:highlights"
# The toolkit cuts one video at a time (up to 15 min of ffmpeg), so a request
# may also wait its turn: allow both.
EXPORT_TIMEOUT_SECONDS = 1800.0
MAX_MOMENTS = 60
MAX_SOURCE_SECONDS = 3 * 3600  # the toolkit's cap
_CLOCK = r"\d{1,2}(?::\d{2}){1,2}"
# "(0:10)" or "(0:10 – 0:28)" at the end of a line.
_SPAN = re.compile(
    rf"\(({_CLOCK})(?:\s*[–-]\s*({_CLOCK}))?\)\s*$", re.MULTILINE
)


class HighlightClipError(RuntimeError):
    """Toolkit could not cut the video; ``key`` names the user message."""

    def __init__(self, key: str) -> None:
        """Keep the text key for the reply."""
        super().__init__(key)
        self.key = key


def highlight_clip_allowed(user_id: str | None) -> bool:
    """True when ``HIGHLIGHT_CLIP_USERS`` is ``*`` or lists this user id."""
    allowed = {u.strip() for u in (Settings.highlight_clip_users or "").split(",")}
    allowed.discard("")
    return "*" in allowed or bool(user_id and str(user_id) in allowed)


def _seconds(clock: str) -> float:
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return float(total)


def moment_times(result: str) -> list[dict[str, float | None]]:
    """
    Return each moment of a key-moments text as ``{"start", "end"}`` seconds.

    The end is None for a moment written with one time only (a result made
    before moments had ends).
    """
    return [
        {"start": _seconds(start), "end": _seconds(end) if end else None}
        for start, end in _SPAN.findall(result or "")
    ]


def wants_clip_button(
    *, action_name: str | None, source_kind: str | None, result: str, user_id: str | None
) -> bool:
    """A key-moments result with times, of a video, for a listed user."""
    return (
        action_name == "highlights"
        and (source_kind or "") == "video"
        and highlight_clip_allowed(user_id)
        and bool(moment_times(result))
    )


def _failure_key(status_code: int) -> str:
    if status_code == 403:
        return "messages.clip_not_available"
    if status_code == 402:
        return "messages.clip_no_credit"
    if status_code == 429:
        return "messages.clip_rate_limited"
    if status_code == 422:
        return "messages.clip_unsuitable"
    return "messages.clip_failed"


async def request_clip(
    task_uid: str, moments: list[dict[str, float | None]], user_id: str
) -> dict[str, Any]:
    """Ask AI Toolkit for the highlight video of a transcribe task."""
    try:
        async with toolkit_client(request_timeout=EXPORT_TIMEOUT_SECONDS) as client:
            response = await client.post(
                "/highlight-clips",
                json={
                    "task_uid": task_uid,
                    "moments": moments[:MAX_MOMENTS],
                    "user_id": user_id,
                },
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        logger.warning("highlight clip refused: %s", exc.response.status_code)
        raise HighlightClipError(_failure_key(exc.response.status_code)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("highlight clip unavailable", exc_info=True)
        raise HighlightClipError("messages.clip_failed") from exc


async def handle_clip_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle ``clip:highlights``; return True when the callback was ours."""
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
    task_uid = str(meta.get("timed_source_uid") or "")
    times = moment_times(artifact.content if artifact else "")
    if not highlight_clip_allowed(usso_uid):
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.clip_not_available", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True
    if not task_uid or not times:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True
    source_seconds = meta.get("source_duration_seconds") or meta.get("duration_seconds")
    if isinstance(source_seconds, int | float) and source_seconds > MAX_SOURCE_SECONDS:
        # Known to be refused: say so without using the user's hourly quota.
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.clip_unsuitable", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True
    from apps.bots.common import action_requests

    action_key = action_requests.key(
        event.platform, ctx.bot_name, event.chat_id, event.message_id, usso_uid, "clip"
    )
    if not await action_requests.claim(action_key):
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.clip_already", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True
    try:
        return await _make_clip(
            event, ctx, ui_locale, usso_uid, task_uid, times, source_seconds
        )
    finally:
        await action_requests.release(action_key)


async def _make_clip(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    ui_locale: str,
    usso_uid: str,
    task_uid: str,
    times: list[dict[str, float | None]],
    source_seconds: object,
) -> bool:
    """Ask for the cut, wait for it and send it; every failure gets a reply."""
    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.clip_preparing", locale=ui_locale),
        reply_to=event.message_id,
    )
    try:
        export = await request_clip(task_uid, times, usso_uid)
        video = await fetch_audio(str(export["url"]))
    except Exception as exc:  # noqa: BLE001 - every failure gets a reply
        key = getattr(exc, "key", "messages.clip_failed")
        if not isinstance(exc, HighlightClipError):
            logger.warning("highlight clip failed", exc_info=True)
        await ctx.renderer.send_text(
            event.chat_id, text(key, locale=ui_locale), reply_to=event.message_id
        )
        return True
    amount = export.get("usage_amount")
    caption = text("messages.clip_caption", locale=ui_locale)
    if isinstance(amount, int | float) and amount > 0:
        caption += "\n" + text(
            "messages.clip_cost", locale=ui_locale, amount=f"{amount:g}"
        )
    try:
        send_video = getattr(ctx.renderer, "send_video", None)
        if send_video is not None:
            await send_video(
                event.chat_id,
                video,
                str(export.get("filename") or "highlights.mp4"),
                caption=caption,
                reply_to=event.message_id,
                duration=export.get("duration_s"),
            )
        else:
            await ctx.renderer.send_document(
                event.chat_id,
                video,
                str(export.get("filename") or "highlights.mp4"),
                caption=caption,
                reply_to=event.message_id,
            )
    except Exception:  # noqa: BLE001 - the video was made (and may be charged): say so
        logger.warning("highlight clip could not be sent", exc_info=True)
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.clip_send_failed", locale=ui_locale),
            reply_to=event.message_id,
        )
    return True
