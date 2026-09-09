"""Classify document attachments as audio/video vs generic document."""

from __future__ import annotations

from typing import Literal

DocumentKind = Literal["audio", "video", "document"]

AUDIO_EXTENSIONS = (
    ".aac",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
)

VIDEO_EXTENSIONS = (
    ".avi",
    ".mkv",
    ".mov",
    ".mp4",
    ".webm",
)


def classify_document_kind(
    mime_type: str | None, file_name: str | None
) -> DocumentKind:
    """
    Decide OCR vs transcribe for messenger "document" attachments.

    Telegram/Bale often send audio as a generic document (sendDocument /
    file attach). Mime or extension is enough to route to transcription.
    """
    mime = (mime_type or "").strip().lower()
    name = (file_name or "").strip().lower()
    if mime.startswith("audio/") or name.endswith(AUDIO_EXTENSIONS):
        return "audio"
    if mime.startswith("video/") or name.endswith(VIDEO_EXTENSIONS):
        return "video"
    return "document"
