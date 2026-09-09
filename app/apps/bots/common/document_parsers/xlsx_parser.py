"""Structured Markdown extraction for Excel workbooks."""

from __future__ import annotations

import io

from openpyxl import load_workbook

from apps.bots.common.document_parsers.errors import DocumentParseError
from apps.bots.common.document_parsers.markdown import render_table


def parse(data: bytes) -> str:
    """Parse an XLSX in read-only mode and render each sheet separately."""
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            sheets: list[str] = []
            for sheet_name in workbook.sheetnames:
                worksheet = workbook[sheet_name]
                # Bound to the sheet's actual column range explicitly.
                # Without min_col/max_col, openpyxl's read-only iter_rows
                # sizes each row's tuple to *that row's own* populated
                # cells -- a header row whose first column is blank (very
                # common in real spreadsheets) then yields a shorter tuple
                # than the data rows below it, silently shifting every
                # value one column left of its real header.
                table = render_table(
                    worksheet.iter_rows(
                        min_col=1,
                        max_col=worksheet.max_column,
                        values_only=True,
                    )
                )
                section = f"## {sheet_name}"
                if table:
                    section = f"{section}\n\n{table}"
                sheets.append(section)
            return "\n\n".join(sheets)
        finally:
            workbook.close()
    except Exception as exc:
        msg = f"XLSX document is corrupt or missing required structure: {exc}"
        raise DocumentParseError(msg) from exc
