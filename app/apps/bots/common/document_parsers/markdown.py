"""Shared Markdown rendering helpers for structured documents."""

from __future__ import annotations

from collections.abc import Iterable, Sequence


def escape_table_cell(value: object | None) -> str:
    """Return a value safe for use inside a Markdown table cell."""
    if value is None:
        return ""
    return str(value).replace("\r\n", "<br>").replace("\n", "<br>").replace("|", "\\|")


def render_table(rows: Iterable[Sequence[object | None]]) -> str:
    """Render rows as a Markdown table, using the first row as its header."""
    iterator = iter(rows)
    try:
        header = next(iterator)
    except StopIteration:
        return ""

    rendered_rows = [[escape_table_cell(cell) for cell in header]]
    rendered_rows.extend(
        [escape_table_cell(cell) for cell in row] for row in iterator
    )
    column_count = max((len(row) for row in rendered_rows), default=0)
    if column_count == 0:
        column_count = 1
    normalized = [row + [""] * (column_count - len(row)) for row in rendered_rows]
    header_line = "| " + " | ".join(normalized[0]) + " |"
    separator = "| " + " | ".join(["---"] * column_count) + " |"
    body = ["| " + " | ".join(row) + " |" for row in normalized[1:]]
    return "\n".join([header_line, separator, *body])
