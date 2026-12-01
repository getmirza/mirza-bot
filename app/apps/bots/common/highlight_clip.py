"""
The "highlight video" button: one short video made of the key moments.

Source: owner's request 2026-12-01. Under the key-moments result of a video the
user sent, a button (for the people listed in ``HIGHLIGHT_CLIP_USERS``) asks AI
Toolkit to cut the video at those moments and sends the result back as a video.
The times are the ones in the key-moments text, made by code from the
transcript; nothing here asks a model.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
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
from server.config import Settings
from utils.clients.toolkit import toolkit_client
from utils.i18n import text

logger = logging.getLogger(__name__)

CALLBACK_DATA = "clip:highlights"
# The toolkit cuts one video at a time (up to 40 min of ffmpeg), so a request
# may also wait its turn: allow both.
FETCH_ATTEMPTS = 5
FETCH_RETRY_SECONDS = 2.0
EXPORT_TIMEOUT_SECONDS = 2700.0
MAX_MOMENTS = 60
MAX_SOURCE_SECONDS = 3 * 3600  # the toolkit's cap
_CLOCK = r"\d{1,2}(?::\d{2}){1,2}"
# "- sentence (0:10)" or "- sentence (0:10 – 0:28)": one moment per line.
_MOMENT = re.compile(
    rf"^[-•*]?\s*(.*?)\s*\(({_CLOCK})(?:\s*[–-]\s*({_CLOCK}))?\)\s*$",
    re.MULTILINE,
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
        for _, start, end in _MOMENT.findall(result or "")
    ]


def moment_sentences(result: str) -> list[str]:
    """Return the sentence of each moment, in the order ``moment_times`` has them."""
    return [sentence for sentence, _, _ in _MOMENT.findall(result or "")]


def _clock(seconds: float) -> str:
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def reel_chapters(sentences: list[str], offsets: object) -> str:
    """
    One line per moment that is in the reel: its time IN THE REEL and its sentence.

    The times are the reel's own (made by code from the cut), so a tap on one
    jumps inside the video that the list replies to.
    """
    if not isinstance(offsets, list):
        return ""
    lines = [
        f"{_clock(float(at))} — {html.escape(sentence)}"
        for sentence, at in zip(sentences, offsets, strict=False)
        if isinstance(at, int | float)
    ]
    return "\n".join(lines)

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
    content = artifact.content if artifact else ""
    times = moment_times(content)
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
            event, ctx, ui_locale, usso_uid, task_uid, times, source_seconds,
            moment_sentences(content),
        )
    finally:
        await action_requests.release(action_key)


async def download_to_file(url: str, path: Path) -> None:
    """
    Stream a file from Media to ``path``.

    Media answered 404 for the first seconds after an upload, so a 404 or a
    dropped connection is retried a few times (as ``fetch_audio`` does).
    """
    last: httpx.HTTPError | None = None
    timeout = httpx.Timeout(connect=10, read=300, write=30, pool=10)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        for attempt in range(FETCH_ATTEMPTS):
            if attempt:
                await asyncio.sleep(FETCH_RETRY_SECONDS)
            try:
                async with client.stream(
                    "GET", url, headers={"Range": "bytes=0-"}
                ) as response:
                    response.raise_for_status()
                    with path.open("wb") as handle:
                        async for chunk in response.aiter_bytes():
                            handle.write(chunk)
                return
            except httpx.HTTPStatusError as exc:
                last = exc
                if exc.response.status_code != 404:
                    break
            except httpx.TransportError as exc:
                last = exc
    logger.warning("highlight reel download failed", exc_info=last)
    raise HighlightClipError("messages.clip_failed") from last


async def _send_chapters(
    ctx: BotRuntimeContext,
    event: CallbackEvent,
    sent: object | None,
    sentences: list[str],
    offsets: object,
) -> None:
    """Reply to the sent video with its list of moments; the video is already out."""
    chapters = reel_chapters(sentences, offsets)
    sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    if not chapters or not sent_id:
        return
    try:
        await ctx.renderer.send_text(event.chat_id, chapters, reply_to=sent_id)
    except Exception:  # noqa: BLE001 - the video itself was delivered
        logger.warning("highlight clip chapters not sent", exc_info=True)


async def _make_clip(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    ui_locale: str,
    usso_uid: str,
    task_uid: str,
    times: list[dict[str, float | None]],
    source_seconds: object,
    sentences: list[str],
) -> bool:
    """Ask for the cut, wait for it and send it; every failure gets a reply."""
    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.clip_preparing", locale=ui_locale),
        reply_to=event.message_id,
    )
    # The reel can be large: it goes to disk and from disk, never into memory.
    with tempfile.TemporaryDirectory(prefix="highlight-reel-") as directory:
        return await _fetch_and_send(
            event, ctx, ui_locale, usso_uid, task_uid, times, sentences,
            Path(directory) / "reel.mp4",
        )  # fmt: skip


async def _fetch_and_send(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    ui_locale: str,
    usso_uid: str,
    task_uid: str,
    times: list[dict[str, float | None]],
    sentences: list[str],
    video: Path,
) -> bool:
    """Get the cut, store it at ``video``, send it with its list of moments."""
    try:
        export = await request_clip(task_uid, times, usso_uid)
        await download_to_file(str(export["url"]), video)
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
        sent: object | None
        if send_video is not None:
            sent = await send_video(
                event.chat_id,
                video,
                str(export.get("filename") or "highlights.mp4"),
                caption=caption,
                reply_to=event.message_id,
                duration=export.get("duration_s"),
            )
        else:
            sent = await ctx.renderer.send_document(
                event.chat_id,
                video.read_bytes(),
                str(export.get("filename") or "highlights.mp4"),
                caption=caption,
                reply_to=event.message_id,
            )
        # A time is a link only in a reply to the video itself, so the list of
        # moments (too long for a caption) goes out as that reply.
        await _send_chapters(ctx, event, sent, sentences, export.get("offsets"))
    except Exception:  # noqa: BLE001 - the video was made (and may be charged): say so
        logger.warning("highlight clip could not be sent", exc_info=True)
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.clip_send_failed", locale=ui_locale),
            reply_to=event.message_id,
        )
    return True
