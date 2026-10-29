"""Parser for plain text, Markdown and subtitle documents."""

from __future__ import annotations

import re

from apps.bots.common.document_parsers.binary_guard import reject_executable_binary
from apps.bots.common.document_parsers.errors import DocumentParseError

# Older Persian subtitle and text files are often Windows-1256, not UTF-8.
_ARABIC_SCRIPT = re.compile(r"[؀-ۿ]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        legacy = data.decode("cp1256", errors="replace")
        letters = [c for c in legacy if c.isalpha()]
        arabic = sum(1 for c in letters if _ARABIC_SCRIPT.match(c))
        # A real Windows-1256 Persian file is mostly Arabic-script letters;
        # one stray byte in Latin text must not pass as one.
        if letters and arabic / len(letters) >= 0.3 and not _CONTROL.search(legacy):
            return legacy
        msg = f"text document is not valid UTF-8: {exc}"
        raise DocumentParseError(msg) from exc


def parse(data: bytes) -> str:
    """Decode a non-empty text document without silently garbling it."""
    reject_executable_binary(data, "text")
    if not data:
        msg = "text document is empty"
        raise DocumentParseError(msg)
    try:
        content = _decode(data)
    except UnicodeDecodeError as exc:
        msg = f"text document could not be decoded: {exc}"
        raise DocumentParseError(msg) from exc
    if not content.strip():
        msg = "text document is empty"
        raise DocumentParseError(msg)
    return content
