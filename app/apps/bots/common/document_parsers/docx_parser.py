"""Structured Markdown extraction for Word documents."""

from __future__ import annotations

import io

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph

from apps.bots.common.document_parsers.errors import DocumentParseError
from apps.bots.common.document_parsers.markdown import render_table

_HEADING_STYLES = {f"Heading {level}": "#" * level for level in range(1, 7)}


def _render_paragraph(paragraph: Paragraph) -> str:
    text = paragraph.text.strip()
    if not text:
        return ""
    marker = _HEADING_STYLES.get(paragraph.style.name if paragraph.style else "")
    return f"{marker} {text}" if marker else text


def _render_docx_table(table: Table) -> str:
    return render_table(
        [cell.text.strip() for cell in row.cells] for row in table.rows
    )


def parse(data: bytes) -> str:
    """Parse a DOCX while preserving paragraph/table document order."""
    try:
        document = Document(io.BytesIO(data))
        blocks: list[str] = []
        for child in document.element.body.iterchildren():
            if child.tag.endswith("}p"):
                rendered = _render_paragraph(Paragraph(child, document))
            elif child.tag.endswith("}tbl"):
                rendered = _render_docx_table(Table(child, document))
            else:
                continue
            if rendered:
                blocks.append(rendered)
        return "\n\n".join(blocks)
    except Exception as exc:
        msg = f"DOCX document is corrupt or missing required structure: {exc}"
        raise DocumentParseError(msg) from exc
