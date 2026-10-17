"""URL classification for link handling."""

from __future__ import annotations

import re
from enum import StrEnum
from urllib.parse import parse_qs, unquote, urlparse

from utils.texttools import contains_valid_urls

YOUTUBE_PATTERN = re.compile(
    r"(?:youtube\.com|youtu\.be)",
    re.IGNORECASE,
)
X_VIDEO_PATTERN = re.compile(
    r"^/[^/]+/status/\d+(?:/|$)",
)
INSTAGRAM_VIDEO_PATTERN = re.compile(
    r"^/(?:reel|reels|p|tv|stories|share)/[^/]+(?:/|$)",
    re.IGNORECASE,
)
LINKEDIN_POST_PATTERN = re.compile(
    r"^/(?:posts|feed/update|pulse|video)/",
    re.IGNORECASE,
)
TELEGRAM_POST_PATTERN = re.compile(r"^/(?:s/)?[^/]+/\d+(?:/|$)")
GDRIVE_PATTERN = re.compile(
    r"(?:drive\.google\.com|docs\.google\.com)",
    re.IGNORECASE,
)
GDRIVE_ID_PATTERN = re.compile(
    r"drive\.google\.com/file/d/([a-zA-Z0-9_-]+)"
    r"|drive\.google\.com/open\?id=([a-zA-Z0-9_-]+)"
    r"|docs\.google\.com/\w+/d/([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)
FILE_EXT_PATTERN = re.compile(
    r"\.(pdf|png|jpe?g|gif|webp|mp3|ogg|wav|mp4|mov|avi|mkv|webm|txt|md|docx?|csv)(?:\?|$)",
    re.IGNORECASE,
)


class LinkKind(StrEnum):
    """Classification of a URL found in a user message."""

    youtube = "youtube"
    x_video = "x_video"
    social_video = "social_video"
    social_post = "social_post"
    gdrive = "gdrive"
    file = "file"
    webpage = "webpage"
    unsupported = "unsupported"


# Video/social sites we have no way to read: a plain page fetch returns an empty
# player shell, so the honest answer is "not supported", not a fake summary.
UNSUPPORTED_HOSTS = frozenset({
    "tiktok.com",
    "facebook.com",
    "fb.watch",
    "fb.com",
    "vimeo.com",
    "dailymotion.com",
    "twitch.tv",
    "aparat.com",
    "snapchat.com",
    "bilibili.com",
    "rumble.com",
})


def _host(url: str) -> str:
    return urlparse(url.strip()).netloc.lower().split(":")[0].removeprefix("www.")


def is_unsupported_link(url: str) -> bool:
    """True for sites we cannot read, and Instagram pages that are not a post/reel."""
    host = _host(url)
    if any(host == h or host.endswith(f".{h}") for h in UNSUPPORTED_HOSTS):
        return True
    if host in {"instagram.com", "instagr.am"}:
        return INSTAGRAM_VIDEO_PATTERN.search(urlparse(url.strip()).path) is None
    return False


def is_unsupported_source_error(raw_error: str | None) -> bool:
    """True when AI Toolkit reports that a social link could not be resolved.

    ``x_video_unavailable:<reason>`` (X/Instagram video not downloadable) and
    ``unsupported_url`` come from the transcribe service; the user cannot fix
    these by retrying, so they must be told the link is not supported.
    """
    value = (raw_error or "").strip().lower()
    return value.startswith(("x_video_unavailable", "unsupported_url"))


def unwrap_redirect_url(url: str) -> str:
    """Extract target URL from wrapper/redirect links (e.g. linkedin safety/go, google url)."""
    cleaned = url.strip()
    try:
        parsed = urlparse(cleaned)
        query = parse_qs(parsed.query)
        for key in ("url", "q", "target", "destination", "dest", "redirect_to"):
            if val := query.get(key):
                candidate = unquote(val[0]).strip()
                if candidate.startswith(("http://", "https://")):
                    return candidate
    except Exception:
        pass
    return cleaned


def classify_url(url: str) -> LinkKind:
    """Classify a single URL."""
    target_url = unwrap_redirect_url(url)
    if YOUTUBE_PATTERN.search(target_url):
        return LinkKind.youtube
    if is_unsupported_link(target_url):
        return LinkKind.unsupported
    if is_x_video_url(target_url):
        return LinkKind.social_post
    if is_social_video_url(target_url):
        return LinkKind.social_post
    if is_linkedin_post_url(target_url) or is_telegram_post_url(target_url):
        return LinkKind.social_post
    if GDRIVE_PATTERN.search(target_url):
        return LinkKind.gdrive
    if FILE_EXT_PATTERN.search(target_url):
        return LinkKind.file
    return LinkKind.webpage


def is_x_video_url(url: str) -> bool:
    """Return whether a URL points to a public X/Twitter status."""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    return (
        host in {"x.com", "twitter.com", "mobile.twitter.com"}
        and X_VIDEO_PATTERN.search(parsed.path) is not None
    )


def social_platform_for_url(url: str) -> str | None:
    """Return the social platform for a supported public post URL."""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    if host in {
        "x.com",
        "twitter.com",
        "mobile.twitter.com",
    } and X_VIDEO_PATTERN.search(parsed.path):
        return "x"
    if host in {"instagram.com", "instagr.am"} and INSTAGRAM_VIDEO_PATTERN.search(
        parsed.path
    ):
        return "instagram"
    if host in {"linkedin.com", "lnkd.in"} and (
        host == "lnkd.in" or LINKEDIN_POST_PATTERN.search(parsed.path)
    ):
        return "linkedin"
    if host in {"t.me", "telegram.me", "telegram.dog"} and TELEGRAM_POST_PATTERN.search(
        parsed.path
    ):
        return "telegram"
    return None


def is_linkedin_post_url(url: str) -> bool:
    """Return whether a URL points to a public LinkedIn post."""
    return social_platform_for_url(url) == "linkedin"


def is_telegram_post_url(url: str) -> bool:
    """Return whether a URL points to a public Telegram post."""
    return social_platform_for_url(url) == "telegram"


def is_social_video_url(url: str) -> bool:
    """Return whether a URL points to a supported public social video."""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    return host in {"instagram.com", "instagr.am"} and (
        INSTAGRAM_VIDEO_PATTERN.search(parsed.path) is not None
    )


def classify_urls_in_text(text_value: str) -> list[tuple[str, LinkKind]]:
    """Return (url, kind) pairs for all URLs in text."""
    urls = contains_valid_urls(text_value)
    return [(url, classify_url(url)) for url in urls]


def is_media_file_url(url: str) -> bool:
    """Return whether the URL likely points to OCR/transcribe media."""
    return classify_url(url) == LinkKind.file


def is_audio_video_url(url: str) -> bool:
    """Heuristic: extension-based audio/video detection."""
    return bool(
        re.search(
            r"\.(mp3|ogg|wav|m4a|mp4|mov|avi|mkv|webm)(?:\?|$)",
            url,
            re.IGNORECASE,
        )
    )


def extract_gdrive_file_id(url: str) -> str | None:
    """Extract a Google Drive/Docs file id from a public share URL."""
    match = GDRIVE_ID_PATTERN.search(url)
    if not match:
        return None
    return next(group for group in match.groups() if group)


def gdrive_direct_download_url(url: str) -> str:
    """Resolve a Drive share URL to its direct-download form (best effort)."""
    file_id = extract_gdrive_file_id(url)
    if not file_id:
        return url
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def extract_youtube_video_id(url: str) -> str | None:
    """Extract YouTube video ID from URL."""
    target_url = unwrap_redirect_url(url)
    parsed = urlparse(target_url)
    host = parsed.netloc.lower().removeprefix("www.")
    if host == "youtu.be":
        candidate = parsed.path.strip("/").split("/", 1)[0]
    elif host in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parsed.path == "/watch":
            candidate = parse_qs(parsed.query).get("v", [""])[0]
        else:
            parts = parsed.path.strip("/").split("/")
            candidate = (
                parts[1]
                if len(parts) >= 2 and parts[0] in {"shorts", "live", "embed", "v"}
                else ""
            )
    else:
        return None

    return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else None
