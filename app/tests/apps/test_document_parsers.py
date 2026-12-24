"""Coverage for safe raw-text and Office document ingestion."""

from __future__ import annotations

import gzip
import io
import struct
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches

from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.document_parsers import (
    SUPPORTED_EXTENSIONS,
    DocumentParseError,
    parse_document,
    ppt_parser,
)
from apps.bots.common.events import FileRef, MessageEvent, Sender
from apps.bots.common.files import handle_file_event
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities


def _docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("Before the table")
    document.add_heading("درس فارسی", level=1)
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "نام"
    table.cell(0, 1).text = "مقدار"
    table.cell(1, 0).text = "الف|ب"
    table.cell(1, 1).text = "۱۲۳"
    document.add_paragraph("بعد از جدول")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _pptx_bytes() -> bytes:
    presentation = Presentation()
    blank = presentation.slide_layouts[6]
    first = presentation.slides.add_slide(blank)
    first.shapes.add_textbox(
        Inches(1), Inches(1), Inches(4), Inches(1)
    ).text = "First slide text"
    second = presentation.slides.add_slide(blank)
    second.shapes.add_textbox(
        Inches(1), Inches(1), Inches(4), Inches(1)
    ).text = "متن اسلاید دوم"
    output = io.BytesIO()
    presentation.save(output)
    return output.getvalue()


def _ppt_bytes() -> bytes:
    """Made-up PowerPoint 97 slides, saved by LibreOffice (no library writes them)."""
    fixture = Path(__file__).parents[1] / "fixtures" / "slides.ppt.gz"
    return gzip.decompress(fixture.read_bytes())


def _xlsx_bytes() -> bytes:
    workbook = Workbook()
    first = workbook.active
    first.title = "اول"
    first.append(["نام", "امتیاز"])
    first.append(["علی", 20])
    second = workbook.create_sheet("Second")
    second.append(["Item", "Count"])
    second.append(["Books", 3])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    ("extension", "data"),
    [
        ("txt", "سلام از متن".encode()),
        ("md", "# عنوان فارسی".encode()),
        ("markdown", "**متن**".encode()),
        ("json", '{"name": "علی", "items": [1, 2]}'.encode()),
        ("csv", b"Name,Note\nAli,hello|world\n"),
        ("docx", _docx_bytes()),
        ("ppt", _ppt_bytes()),
        ("pptx", _pptx_bytes()),
        ("xlsx", _xlsx_bytes()),
    ],
)
def test_each_supported_extension_parses_to_markdown(
    extension: str, data: bytes
) -> None:
    result = parse_document(data, extension)
    assert result


def test_json_is_rendered_as_fenced_json() -> None:
    result = parse_document(b'{"answer": true, "items": [1, 2]}', "json")
    assert result.startswith("```json\n")
    assert '"answer": true' in result
    assert '"items": [\n' in result


def test_csv_is_rendered_as_escaped_markdown_table() -> None:
    result = parse_document(b"Name,Note\nAli,hello|world\n", "csv")
    assert "| Name | Note |" in result
    assert "| --- | --- |" in result
    assert "| Ali | hello\\|world |" in result


def test_docx_preserves_order_headings_tables_and_unicode() -> None:
    result = parse_document(_docx_bytes(), "docx")
    assert "# درس فارسی" in result
    assert "| نام | مقدار |" in result
    assert "| الف\\|ب | ۱۲۳ |" in result
    assert "درس فارسی" in result
    assert result.index("Before the table") < result.index("# درس فارسی")
    assert result.index("# درس فارسی") < result.index("| نام | مقدار |")
    assert result.index("| نام | مقدار |") < result.index("بعد از جدول")


def test_pptx_keeps_multiple_slides_distinguishable() -> None:
    result = parse_document(_pptx_bytes(), "pptx")
    first_heading = result.index("## Slide 1")
    second_heading = result.index("## Slide 2")
    assert first_heading < result.index("First slide text") < second_heading
    assert second_heading < result.index("متن اسلاید دوم")


def test_ppt_keeps_slides_text_boxes_and_groups_in_order() -> None:
    # MIRZA-BOT-2A: a .ppt went to page reading and came back empty.
    assert parse_document(_ppt_bytes(), "ppt").split("\n\n") == [
        "## Slide 1",
        "Amino acids",
        "First point",
        "Second point",
        "Free text box",
        "## Slide 2",
        "متن اسلاید دوم",
        "Grouped text",
    ]


def test_pptx_named_ppt_is_still_read() -> None:
    assert "First slide text" in parse_document(_pptx_bytes(), "ppt")


def test_truncated_ppt_is_rejected() -> None:
    with pytest.raises(DocumentParseError, match="PPT"):
        parse_document(_ppt_bytes()[:4096], "ppt")


