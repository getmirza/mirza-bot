# ruff: noqa: RUF001
"""«گزیده‌ی سخن»: keep only the passages that are really in the text."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# What a model adds around a copied passage, and what a chat message loses.
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
# A passage ends at a blank line, or where the next line starts a bullet.
_SPLIT = re.compile(r"\n\s*\n|\n(?=\s*(?:[-*•]|\d+[.)])\s)")
_QUOTES = "«»\"'“”"
_MARKUP = re.compile(r"[*_#>`~]")
_INVISIBLE = re.compile(r"[\u200b-\u200f\u064b-\u0652\ufeff]")
# Persian letters, digits and punctuation, as other scripts and models write them.
_LETTERS = str.maketrans(
    {
        "ي": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه",
        "،": ",", "؟": "?", "؛": ";", "…": "...", "ـ": "",
        **{ord("۰") + i: str(i) for i in range(10)},
        **{ord("٠") + i: str(i) for i in range(10)},
    }
)
_MIN_CHARS = 8


def _norm(value: str) -> str:
    """Spelling-blind form: same words, same order is what counts."""
    value = _INVISIBLE.sub("", value).translate(_LETTERS)
    return " ".join(_MARKUP.sub("", value).split()).casefold()


def verified_passages(reply: str, source: str) -> list[str]:
    """Passages of ``reply`` that are in ``source`` word for word, once each."""
    haystack = _norm(source)
    kept: list[str] = []
    seen: set[str] = set()
    for block in _SPLIT.split(reply or ""):
        piece = " ".join(_BULLET.sub("", block).split()).strip(_QUOTES + " ")
        key = _norm(piece)
        if len(key) < _MIN_CHARS or key in seen or key not in haystack:
            continue
        seen.add(key)
        kept.append(piece)
    return kept


async def verified_excerpt(reply: str, source_artifact_id: str | None) -> str | None:
    """
    Return the reply as a list of passages that are in the stored text.

    None when no passage is (the model invented or reworded them all), and
    also when the text cannot be loaded: an unchecked passage is never shown.
    """
    from apps.bots.common.models import Artifact

    try:
        artifact = await Artifact.get(str(source_artifact_id or ""))
        source = getattr(artifact, "content", "") or ""
    except Exception:  # told to the user as "nothing found"
        logger.warning("excerpt source not loaded", exc_info=True)
        return None
    if not source:
        return None
    passages = verified_passages(reply, source)
    return "\n\n".join(f"- {piece}" for piece in passages) if passages else None
