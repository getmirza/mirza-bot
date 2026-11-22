"""Stable library metadata for content sent to the bot."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from apps.bots.common.events import MessageEvent, media_source_message_id
from server.config import Settings

MAX_LEN = 80
SOURCE_URL_MAX_LEN = 2000
_CLIENT_REF = re.compile(r"^[A-Za-z0-9._:-]{8,80}$")


def library_enabled(user_id: str | None) -> bool:
    """True when ``LIBRARY_USERS`` is ``*`` or lists this user id."""
    allowed = {u.strip() for u in (Settings.library_users or "").split(",")}
    allowed.discard("")
    return "*" in allowed or bool(user_id and str(user_id) in allowed)


def library_client_ref(event: MessageEvent, bot_name: str) -> str | None:
    """
    Return ``platform:chat_id:message_id`` when it is safe.

    The message is the inbound one, except that a reply to a voice or file uses
    the message that holds the file, so the same file is one source.
    """
    del bot_name  # A user's source is independent of which Mirza bot handled it.
    message_id = media_source_message_id(event) or event.message_id
    if message_id in (None, "", "None") or event.chat_id in (None, ""):
        return None
    ref = f"{event.platform}:{event.chat_id}:{message_id}"
    return ref if _CLIENT_REF.fullmatch(ref) else None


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
