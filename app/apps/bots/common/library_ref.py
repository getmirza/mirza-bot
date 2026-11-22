"""Stable library metadata for content sent to the bot."""

from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

from apps.bots.common.events import MessageEvent, media_source_message_id
from server.config import Settings

MAX_LEN = 80
SOURCE_URL_MAX_LEN = 2000
BOT_PART_MAX = 24
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_CLIENT_REF = re.compile(r"^[A-Za-z0-9._:-]{8,80}$")


def library_enabled(user_id: str | None) -> bool:
    """True when ``LIBRARY_USERS`` is ``*`` or lists this user id."""
    allowed = {u.strip() for u in (Settings.library_users or "").split(",")}
    allowed.discard("")
    return "*" in allowed or bool(user_id and str(user_id) in allowed)


def _bot_part(bot_name: str) -> str:
    """Make a bot name safe for the reference: [A-Za-z0-9._-], at most 24 chars."""
    return _UNSAFE.sub("_", bot_name or "")[:BOT_PART_MAX]


def url_suffix(url: str) -> str:
    """Short stable id of one link, so each link of a message is its own source."""
    return hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()[:8]


def library_client_ref(
    event: MessageEvent, bot_name: str, url: str | None = None
) -> str | None:
    """
    Return ``platform:bot_name:chat_id:message_id[:url_hash]`` when it is safe.

    The message is the inbound one, except that a reply to a voice or file uses
    the message that holds the file, so the same file is one source. The bot
    name keeps two Mirza bots apart (their chat ids and message ids can meet).
    A link adds the hash of its URL: one message can carry several links.
    """
    message_id = media_source_message_id(event) or event.message_id
    if message_id in (None, "", "None", 0, "0") or event.chat_id in (None, ""):
        return None
    ref = f"{event.platform}:{_bot_part(bot_name)}:{event.chat_id}:{message_id}"
    if url:
        ref = f"{ref}:{url_suffix(url)}"
    return ref if _CLIENT_REF.fullmatch(ref) else None


def public_forward_from(value: object) -> dict[str, object] | None:
    """Return a forward source without a third person's identity."""
    if not isinstance(value, dict):
        return None
    kind = value.get("kind")
    return {"kind": kind} if kind in {"user", "hidden"} else value


def library_source_url(value: str) -> str | None:
    """Return a bounded public HTTP(S) source URL, or ``None``."""
    if not value or len(value) > SOURCE_URL_MAX_LEN:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return value
