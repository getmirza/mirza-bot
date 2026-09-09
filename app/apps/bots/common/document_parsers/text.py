"""Parser for UTF-8 plain text and Markdown documents."""

from __future__ import annotations

from apps.bots.common.document_parsers.binary_guard import reject_executable_binary
from apps.bots.common.document_parsers.errors import DocumentParseError


def parse(data: bytes) -> str:
    """Decode a non-empty UTF-8 text document without lossy replacement."""
    reject_executable_binary(data, "text")
    if not data:
        msg = "text document is empty"
        raise DocumentParseError(msg)
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        msg = f"text document is not valid UTF-8: {exc}"
        raise DocumentParseError(msg) from exc
