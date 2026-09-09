"""Parser and Markdown renderer for UTF-8 CSV documents."""

from __future__ import annotations

import csv
import io

from apps.bots.common.document_parsers.binary_guard import reject_executable_binary
from apps.bots.common.document_parsers.errors import DocumentParseError
from apps.bots.common.document_parsers.markdown import render_table


def parse(data: bytes) -> str:
    """Parse a non-empty UTF-8 CSV document as a Markdown table."""
    reject_executable_binary(data, "CSV")
    if not data:
        msg = "CSV document is empty"
        raise DocumentParseError(msg)
    try:
        decoded = data.decode("utf-8", errors="strict")
        rows = list(csv.reader(io.StringIO(decoded, newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as exc:
        msg = f"CSV document is invalid: {exc}"
        raise DocumentParseError(msg) from exc
    if not rows or not any(any(cell.strip() for cell in row) for row in rows):
        msg = "CSV document has no rows"
        raise DocumentParseError(msg)
    return render_table(rows)
