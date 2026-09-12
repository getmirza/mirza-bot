from unittest.mock import AsyncMock

import pytest

from apps.bots.common import delivery
from apps.bots.common.media_flow import detailed_source_type


def test_detailed_source_type_keeps_real_file_kind() -> None:
    assert detailed_source_type("document", file_name="recording.pdf") == "pdf"
    assert detailed_source_type("audio", file_name="lecture.mp3") == "mp3"
    assert detailed_source_type("youtube") == "youtube"


@pytest.mark.asyncio
async def test_bale_uses_docx_for_file_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    docx_delivery = AsyncMock(return_value=delivery.DeliveryOutcome(current_format="docx"))
    monkeypatch.setattr(delivery, "deliver_docx_first_result", docx_delivery)

    class BaleRenderer:
        platform = "bale"

    outcome = await delivery.deliver_result(
        BaleRenderer(),
        chat_id="chat",
        message_id="message",
        result="# نتیجه\n" + ("متن بلند " * 700),
        content_type="youtube",
    )

    assert outcome.current_format == "docx"
    assert docx_delivery.await_count == 1
    assert docx_delivery.await_args.kwargs["fallback_to_markdown"] is True


@pytest.mark.asyncio
async def test_bale_keeps_short_result_in_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    docx_delivery = AsyncMock()
    monkeypatch.setattr(delivery, "deliver_docx_first_result", docx_delivery)

    class Message:
        id = "result-message"

    class BaleRenderer:
        platform = "bale"
        send_inline_text = AsyncMock(return_value=Message())

    outcome = await delivery.deliver_result(
        BaleRenderer(),
        chat_id="chat",
        message_id="message",
        result="# نتیجه\nخلاصهٔ کوتاه آماده است.",
        content_type="youtube",
    )

    assert outcome.current_format == "md"
    assert docx_delivery.await_count == 0
