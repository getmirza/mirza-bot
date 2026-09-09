"""Parser and Markdown renderer for JSON documents."""

from __future__ import annotations

import json

from apps.bots.common.document_parsers.binary_guard import reject_executable_binary
from apps.bots.common.document_parsers.errors import DocumentParseError


def parse(data: bytes) -> str:
    """Parse UTF-8 JSON and render it in a readable fenced code block."""
    reject_executable_binary(data, "JSON")
    if not data:
        msg = "JSON document is empty"
        raise DocumentParseError(msg)
    try:
        decoded = data.decode("utf-8", errors="strict")
        value = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        msg = f"JSON document is invalid: {exc}"
        raise DocumentParseError(msg) from exc
    rendered = json.dumps(value, ensure_ascii=False, indent=2)
    fence = "````" if "```" in rendered else "```"
    return f"{fence}json\n{rendered}\n{fence}"
