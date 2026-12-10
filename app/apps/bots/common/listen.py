"""
The "listen" button: read a short result aloud and send it as audio.

Source: owner's requests 2026-12-10. First "a button under the texts that
gives its voice; ship it and get user feedback"; then, after the first version
hid it under summaries over 1500 characters, "it matters most for long texts;
put it everywhere for now". So every text result has the button. A tap asks
AI Toolkit's text-to-speech (the paid engine, billed to the user's workspace by
AI Toolkit) part by part, joins the mp3 parts and sends one file in the same
chat.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from apps.bots.common.context import (
    get_artifact_by_platform_message,
    get_message_by_platform_id,
)
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from utils.clients.toolkit import toolkit_client
from utils.i18n import text

logger = logging.getLogger(__name__)

CALLBACK_DATA = "listen:get"
# One part per AI Toolkit request. Measured 2026-12-10: 2317 characters took
# 57 s, and AI Toolkit waits 120 s for the engine; 1500 keeps a part near 40 s.
PART_CHARS = 1500
# Parts made at the same time, so a long text does not take part-count times
# 40 s. A choice, not a measured limit of the engine.
PARALLEL_PARTS = 3
REQUEST_TIMEOUT_SECONDS = 60.0
WAIT_SECONDS = 240.0
POLL_SECONDS = 2.0
# A claim older than this is from a run a restart cut off. A choice: the
# longest read seen (a 100k-character text) is about 15 minutes.
STALE_CLAIM_SECONDS = 3600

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


def wants_listen_button(result: str) -> bool:
    """Return whether a result offers the listen button: any text to read."""
    return bool(speakable_text(result))


_SENTENCE_END = re.compile(r"(?<=[.!?؟؛])\s+")


def speech_parts(value: str, limit: int | None = None) -> list[str]:
    """
    Split ``value`` into parts of at most ``limit`` characters.

    Cut at line ends first, then at sentence ends, so a part never stops in
    the middle of a sentence unless one sentence is longer than ``limit``.
    """
    limit = limit or PART_CHARS
    pieces: list[str] = []
    for line in value.splitlines():
        if len(line) <= limit:
            pieces.append(line)
            continue
        for sentence in _SENTENCE_END.split(line):
            while len(sentence) > limit:
                cut = sentence.rfind(" ", 0, limit)
                cut = cut if cut > 0 else limit
                pieces.append(sentence[:cut])
                sentence = sentence[cut:].lstrip()
            pieces.append(sentence)
    parts: list[str] = []
    current = ""
    for piece in (p.strip() for p in pieces):
        if not piece:
            continue
        joined = f"{current}\n{piece}" if current else piece
        if len(joined) <= limit:
            current = joined
        else:
            parts.append(current)
            current = piece
    if current:
        parts.append(current)
    return parts


def _without_id3(mp3: bytes) -> bytes:
    """Drop a leading ID3v2 tag, so mp3 parts can be joined frame to frame."""
    if len(mp3) < 10 or mp3[:3] != b"ID3":
        return mp3
    size = 0
    for byte in mp3[6:10]:
        size = (size << 7) | (byte & 0x7F)
    footer = 10 if mp3[5] & 0x10 else 0
    return mp3[10 + size + footer :]


def join_mp3(parts: list[bytes]) -> bytes:
    """
    Join mp3 parts into one file.

    AI Toolkit's mp3 has an ID3 tag and then plain frames, no Xing/Info
    header (checked 2026-12-10), so the parts after the first lose their tag
    and the frames follow each other.
    """
    if not parts:
        return b""
    return parts[0] + b"".join(_without_id3(part) for part in parts[1:])


@dataclass(frozen=True, slots=True)
class Speech:
    """The joined audio, and how many parts of the text it covers."""

    audio: bytes
    made: int
    total: int


async def speak_long_text(
    speech_text: str, user_id: str, workspace_id: str | None
) -> Speech:
    """
    Read a text of any length: parts in parallel, joined in order.

    A failed part is asked once more. If it fails again, the parts before it
    are still sent (they were made and billed); the parts after it that were
    already made are billed too but cannot be joined past a gap. Only a failed
    first part fails the whole.
    """
    limiter = asyncio.Semaphore(PARALLEL_PARTS)

    async def one(part: str) -> bytes:
        async with limiter:
            try:
                return await request_speech(part, user_id, workspace_id)
            except ListenError as exc:
                if exc.key == "messages.listen_no_credit":
                    raise
                return await request_speech(part, user_id, workspace_id)

    parts = speech_parts(speech_text)
    results = await asyncio.gather(*(one(p) for p in parts), return_exceptions=True)
    made: list[bytes] = []
    for result in results:
        if isinstance(result, BaseException):
            if not made:
                raise result
            logger.warning(
                "listen part failed after %s of %s parts", len(made), len(parts)
            )
            break
        made.append(result)
    return Speech(join_mp3(made), len(made), len(parts))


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


async def _shown_text(
    event: CallbackEvent, user_id: str, workspace_id: str | None
) -> str:
    """
    Return the text the tapped result shows.

    A message stores its own text only when it differs from its artifact
    (auto-structured notes, a result made with the user's instruction); the
    artifact then holds the original transcript. Otherwise the artifact holds
    the shown text.
    """
    chat_id, message_id = str(event.chat_id), str(event.message_id)
    message = await get_message_by_platform_id(
        event.platform, chat_id, message_id, workspace_id=workspace_id or user_id
    ) or await get_message_by_platform_id(
        event.platform, chat_id, message_id, user_id=user_id
    )
    if message and message.content:
        return message.content
    artifact = await get_artifact_by_platform_message(
        event.platform, chat_id, message_id, user_id=user_id, workspace_id=workspace_id
    )
    return getattr(artifact, "content", "") or ""


async def _claim(action_key: str) -> bool:
    """
    Claim like the other paid buttons, but free a claim left by a restart.

    A restart in the middle of a long read leaves the claim taken; without
    this every later tap would answer "already being made" (review 2026-12-10).
    """
    from apps.bots.common import action_requests
    from apps.bots.common.models import ActionRequest

    collection = ActionRequest.get_pymongo_collection()
    now = datetime.now(UTC)
    if await action_requests.claim(action_key):
        await collection.update_one(
            {"action_key": action_key}, {"$set": {"claimed_at": now}}
        )
        return True
    stale = now - timedelta(seconds=STALE_CLAIM_SECONDS)
    result = await collection.update_one(
        {
            "action_key": action_key,
            "state": "submitting",
            "$or": [
                {"claimed_at": {"$lt": stale}},
                {"claimed_at": {"$exists": False}, "created_at": {"$lt": stale}},
            ],
        },
        {"$set": {"claimed_at": now}},
    )
    return result.modified_count == 1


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

    speech_text = speakable_text(await _shown_text(event, usso_uid, workspace_id))
    if not speech_text:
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
    if not await _claim(action_key):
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
        speech = await speak_long_text(speech_text, usso_uid, workspace_id)
    except ListenError as exc:
        await ctx.renderer.send_text(
            event.chat_id, text(exc.key, locale=ui_locale), reply_to=event.message_id
        )
        return
    try:
        caption = text("messages.listen_caption", locale=ui_locale)
        if speech.made < speech.total:
            caption = text(
                "messages.listen_partial",
                locale=ui_locale,
                made=speech.made,
                total=speech.total,
            )
        await ctx.renderer.send_document(
            event.chat_id,
            speech.audio,
            "mirza-voice.mp3",
            caption=caption,
            reply_to=event.message_id,
        )
    except Exception:  # the audio was made (and charged): say so
        logger.warning("listen audio could not be sent", exc_info=True)
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.listen_send_failed", locale=ui_locale),
            reply_to=event.message_id,
        )
