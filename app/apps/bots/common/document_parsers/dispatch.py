"""Dispatch supported raw documents to format-specific parsers."""

from __future__ import annotations

from collections.abc import Callable

from apps.bots.common.document_parsers import (
    csv_parser,
    docx_parser,
    json_parser,
    ppt_parser,
    pptx_parser,
    text,
    xlsx_parser,
)
from apps.bots.common.document_parsers.errors import DocumentParseError

# Plain-text formats are read as they are. Before subtitles were listed here,
# an .srt went to OCR, came back empty and the user saw an error.
TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {"txt", "md", "markdown", "srt", "vtt", "ass", "ssa", "log", "tsv"}
)
SUPPORTED_EXTENSIONS: frozenset[str] = TEXT_EXTENSIONS | {
    "json",
    "csv",
    "docx",
    "ppt",
    "pptx",
    "xlsx",
}

_PARSERS: dict[str, Callable[[bytes], str]] = {
    **dict.fromkeys(TEXT_EXTENSIONS, text.parse),
    "json": json_parser.parse,
    "csv": csv_parser.parse,
    "docx": docx_parser.parse,
    "ppt": ppt_parser.parse,
    "pptx": pptx_parser.parse,
    "xlsx": xlsx_parser.parse,
}


def parse_document(data: bytes, extension: str) -> str:
    """Parse a supported document extension into Markdown."""
    normalized = extension.lower()
    try:
        parser = _PARSERS[normalized]
    except KeyError as exc:
        msg = f"Unsupported document extension: {extension}"
        raise DocumentParseError(msg) from exc
    return parser(data)
