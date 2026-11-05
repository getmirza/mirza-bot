"""
Tell a real file name from a machine-made one.

Owner's rule (2026-10-31): every delivered file has a real title. A name the
user chose ("جلسه با تیم فروش.m4a", a YouTube or page title) is kept. A name a
phone, messenger or our own code made up ("1_29557804516.mp3", "voice.ogg",
"VID-20190806-WA0007.mp4", "ضبط 2026-10-31 15.10") is replaced by a title
built from the content.

The Qalam Android app uses the same cases, so keep both lists in step.
"""

from __future__ import annotations

import re

# A trailing ".ext": short, ASCII, with at least one letter ("15.10" stays).
_EXTENSION_RE = re.compile(r"\.([A-Za-z0-9]{1,5})$")
# Words are split on anything that is not a letter or a digit (any script).
_TOKEN_SPLIT_RE = re.compile(r"[\W_]+")
_HEX_RE = re.compile(r"[0-9a-fA-F]+")

# Camera, phone and messenger names: the rest of the name is a date or a
# counter even when it holds a word ("Screenshot_20261031_Chrome").
_MACHINE_PREFIXES = frozenset({
    "aud",
    "dsc",
    "img",
    "mvimg",
    "ptt",
    "pxl",
    "screenshot",
    "vid",
    "whatsapp",
})

# Words that say what kind of file it is, not what it is about. A name made
# only of these, numbers and ids is machine-made ("New Recording 12").
_GENERIC_WORDS_RAW = {
    # English
    "animation",
    "at",
    "attachment",
    "aud",
    "audio",
    "bale",
    "cam",
    "camera",
    "clip",
    "copy",
    "doc",
    "docs",
    "document",
    "download",
    "eitaa",
    "file",
    "image",
    "img",
    "media",
    "memo",
    "message",
    "new",
    "note",
    "output",
    "photo",
    "ptt",
    "rec",
    "record",
    "recording",
    "result",
    "rubika",
    "scan",
    "screen",
    "sound",
    "sticker",
    "summary",
    "telegram",
    "track",
    "transcript",
    "translation",
    "untitled",
    "vid",
    "video",
    "voice",
    "webpage",
    "youtube",
    # File extensions left inside a stem ("audio.mp3.mp3").
    "aac",
    "flac",
    "jpeg",
    "jpg",
    "m4a",
    "md",
    "mov",
    "mp3",
    "mp4",
    "oga",
    "ogg",
    "opus",
    "pdf",
    "png",
    "txt",
    "wav",
    "webm",
    "webp",
    # Persian ("ضبط" is our own default: "ضبط 2026-10-31 15.10").
    "بدون",
    "بی‌نام",
    "پیام",
    "تصویر",
    "جدید",
    "سند",
    "صدا",
    "صوت",
    "صوتی",
    "ضبط",
    "عکس",
    "عنوان",
    "فایل",
    "فیلم",
    "ویدئو",
    "ویدیو",
    "ویس",
    # Our own action prefixes ("جزوه-voice"), see actions._ACTION_FILE_PREFIXES.
    "آزمون",
    "پاک‌نویس",
    "ترجمه",
    "جزوه",
    "خلاصه",
    "صورت‌جلسه",
    "cleaned",
    "minutes",
    "quiz",
}
# Matched with the half-space removed, like the names (see is_meaningful_name).
_GENERIC_WORDS = frozenset(word.replace("\u200c", "") for word in _GENERIC_WORDS_RAW)


def _strip_extension(name: str) -> str:
    match = _EXTENSION_RE.search(name)
    if match and any(ch.isalpha() for ch in match.group(1)):
        return name[: match.start()]
    return name


def _is_machine_token(token: str) -> bool:
    """Return True for numbers, counters and random ids ("WA0007", "360p")."""
    letters = sum(ch.isalpha() for ch in token)
    digits = sum(ch.isdigit() for ch in token)
    if letters == 0:
        return True
    if digits and letters <= 3:
        return True
    if digits and token.isascii() and len(token) >= 10:
        return True
    return bool(digits and len(token) >= 8 and _HEX_RE.fullmatch(token))


def is_meaningful_name(name: str | None) -> bool:
    """
    Return True when ``name`` is a real title someone chose.

    False for: empty names; only digits, dates, times or separators; phone,
    camera and messenger names (``IMG_…``, ``VID_…``, ``Screenshot…``,
    ``WhatsApp Audio …``, ``voice_…``, ``Recording 12``); UUIDs and random
    ids; our own ``ضبط YYYY-MM-DD HH.MM``; and names with fewer than two
    letters once those parts are removed.
    """
    stem = _strip_extension((name or "").strip()).strip()
    # Persian half-space (ZWNJ) joins one word ("پاک‌نویس"); drop it so the
    # split below does not cut the word in two.
    stem = stem.replace("‌", "")
    tokens = [token for token in _TOKEN_SPLIT_RE.split(stem) if token]
    if not tokens:
        return False
    if tokens[0].lower() in _MACHINE_PREFIXES:
        return False
    words = [
        token
        for token in tokens
        if not _is_machine_token(token) and token.lower() not in _GENERIC_WORDS
    ]
    return sum(ch.isalpha() for word in words for ch in word) >= 2
