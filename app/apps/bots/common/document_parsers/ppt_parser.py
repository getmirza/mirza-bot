"""Structured Markdown extraction for PowerPoint 97-2003 (.ppt) documents."""

from __future__ import annotations

import io
import struct
from collections.abc import Iterator

import olefile

from apps.bots.common.document_parsers import pptx_parser
from apps.bots.common.document_parsers.errors import DocumentParseError

# Record types from the published format, [MS-PPT] 2.13.24.
_SLIDE_PERSIST_ATOM = 0x03F3
_TEXT_CHARS_ATOM = 0x0FA0
_TEXT_BYTES_ATOM = 0x0FA8
_SLIDE_LIST = 0x0FF0

_HEADER = struct.Struct("<HHI")
_CONTAINER_VERSION = 0xF
# What PowerPoint stores where it draws the slide number or the date.
_FIELD_PLACEHOLDER = "*"


class _Budget:
    """
    Bytes the parser may still read: the size of the stream.

    A real file has every record read at most once. A crafted one that points at
    the same records again and again would cost gigabytes or hours.
    """

    def __init__(self, size: int) -> None:
        self.left = size

    def spend(self, amount: int) -> None:
        self.left -= amount
        if self.left < 0:
            raise ValueError("records are referenced more than once")


def _records(
    data: bytes, start: int, end: int, budget: _Budget
) -> Iterator[tuple[int, int, int, int]]:
    """Yield (version and instance, type, body start, body end) of sibling records."""
    while start + _HEADER.size <= end:
        version, kind, length = _HEADER.unpack_from(data, start)
        body = start + _HEADER.size
        start = body + length
        budget.spend(_HEADER.size)
        yield version, kind, body, min(start, end)


def _record_at(data: bytes, offset: int) -> tuple[int, int]:
    """Body range of the record at ``offset``."""
    _, _, length = _HEADER.unpack_from(data, offset)
    body = offset + _HEADER.size
    return body, body + length


def _lines(data: bytes, kind: int, start: int, end: int, budget: _Budget) -> list[str]:
    """Non-empty paragraphs of a text record; none for any other record."""
    if kind in (_TEXT_CHARS_ATOM, _TEXT_BYTES_ATOM):
        budget.spend(end - start)
    if kind == _TEXT_CHARS_ATOM:
        value = data[start:end].decode("utf-16-le", errors="replace")
    elif kind == _TEXT_BYTES_ATOM:
        # Each byte is the low half of a UTF-16 unit, which is Latin-1.
        value = data[start:end].decode("latin-1")
    else:
        return []
    paragraphs = (line.strip() for line in value.replace("\v", " ").split("\r"))
    return [line for line in paragraphs if line and line != _FIELD_PLACEHOLDER]


def _text_inside(data: bytes, start: int, end: int, budget: _Budget) -> list[str]:
    """Text of every shape in a slide, however deeply it is grouped."""
    lines: list[str] = []
    for version, kind, body, stop in _records(data, start, end, budget):
        if version & 0xF == _CONTAINER_VERSION:
            lines.extend(_text_inside(data, body, stop, budget))
        else:
            lines.extend(_lines(data, kind, body, stop, budget))
    return lines


def _live_objects(
    data: bytes, edit: int, budget: _Budget
) -> tuple[int, dict[int, int]]:
    """
    Document id and the offset of each object's newest version.

    Every save may append to the file and leave old slides behind, so slides
    are found through the chain of saves, newest first, not by scanning.
    """
    document_id = 0
    offsets: dict[int, int] = {}
    seen: set[int] = set()
    while edit and edit not in seen:
        seen.add(edit)
        body, _ = _record_at(data, edit)
        # UserEditAtom: previous save, object directory, document id.
        previous, directory, reference = struct.unpack_from("<III", data, body + 8)
        document_id = document_id or reference
        position, end = _record_at(data, directory)
        while position < end:
            (entry,) = struct.unpack_from("<I", data, position)
            first, count = entry & 0xFFFFF, entry >> 20
            budget.spend(4 + 4 * count)
            values = struct.unpack_from(f"<{count}I", data, position + 4)
            for index, offset in enumerate(values, start=first):
                offsets.setdefault(index, offset)
            position += 4 + 4 * count
        edit = previous
    return document_id, offsets


def _slides(data: bytes, edit: int) -> list[list[str]]:
    """Lines of each slide, in presentation order."""
    budget = _Budget(len(data))
    document_id, offsets = _live_objects(data, edit, budget)
    slides: list[list[str]] = []
    for version, kind, body, stop in _records(
        data, *_record_at(data, offsets[document_id]), budget
    ):
        # Instance 0 lists the slides; 1 and 2 are masters and notes.
        if kind != _SLIDE_LIST or version >> 4 != 0:
            continue
        shapes: list[str] = []
        for _, item, start, end in _records(data, body, stop, budget):
            if item == _SLIDE_PERSIST_ATOM:
                if slides:
                    slides[-1].extend(shapes)
                # Titles and body text follow in this list; text boxes are
                # stored with the slide itself and go after them.
                (slide_id,) = struct.unpack_from("<I", data, start)
                slide = _record_at(data, offsets[slide_id])
                shapes = _text_inside(data, *slide, budget)
                slides.append([])
            elif slides:
                slides[-1].extend(_lines(data, item, start, end, budget))
        if slides:
            slides[-1].extend(shapes)
    return slides


def parse(data: bytes) -> str:
    """Parse a PPT into sections headed by a stable slide number."""
    if data.startswith(b"PK"):
        # A newer PPTX that was only named .ppt.
        return pptx_parser.parse(data)
    try:
        with olefile.OleFileIO(io.BytesIO(data)) as ole:
            stream = ole.openstream("PowerPoint Document").read()
            current_user = ole.openstream("Current User").read()
        # CurrentUserAtom: header, size, token, then the newest save's offset.
        (edit,) = struct.unpack_from("<I", current_user, _HEADER.size + 8)
        slides = _slides(stream, edit)
    except Exception as exc:
        msg = f"PPT document is corrupt or missing required structure: {exc}"
        raise DocumentParseError(msg) from exc
    if not any(slides):
        raise DocumentParseError("PPT document has no text")
    return "\n\n".join(
        "\n\n".join([f"## Slide {number}", *lines])
        for number, lines in enumerate(slides, start=1)
    )
