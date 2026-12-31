"""
Where a result came from, for the reader of a forwarded message.

A summary forwarded to someone else says nothing of its source (owner,
2026-12-01). Two small helpers: the "منبع:" line a summary opens with, and the
links that turn the times of a chapter list into jumps to that moment of the
video.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from apps.bots.common.link_router import aparat_video_id, extract_youtube_video_id

_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

# What the reader knows the source as, by the kind the bot recorded.
_KIND_LABELS = {
    "fa": {
        "youtube": "یوتیوب",
        "x_video": "ویدئوی X",
        "instagram_video": "ویدئوی اینستاگرام",
        "aparat_video": "ویدئوی آپارات",
        "voice": "ویس",
        "audio": "فایل صوتی",
        "video": "ویدئو",
        "video_note": "ویدئو",
        "document": "سند",
    },
    "en": {
        "youtube": "YouTube",
        "x_video": "X video",
        "instagram_video": "Instagram video",
        "aparat_video": "Aparat video",
        "voice": "Voice message",
        "audio": "Audio file",
        "video": "Video",
        "video_note": "Video",
        "document": "Document",
    },
}
# A time is a chapter's or moment's own only at the end of its line.
# "(1:05)" or "(1:05 – 1:40)" (a key moment's span) at the end of a line.
_TIME = re.compile(
    r"\((\d{1,2}(?::\d{2}){1,2})(\s*[–-]\s*\d{1,2}(?::\d{2}){1,2})?\)[ \t]*$",
    re.MULTILINE,
)
# Only these sources have a public address worth showing on a forwarded
# summary; a file or Drive link may be private or carry a token.
_LINK_KINDS = {"youtube", "x_video", "instagram_video", "aparat_video"}
_PUBLIC_HOSTS = {
    "x.com",
    "twitter.com",
    "mobile.twitter.com",
    "instagram.com",
    "castbox.fm",
    "aparat.com",
    "m.aparat.com",
}


def origin_url_for(url: str | None) -> str | None:
    """Public address of a link source, without tracking query; None if unknown."""
    if not url:
        return None
    video_id = extract_youtube_video_id(url)
    if video_id:
        return f"https://youtu.be/{video_id}"
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or host not in _PUBLIC_HOSTS:
        return None
    path = parsed.path.replace("(", "%28").replace(")", "%29")
    return f"https://{host}{path}"


def duration_text(seconds: object, locale: str) -> str | None:
    """Return "۳۱ دقیقه" / "1 h 20 min", or None when the length is unknown."""
    if not isinstance(seconds, int | float) or seconds <= 0:
        return None
    fa = locale.lower().startswith("fa")
    minutes = max(1, round(seconds / 60))
    hours, rest = divmod(minutes, 60)
    if fa:
        parts = []
        if hours:
            parts.append(f"{hours} ساعت")
        if rest or not hours:
            parts.append(f"{rest} دقیقه")
        return " و ".join(parts).translate(_PERSIAN_DIGITS)
    parts = []
    if hours:
        parts.append(f"{hours} h")
    if rest or not hours:
        parts.append(f"{rest} min")
    return " ".join(parts)


def source_line(
    kind: str | None,
    *,
    url: str | None,
    duration_seconds: object,
    locale: str,
) -> str | None:
    """
    Return the "منبع: ..." line, or None when the source says nothing useful.

    A link source shows its length and links to the source. A voice or file
    shows its kind and length only; no name of a sender is ever written.
    """
    language = "fa" if locale.lower().startswith("fa") else "en"
    if kind == "video" and aparat_video_id(url or ""):
        kind = "aparat_video"
    label = _KIND_LABELS[language].get((kind or "").lower())
    if not label:
        return None
    shown = label
    length = duration_text(duration_seconds, language)
    if length:
        shown = f"{label} · {length}"
    prefix = "منبع" if language == "fa" else "Source"
    link = origin_url_for(url) if (kind or "").lower() in _LINK_KINDS else None
    if link:
        return f"{prefix}: [{shown}]({link})"
    return f"{prefix}: {shown}"


def _seconds(clock: str) -> int:
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return total


def link_chapter_times(text: str, origin_url: str | None) -> str:
    """
    Make each "(m:ss)" of a chapter list a link to that moment of the video.

    Only a YouTube source has an address that takes a time; for any other
    source the times stay as they are.
    """
    if not origin_url or extract_youtube_video_id(origin_url) is None:
        return text
    base = origin_url_for(origin_url)
    return _TIME.sub(
        lambda m: (
            f"[({m.group(1)}{m.group(2) or ''})]({base}?t={_seconds(m.group(1))})"
        ),
        text,
    )
