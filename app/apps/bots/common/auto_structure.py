"""Auto-deliver structured notes (جزوه) for long voice / YouTube transcriptions."""

from __future__ import annotations

import math
from typing import Any

from server.config import Settings

STRUCTURE_PROMPT_NAME = "structure"
SUMMARY_PROMPT_NAME = "summarize"
DEFAULT_ACTION_SUMMARIZE = "summarize"
# A voice shorter than this stays plain text even for a user who wants summaries.
DEFAULT_SUMMARY_MIN_VOICE_SECONDS = 60.0
MANUAL_VERIFY_MARKER = "task.3_4.manual_verify"
_VOICE_CONTENT_TYPES = {"voice", "audio", "video"}
_YOUTUBE_CONTENT_TYPES = {"youtube"}
# Link sources that always get the summary, like a YouTube link.
_LINK_SOURCE_TYPES = {"x_video"}


def numeric_seconds(value: object) -> float:
    """Return a real duration in seconds; reject bools and non-numbers."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    seconds = float(value)
    return seconds if math.isfinite(seconds) and seconds > 0 else 0.0


def audio_duration_seconds(
    *,
    provider_meta: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
) -> float:
    """Duration from toolkit usage metadata, then bot task meta."""
    provider_meta = provider_meta or {}
    usage = provider_meta.get("usage")
    if isinstance(usage, dict):
        seconds = numeric_seconds(usage.get("audio_duration_seconds"))
        if seconds > 0:
            return seconds
    meta = meta or {}
    seconds = numeric_seconds(meta.get("audio_duration_seconds"))
    if seconds > 0:
        return seconds
    return 0.0


def structured_notes_text(provider_meta: dict[str, Any] | None) -> str:
    """Return toolkit auto-structure notes, if present."""
    notes = (provider_meta or {}).get("structured_notes")
    if isinstance(notes, str) and notes.strip():
        return notes
    return ""


def long_min_seconds(content_type: str) -> float | None:
    """
    Return the "long" boundary for a content type, from settings.

    Voice/audio/video share ``VOICE_LONG_MIN_SECONDS``; YouTube links have
    ``YOUTUBE_LONG_MIN_SECONDS``. Other content types have no boundary.
    """
    if content_type in _VOICE_CONTENT_TYPES:
        return float(Settings.voice_long_min_seconds)
    if content_type in _YOUTUBE_CONTENT_TYPES:
        return float(Settings.youtube_long_min_seconds)
    return None


def is_long(content_type: str, duration_seconds: float) -> bool:
    """Tell whether a known duration is over the content type's boundary."""
    threshold = long_min_seconds(content_type)
    return (
        threshold is not None
        and not isinstance(duration_seconds, bool)
        and math.isfinite(duration_seconds)
        and duration_seconds > threshold
    )


def should_auto_structure_voice(
    *,
    content_type: str,
    duration_seconds: float,
    user_prompt: str,
    structured_notes: str = "",
) -> bool:
    """Return whether the first delivery should be structured notes (جزوه)."""
    if not Settings.auto_structure_enabled:
        return False
    if user_prompt.strip():
        return False
    return is_long(content_type, duration_seconds)


def should_default_summarize(
    *,
    default_action: str | None,
    content_type: str,
    duration_seconds: float,
    user_prompt: str,
    source_type: str = "",
) -> bool:
    """
    Whether this user's default is a summary (in the input's language) instead of the raw text.

    A YouTube or X video link always gets the summary. A voice, audio or video does too,
    unless it is short or its length is unknown: a short voice note is read as
    text. A user who wrote their own prompt gets what they asked for.
    """
    if default_action != DEFAULT_ACTION_SUMMARIZE or user_prompt.strip():
        return False
    if content_type in _YOUTUBE_CONTENT_TYPES or source_type in _LINK_SOURCE_TYPES:
        return True
    if content_type in _VOICE_CONTENT_TYPES:
        return duration_seconds >= DEFAULT_SUMMARY_MIN_VOICE_SECONDS
    return False
