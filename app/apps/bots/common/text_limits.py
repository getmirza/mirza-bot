"""
Messenger text limits, measured the way Telegram and Bale count them.

Both platforms reject a message whose text is longer than 4096 UTF-16 code
units, and a media caption longer than 1024, after HTML/Markdown has been
turned into entities. ``len()`` counts code points, so emoji-dense text can
pass a ``len()`` check and still be rejected.
"""

from __future__ import annotations

import html
import re

TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024

_TAG_RE = re.compile(r"<[^>]+>")


class MessageTooLongError(ValueError):
    """A text could not be sent because it is longer than the platform limit."""

    def __init__(self, *, platform: str, kind: str, length: int, limit: int) -> None:
        """Record which send was refused and by how much it was over."""
        self.platform = platform
        self.kind = kind
        self.length = length
        self.limit = limit
        super().__init__(
            f"{platform} {kind} text is {length} UTF-16 units; limit is {limit}"
        )


def utf16_len(value: str) -> int:
    """Return the length Telegram and Bale count: UTF-16 code units."""
    return len(value.encode("utf-16-le")) // 2


def html_visible_text(value: str) -> str:
    """Return the text a user sees once Telegram HTML is rendered."""
    return html.unescape(_TAG_RE.sub("", value))


def _prefix_within(value: str, limit: int) -> int:
    """Return how many code points of ``value`` fit in ``limit`` UTF-16 units."""
    units = 0
    for index, char in enumerate(value):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > limit:
            return max(1, index)
    return len(value)


def split_for_limit(value: str, limit: int = TEXT_LIMIT) -> list[str]:
    """
    Split ``value`` into chunks of at most ``limit`` UTF-16 units.

    Prefers a line break, then a space, in the second half of each window, so
    words and paragraphs stay whole when possible. Never splits a code point.
    Whitespace-only chunks are dropped: messengers reject empty messages.
    """
    chunks: list[str] = []
    rest = value
    while rest:
        if utf16_len(rest) <= limit:
            chunks.append(rest)
            break
        cut = _prefix_within(rest, limit)
        window = rest[:cut]
        boundary = window.rfind("\n")
        if boundary < cut // 2:
            boundary = window.rfind(" ")
        boundary = cut if boundary < cut // 2 else boundary + 1
        chunks.append(rest[:boundary])
        rest = rest[boundary:]
    return [chunk for chunk in chunks if chunk.strip()]
