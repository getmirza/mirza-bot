"""Short topical titles for delivered result files."""

from __future__ import annotations

import logging
import re

from apps.ai.clients import CompletionClient
from server.config import Settings

logger = logging.getLogger(__name__)

_TITLE_INPUT_CHARS = 3000
_MAX_TITLE_WORDS = 8
_MAX_TITLE_CHARS = 80
_H1_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$")
_QUOTES = "\"'«»“”‘’`"


def _clean_title(raw: str) -> str | None:
    """Normalize a model answer to one short, filename-friendly line."""
    line = next((item for item in raw.splitlines() if item.strip()), "")
    line = re.sub(r"^(?:title|عنوان)\s*[:：]\s*", "", line.strip(), flags=re.I)
    line = line.strip().lstrip("#").strip(_QUOTES + " .،,:;؛!؟?-")
    words = line.split()
    if not words:
        return None
    return " ".join(words[:_MAX_TITLE_WORDS])[:_MAX_TITLE_CHARS].strip() or None


def document_h1_title(content: str) -> str | None:
    """Return the document's own short H1 title when it opens with one."""
    for line in content.splitlines():
        if not line.strip():
            continue
        match = _H1_RE.match(line.strip())
        if match and len(match.group(1).split()) <= _MAX_TITLE_WORDS:
            return _clean_title(match.group(1))
        return None
    return None


async def suggest_result_title(
    content: str,
    *,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> str | None:
    """
    Return a short topical title for a result, or ``None``.

    Replaces naming a file after its first three words ("دیشب با یکی.md")
    -- reported by a user on 2026-10-05. A document that already opens with
    a short H1 keeps it; otherwise a light model names the topic.
    """
    if not content.strip():
        return None
    if title := document_h1_title(content):
        return title
    messages = [
        {
            "role": "system",
            "content": (
                "Write a short title (2-6 words) that names the topic of the "
                "text, in the same language as the text. It becomes a file "
                "name. Do not copy the opening words. Return only the title."
            ),
        },
        {"role": "user", "content": content[:_TITLE_INPUT_CHARS]},
    ]
    try:
        response = await CompletionClient.complete(
            messages,
            model=Settings.title_model,
            user_id=user_id,
            workspace_id=workspace_id,
            audit_source="result_title",
        )
    except Exception:
        logger.exception("Result title generation failed")
        return None
    return _clean_title(response or "")
