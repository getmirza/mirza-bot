"""Auto-deliver structured notes (جزوه) for long voice / YouTube transcriptions."""

from __future__ import annotations

import math
from typing import Any

from server.config import Settings

# Messenger voice/audio/video attachments.
AUTO_STRUCTURE_VOICE_MIN_SECONDS = 600
# YouTube uses the same ten-minute rule as attached audio/video.
AUTO_STRUCTURE_YOUTUBE_MIN_SECONDS = 600
# Backward-compatible alias (voice threshold).
AUTO_STRUCTURE_MIN_SECONDS = AUTO_STRUCTURE_VOICE_MIN_SECONDS

STRUCTURE_PROMPT_NAME = "structure"
MANUAL_VERIFY_MARKER = "task.3_4.manual_verify"
_VOICE_CONTENT_TYPES = {"voice", "audio", "video"}
_YOUTUBE_CONTENT_TYPES = {"youtube"}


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


def _min_seconds_for_content_type(content_type: str) -> float | None:
    if content_type in _VOICE_CONTENT_TYPES:
        return float(AUTO_STRUCTURE_VOICE_MIN_SECONDS)
    if content_type in _YOUTUBE_CONTENT_TYPES:
        return float(AUTO_STRUCTURE_YOUTUBE_MIN_SECONDS)
    return None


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
    threshold = _min_seconds_for_content_type(content_type)
    if threshold is None:
        return False
    if user_prompt.strip():
        return False
    return (
        not isinstance(duration_seconds, bool)
        and math.isfinite(duration_seconds)
        and duration_seconds > threshold
    )
