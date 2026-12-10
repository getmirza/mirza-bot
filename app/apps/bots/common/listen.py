"""
The "listen" button: read a short result aloud and send it as audio.

Source: owner's request 2026-12-10 ("a button under the texts that gives its
voice; not under all of them; ship it and get user feedback"). The button is
under results made from an original (a summary, notes, a translation) that are
short enough to read in one request. A tap asks AI Toolkit's text-to-speech
(the paid engine, billed to the user's workspace by AI Toolkit) and sends the
mp3 back in the same chat.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time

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

CALLBACK_DATA = "listen:get"
# Assumption, not measured on long texts: 528 characters took 20 s with the
# current engine (2026-12-09), and AI Toolkit waits 120 s for the engine.
# 1500 characters is about 2.5 minutes of speech and stays well inside that.
MAX_CHARS = 1500
REQUEST_TIMEOUT_SECONDS = 60.0
WAIT_SECONDS = 240.0
POLL_SECONDS = 2.0

_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MARKS = re.compile(r"[*_`#>|]+")
_BULLET = re.compile(r"^\s*(?:[-•]|\d+[.)])\s+", re.MULTILINE)


class ListenError(RuntimeError):
    """Speech could not be made; ``key`` names the user message."""

    def __init__(self, key: str) -> None:
        """Keep the text key for the reply."""
        super().__init__(key)
        self.key = key


def speakable_text(markdown: str) -> str:
    """Return ``markdown`` as plain text to read aloud (no marks, no links)."""
    value = _LINK.sub(r"\1", markdown or "")
    value = _BULLET.sub("", value)
    value = _MARKS.sub("", value)
    lines = [line.strip() for line in value.splitlines()]
    return "\n".join(line for line in lines if line).strip()


# Actions whose result is prose shown as the text itself. Left out: key
# moments and chapters (lists of times), quiz (questions), minutes (sent as a
# Word file), and auto-structured notes, whose stored text is the original
# transcript, not the notes shown (review of 2026-12-10).
_LISTENABLE_ACTIONS = frozenset({"summarize", "structure", "translate", "format_notes"})


def wants_listen_button(
    result: str,
    derived: bool,
    action_name: str | None = None,
    auto_structured: bool = False,
) -> bool:
    """
    Return whether a result offers the listen button.

    Only results made from an original: reading a voice message's own
    transcript back is no use. Only short ones: a long text would not fit one
    request.
    """
    if auto_structured or not derived:
        return False
    if (action_name or "") not in _LISTENABLE_ACTIONS:
        return False
    return 0 < len(speakable_text(result)) <= MAX_CHARS


async def _wait_for_audio(client: httpx.AsyncClient, uid: str) -> str | None:
    """Poll the result route until the task ends; return its base64 audio."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        response = await client.get(f"/text-to-speech/{uid}/result")
        response.raise_for_status()
        body = response.json()
        status = body.get("status")
        if status == "completed":
            return body.get("audio_base64")
        if status in {"error", "cancelled"}:
            # The task itself has no audio bytes when it failed: safe to read.
            task = await client.get(f"/text-to-speech/{uid}")
            report = ""
            if task.is_success:
                report = str(task.json().get("task_report") or "")
            logger.warning("listen tts failed task=%s report=%s", uid, report[:200])
            if "insufficient_quota" in report:
                raise ListenError("messages.listen_no_credit")
            raise ListenError("messages.listen_failed")
        if time.monotonic() >= deadline:
            logger.warning("listen tts timed out task=%s status=%s", uid, status)
            raise ListenError("messages.listen_failed")
        await asyncio.sleep(POLL_SECONDS)


async def request_speech(
    speech_text: str, user_id: str, workspace_id: str | None
) -> bytes:
    """Ask AI Toolkit to read ``speech_text`` aloud; return mp3 bytes."""
    payload: dict[str, object] = {
        "text": speech_text,
        "user_id": user_id,
        "response_format": "mp3",
    }
    if workspace_id:
        payload["workspace_id"] = workspace_id
    try:
        async with toolkit_client(request_timeout=REQUEST_TIMEOUT_SECONDS) as client:
            # Not ``blocking``: AI Toolkit then answers with the finished task,
            # whose raw audio bytes it cannot turn into JSON (500 after billing,
            # live check 2026-12-10). Create, then read the result route.
            created = await client.post("/text-to-speech", json=payload)
            created.raise_for_status()
            uid = created.json()["uid"]
            audio = await _wait_for_audio(client, uid)
    except httpx.HTTPStatusError as exc:
        logger.warning("listen tts refused: %s", exc.response.status_code)
        if exc.response.status_code == 402:
            raise ListenError("messages.listen_no_credit") from exc
        raise ListenError("messages.listen_failed") from exc
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("listen tts unavailable", exc_info=True)
        raise ListenError("messages.listen_failed") from exc
    if not audio:
        raise ListenError("messages.listen_failed")
    return base64.b64decode(audio)


async def handle_listen_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle ``listen:get``; return True when the callback was ours."""
    if data != CALLBACK_DATA:
        return False
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, bot_user = verified
    ui_locale = (bot_user.preferred_language if bot_user else None) or locale or "fa"
    workspace_id = bot_user.telegram_workspace_id if bot_user else None

    artifact = await get_artifact_by_platform_message(
        event.platform,
        str(event.chat_id),
        str(event.message_id),
        user_id=usso_uid,
        workspace_id=workspace_id,
    )
    speech_text = speakable_text(getattr(artifact, "content", "") or "")
    if not speech_text or len(speech_text) > MAX_CHARS:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.no_content", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True

    from apps.bots.common import action_requests

    action_key = action_requests.key(
        event.platform,
        ctx.bot_name,
        event.chat_id,
        event.message_id,
        usso_uid,
        "listen",
    )
    if not await action_requests.claim(action_key):
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.listen_already", locale=ui_locale),
            reply_to=event.message_id,
        )
        return True
    try:
        await _read_aloud(event, ctx, ui_locale, speech_text, usso_uid, workspace_id)
    finally:
        await action_requests.release(action_key)
    return True


async def _read_aloud(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    ui_locale: str,
    speech_text: str,
    usso_uid: str,
    workspace_id: str | None,
) -> None:
    await ctx.renderer.send_text(
        event.chat_id,
        text("messages.listen_preparing", locale=ui_locale),
        reply_to=event.message_id,
    )
    try:
        audio = await request_speech(speech_text, usso_uid, workspace_id)
    except ListenError as exc:
        await ctx.renderer.send_text(
            event.chat_id, text(exc.key, locale=ui_locale), reply_to=event.message_id
        )
        return
    try:
        await ctx.renderer.send_document(
            event.chat_id,
            audio,
            "mirza-voice.mp3",
            caption=text("messages.listen_caption", locale=ui_locale),
            reply_to=event.message_id,
        )
    except Exception:  # the audio was made (and charged): say so
        logger.warning("listen audio could not be sent", exc_info=True)
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.listen_send_failed", locale=ui_locale),
            reply_to=event.message_id,
        )