def test_xlsx_keeps_multiple_sheets_distinguishable() -> None:
    result = parse_document(_xlsx_bytes(), "xlsx")
    first_heading = result.index("## اول")
    second_heading = result.index("## Second")
    assert first_heading < result.index("علی") < second_heading
    assert second_heading < result.index("Books")


def test_xlsx_header_row_with_blank_first_cell_stays_aligned() -> None:
    """
    A header row with a blank leading cell must not shift data columns.

    Real spreadsheets commonly have an unlabeled first column (e.g. a
    manual row-index) with actual values below it. openpyxl's read-only
    iter_rows sizes each row's tuple to *that row's own* populated
    cells when min_col/max_col aren't given -- a shorter header tuple
    then silently shifts every data value one column left of its real
    header. Column B's header must line up with column B's data.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "تراکنش"
    # Column A header intentionally left blank; data below it is not.
    sheet.cell(row=1, column=2, value="تاریخ")
    sheet.cell(row=1, column=3, value="نوع")
    sheet.cell(row=2, column=1, value=1)
    sheet.cell(row=2, column=2, value="2026-02-18")
    sheet.cell(row=2, column=3, value="CREDIT")
    output = io.BytesIO()
    workbook.save(output)

    result = parse_document(output.getvalue(), "xlsx")

    header_line = next(line for line in result.splitlines() if "تاریخ" in line)
    data_line = next(line for line in result.splitlines() if "CREDIT" in line)
    header_cells = [c.strip() for c in header_line.strip("|").split("|")]
    data_cells = [c.strip() for c in data_line.strip("|").split("|")]
    assert len(header_cells) == len(data_cells)
    assert header_cells[1] == "تاریخ"
    assert data_cells[1] == "2026-02-18"
    assert header_cells[2] == "نوع"
    assert data_cells[2] == "CREDIT"


@pytest.mark.parametrize("extension", ["txt", "md", "markdown", "json", "csv"])
def test_empty_utf8_text_documents_are_rejected(extension: str) -> None:
    with pytest.raises(DocumentParseError):
        parse_document(b"", extension)


@pytest.mark.parametrize("extension", ["txt", "md", "markdown"])
def test_invalid_utf8_text_is_rejected(extension: str) -> None:
    with pytest.raises(DocumentParseError, match="UTF-8"):
        parse_document(b"valid prefix\xff", extension)


@pytest.mark.parametrize("signature", [b"MZ", b"\x7fELF", b"\xfe\xed\xfa\xce"])
def test_executable_magic_is_rejected_before_text_decode(signature: bytes) -> None:
    with pytest.raises(DocumentParseError, match="executable"):
        parse_document(signature + b"not text", "txt")


def _record(kind: int, body: bytes, version: int = 0) -> bytes:
    return struct.pack("<HHI", version, kind, len(body)) + body


def _crafted_ppt(*, references: int, edits: int) -> tuple[bytes, int]:
    """Build a stream that references one slide or one directory many times."""
    slide = _record(0x03EE, _record(0x0FA8, b"x" * 1000), 0xF)
    persist = _record(0x03F3, struct.pack("<I", 2)) * references
    document = _record(0x03E8, _record(0x0FF0, persist, 0xF), 0xF)
    directory = _record(0x1772, struct.pack("<I500I", (500 << 20) | 1, len(slide), *([0] * 499)))
    stream = slide + document + directory
    where = len(slide) + len(document)
    previous = 0
    for _ in range(edits):
        current = len(stream)
        atom = struct.pack("<IIIII", 0, 0, previous, where, 1)
        stream += _record(0x0FF5, atom)
        previous = current
    return stream, previous


@pytest.mark.parametrize(("references", "edits"), [(500, 1), (1, 5000)])
def test_ppt_that_repeats_its_own_records_is_refused(
    references: int, edits: int
) -> None:
    # A small file must not make the bot build gigabytes or loop for hours.
    stream, newest = _crafted_ppt(references=references, edits=edits)
    with pytest.raises(ValueError, match="more than once"):
        ppt_parser._slides(stream, newest)


def test_ppt_crafted_once_is_read() -> None:
    stream, newest = _crafted_ppt(references=1, edits=1)
    assert ppt_parser._slides(stream, newest) == [["x" * 1000]]


@pytest.mark.parametrize("extension", ["docx", "ppt", "pptx", "xlsx"])
def test_corrupt_office_bytes_are_rejected(extension: str) -> None:
    with pytest.raises(DocumentParseError):
        parse_document(b"not a zip archive", extension)


def test_docx_zip_missing_document_xml_is_rejected() -> None:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types />")
    with pytest.raises(DocumentParseError, match="DOCX"):
        parse_document(output.getvalue(), "docx")


def test_unknown_extension_is_rejected() -> None:
    with pytest.raises(DocumentParseError, match="Unsupported"):
        parse_document(b"text", "pdf")


def _ctx(renderer: object) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


@pytest.mark.asyncio
async def test_persian_filename_is_preserved_in_artifact_metadata() -> None:
    renderer = AsyncMock()
    filename = "درس-اول.md"
    renderer.download_attached_file.return_value = ("متن فارسی".encode(), filename)
    event = MessageEvent(
        platform="telegram",
        chat_id=10,
        message_id=20,
        sender=Sender(id="sender"),
        content_type="document",
        file=FileRef(file_id="file-1", file_name=filename),
    )
    artifact = AsyncMock()
    with (
        patch("apps.bots.common.files.context.store_message", AsyncMock()),
        patch("apps.bots.common.files.context.store_artifact_message", artifact),
        patch(
            "apps.bots.common.files.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=21)),
        ),
    ):
        await handle_file_event(
            event=event,
            ctx=_ctx(renderer),
            user_id="user-1",
            locale="fa",
            response_message_id=21,
        )
    kwargs = artifact.await_args.kwargs
    assert kwargs["original_name"] == filename
    assert kwargs["base_name"] == "درس-اول"


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", sorted(SUPPORTED_EXTENSIONS))
async def test_supported_documents_never_enter_media_flow(extension: str) -> None:
    renderer = AsyncMock()
    renderer.download_attached_file.return_value = (b"ignored", f"file.{extension}")
    event = MessageEvent(
        platform="telegram",
        chat_id=10,
        message_id=20,
        sender=Sender(id="sender"),
        content_type="document",
        file=FileRef(file_id="file-1", file_name=f"file.{extension}"),
    )
    media_submit = AsyncMock()
    with (
        patch("apps.bots.common.files.parse_document", return_value="parsed"),
        patch("apps.bots.common.files.context.store_message", AsyncMock()),
        patch(
            "apps.bots.common.files.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome()),
        ),
        patch("apps.bots.common.files.media_flow.submit_file_bytes", media_submit),
    ):
        await handle_file_event(
            event=event,
            ctx=_ctx(renderer),
            user_id="user-1",
            locale="fa",
            response_message_id=21,
        )
    media_submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_ppt_text_is_delivered_without_page_reading() -> None:
    renderer = AsyncMock()
    renderer.download_attached_file.return_value = (_ppt_bytes(), "Proteins.ppt")
    event = MessageEvent(
        platform="telegram",
        chat_id=10,
        message_id=20,
        sender=Sender(id="sender"),
        content_type="document",
        file=FileRef(file_id="file-1", file_name="Proteins.ppt"),
    )
    media_submit = AsyncMock()
    deliver = AsyncMock(return_value=DeliveryOutcome())
    with (
        patch("apps.bots.common.files.context.store_message", AsyncMock()),
        patch("apps.bots.common.files.deliver_md_result", deliver),
        patch("apps.bots.common.files.media_flow.submit_file_bytes", media_submit),
    ):
        await handle_file_event(
            event=event,
            ctx=_ctx(renderer),
            user_id="user-1",
            locale="fa",
            response_message_id=21,
        )
    media_submit.assert_not_awaited()
    assert "متن اسلاید دوم" in deliver.await_args.kwargs["result"]


@pytest.mark.asyncio
async def test_document_parse_error_is_reported_without_falling_back_to_ocr() -> None:
    renderer = AsyncMock()
    renderer.download_attached_file.return_value = (b"bad", "bad.txt")
    event = MessageEvent(
        platform="telegram",
        chat_id=10,
        message_id=20,
        sender=Sender(id="sender"),
        content_type="document",
        file=FileRef(file_id="file-1", file_name="bad.txt"),
    )
    media_submit = AsyncMock()
    with (
        patch(
            "apps.bots.common.files.parse_document",
            side_effect=DocumentParseError("bad text"),
        ),
        patch("apps.bots.common.files.media_flow.submit_file_bytes", media_submit),
    ):
        await handle_file_event(
            event=event,
            ctx=_ctx(renderer),
            user_id="user-1",
            locale="en",
            response_message_id=21,
        )
    renderer.send_text.assert_awaited_once()
    media_submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_document_file_still_uses_media_flow() -> None:
    renderer = AsyncMock()
    renderer.download_attached_file.return_value = (b"jpeg", "photo.jpg")
    event = MessageEvent(
        platform="telegram",
        chat_id=10,
        message_id=20,
        sender=Sender(id="sender"),
        content_type="photo",
        file=FileRef(file_id="file-1", file_name="photo.jpg"),
    )
    media_submit = AsyncMock(return_value="task-1")
    with patch("apps.bots.common.files.media_flow.submit_file_bytes", media_submit):
        await handle_file_event(
            event=event,
            ctx=_ctx(renderer),
            user_id="user-1",
            locale="fa",
            response_message_id=21,
        )
    media_submit.assert_awaited_once()
    assert media_submit.await_args.kwargs["file_name"] == "photo.jpg"
