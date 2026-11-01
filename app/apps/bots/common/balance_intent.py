# ruff: file-ignore[ambiguous-unicode-character-string, split-static-string]
# (Persian letters look like Latin ones to RUF001; word lists are kept as plain
# split strings because they read better than long list literals.)
"""
Detect a plain-language balance question in free chat.

The coin balance is owned by Mirza itself, so such a question must never reach
the chat model (it cannot see the balance and would claim it has no access).
The check is deliberately strict: a message counts only when every word is
either a balance topic word or a harmless filler word, so questions such as
"سکه چیه؟" or "موجودی انبار چقدره" keep going to the chat model.
"""

from __future__ import annotations

import re

# Words that name the balance. A message needs at least one of them.
_TOPICS = ("سکه", "اعتبار", "موجودی", "بدهی", "بدهکار")
# Topic words that are clear enough alone, e.g. «موجودی» or «اعتبارم؟».
_STRONG_TOPICS = ("اعتبار", "موجودی", "بدهی", "بدهکار")
# Endings glued to a topic word: «اعتبارم», «سکه‌هام», «موجودیمو».
_SUFFIXES = {"", "م", "ام", "ها", "هام", "هامو", "مو", "هامم"}
# Words that may surround a topic word without changing the meaning.
_FILLERS = frozenset(
    "چقدر چقدره چند چنده چندتا تعداد میزان مقدار دارم من ام م هام هامو های مو "
    "هست هستش است الان لطفا ببینم بگو بگید بگین بدونم می خوام میخوام نشون بده "
    "بهم به مونده مانده باقی باقیمونده باقیمانده کل حساب حسابم اکانت کیف پول "
    "پولم الآن فعلی فعلا رو تا".split()
)
# Words that show the user asks about their own quantity (needed with «سکه»).
_QUANTITY_MARKERS = frozenset(
    "چقدر چقدره چند چنده چندتا تعداد دارم هام هامو ام م من".split()
)

_CHAR_FIXES = str.maketrans({"ي": "ی", "ك": "ک", "ۀ": "ه", "‌": " "})
_PUNCTUATION = re.compile(r"[؟?!.,،:;()«»\"'~…\-]+")


def _tokens(text_value: str) -> list[str]:
    cleaned = _PUNCTUATION.sub(" ", text_value.translate(_CHAR_FIXES))
    return cleaned.split()


def _topic_of(token: str) -> str | None:
    for topic in _TOPICS:
        if token.startswith(topic) and token[len(topic) :] in _SUFFIXES:
            return topic
    return None


def is_balance_question(text_value: str) -> bool:
    """Return True when the whole message just asks for the user's balance."""
    tokens = _tokens(text_value)
    if not tokens or len(tokens) > 8:
        return False
    topics: list[str] = []
    for token in tokens:
        topic = _topic_of(token)
        if topic:
            topics.append(topic)
        elif token not in _FILLERS:
            return False
    if not topics:
        return False
    if any(topic in _STRONG_TOPICS for topic in topics):
        return True
    # A bare «سکه» is ambiguous; it needs a "how many / mine" marker.
    return any(token in _QUANTITY_MARKERS for token in tokens)
