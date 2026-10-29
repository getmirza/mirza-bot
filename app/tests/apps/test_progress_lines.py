"""Wait time up front, one live progress line, raw text as a file when long."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from apps.bots.common import actions, delivery, pricing
from apps.bots.common.progress_text import elapsed_text, page_status_text


def test_elapsed_moves_every_half_minute():
    assert elapsed_text(25) == "۳۰ ثانیه"
    assert elapsed_text(60) == "۱ دقیقه"
    assert elapsed_text(95) == "۱ دقیقه و ۳۰ ثانیه"
    assert elapsed_text(450) == "۷ دقیقه و ۳۰ ثانیه"
    assert elapsed_text(450, "en") == "7 min 30 s"


def test_page_line_has_done_elapsed_and_left():
    line = page_status_text(40, 117, 400)
    assert line == (
        "دارم صفحه‌ها رو می‌خونم: ۴۰ از ۱۱۷ · ۶ دقیقه و ۳۰ ثانیه گذشته"
        " · حدود ۱۳ دقیقه مونده"
    )
    assert "مونده" not in page_status_text(0, 117, 30)
    assert "مونده" not in page_status_text(117, 117, 900)


def test_heartbeat_shows_precise_elapsed():
    text = actions.processing_status_text(None, locale="fa", elapsed_seconds=95)
    assert text == "هنوز دارم روش کار می‌کنم؛ ۱ دقیقه و ۳۰ ثانیه گذشته."


def _pdf(pages: int) -> bytes:
    body = b"".join(b"%d 0 obj << /Type /Page >> endobj\n" % i for i in range(pages))
    return b"%PDF-1.7\n" + body + b"1 0 obj << /Type /Pages /Count 3 >> endobj\n"


def test_pdf_estimate_up_front():
    assert pricing.pdf_page_count(_pdf(117)) == 117
    assert pricing.pdf_page_count(b"PK\x03\x04 docx") is None
    line = pricing.document_estimate_line(_pdf(117), "fa")
    # 30 s + 117 x 9 s = 1083 s, rounded up to whole minutes
    assert line == "📄 ۱۱۷ صفحه | ⏳ زمان تقریبی انجام کار: حدود ۱۹ دقیقه"
    assert pricing.document_estimate_line(b"not a pdf", "fa") is None


async def test_long_raw_text_goes_as_one_md_file_on_bale():
    sent = SimpleNamespace(message_id=77)
    renderer = SimpleNamespace(
        platform="bale",
        send_document=AsyncMock(return_value=sent),
        send_text=AsyncMock(),
    )
    outcome = await delivery.deliver_plain_text(
        renderer, chat_id=1, message_id=2, text_value="متن " * 5000, user_id="u1"
    )
    assert outcome.message_ids == [77]
    kwargs = renderer.send_document.await_args.kwargs
    assert kwargs["file_name"].endswith(".md")
    assert kwargs["file_data"].decode() == "متن " * 5000
    renderer.send_text.assert_not_awaited()
