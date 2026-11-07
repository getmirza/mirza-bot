"""
The fixed library id of a file the user sent to the bot.

The server library keeps one source per ``client_ref``. Building it from the
platform, bot, chat and the message that holds the file means a resend, a replay
or a reply to the same voice always lands on the same source. The id is only
text; building it must never break a user's job.
"""

from __future__ import annotations

import hashlib
import re

from apps.bots.common.events import MessageEvent, media_source_message_id

MAX_LEN = 80
_SAFE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")


def library_client_ref(event: MessageEvent, bot_name: str) -> str | None:
    """Return the stable library id for the file in ``event``, or None."""
    message_id = media_source_message_id(event)
    if not message_id or message_id == "None" or event.chat_id in (None, ""):
        return None
    parts = [str(event.platform), str(bot_name), str(event.chat_id), message_id]
    ref = "bot:" + ":".join(parts)
    if len(ref) <= MAX_LEN and all(_SAFE.match(part) for part in parts):
        return ref
    # Odd characters or long names: a hash keeps different files apart.
    digest = hashlib.sha256("|".join(parts).encode()).hexdigest()[:40]
    return f"bot:h:{digest}"
