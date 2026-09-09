"""Structured Markdown extraction for PowerPoint documents."""

from __future__ import annotations

import io

from pptx import Presentation

from apps.bots.common.document_parsers.errors import DocumentParseError


def parse(data: bytes) -> str:
    """Parse a PPTX into sections headed by a stable slide number."""
    try:
        presentation = Presentation(io.BytesIO(data))
        slides: list[str] = []
        for number, slide in enumerate(presentation.slides, start=1):
            lines = [f"## Slide {number}"]
            for shape in slide.shapes:
                if not shape.has_text_frame:
                    continue
                for paragraph in shape.text_frame.paragraphs:
                    value = paragraph.text.strip()
                    if value:
                        lines.append(value)
            slides.append("\n\n".join(lines))
        return "\n\n".join(slides)
    except Exception as exc:
        msg = f"PPTX document is corrupt or missing required structure: {exc}"
        raise DocumentParseError(msg) from exc
