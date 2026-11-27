"""
Rich text first on Telegram; a file only above the limit or after a failed rich send.

Contract: delivery. Two production results (10.8 KB and 25 KB) timed out on
every rich attempt and never reached the user; a timeout now falls back.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import delivery_ledger as ledger
from apps.bots.common import delivery, feedback_cases
from apps.bots.common.models import TaskDelivery

PYROGRAM_TIMEOUT = TimeoutError(
    'Failed to invoke "messages.SendMessage" after 10 retries'
)


@pytest.fixture(autouse=True)
async def clean(db):
    await TaskDelivery.delete_all()
    yield
    await TaskDelivery.delete_all()


class Renderer:
    platform = "telegram"

    def __init__(self, rich_error: BaseException | None = None) -> None:
        self.rich_error = rich_error
        self.rich: list[str] = []
        self.texts: list[str] = []
        self.documents: list[dict] = []

    async def send_rich_text(
        self, chat_id, markdown, reply_to=None, inline_keyboard=None, *, is_rtl=False
    ):
        self.rich.append(markdown)
        if self.rich_error:
            raise self.rich_error
        return SimpleNamespace(id=777)

    async def send_inline_text(
        self, chat_id, text_value, inline_keyboard, reply_to=None
    ):
        self.texts.append(text_value)
        return SimpleNamespace(id=555)

    async def send_text(self, chat_id, text_value, reply_to=None, reply_keyboard=None):
        self.texts.append(text_value)
        return SimpleNamespace(id=556)

    async def send_document(self, **kwargs):
        self.documents.append(kwargs)
        return SimpleNamespace(id=888)

    async def delete_message(self, chat_id, message_id) -> None:
        return None


def rich_on():
    return patch.multiple(
        delivery.Settings, telegram_rich_enabled=True, telegram_rich_max_bytes=30000
    )


async def deliver(renderer: Renderer, body: str):
    with (
        rich_on(),
        patch.object(
            delivery.MediaClient, "upload_with_id", AsyncMock(return_value=("u", "f"))
        ),
    ):
        return await delivery.deliver_result(
            renderer,
            chat_id=1,
            message_id=9,
            result=body,
            content_type="document",
            user_id="u1",
        )


async def test_short_text_still_goes_rich():
    renderer = Renderer()
    outcome = await deliver(renderer, "پاسخ کوتاه")
    assert renderer.rich == ["پاسخ کوتاه"]
    assert renderer.texts == [] and renderer.documents == []
    assert outcome.message_id == 777


async def test_text_over_the_rich_limit_goes_as_a_file_without_trying_rich():
    renderer = Renderer()
    body = "س" * 15001  # 30,002 UTF-8 bytes
    outcome = await deliver(renderer, body)
    assert renderer.rich == []
    assert renderer.documents[0]["file_data"] == body.encode("utf-8")
    assert renderer.documents[0]["file_name"].endswith(".md")
    assert outcome.message_id == 888


@pytest.mark.parametrize("exc", [PYROGRAM_TIMEOUT, ConnectionError("reset")])
async def test_rich_timeout_falls_back_to_the_file(exc):
    renderer = Renderer(rich_error=exc)
    body = "متن استخراج‌شده از پی‌دی‌اف. " * 400  # ~10 KB, under the rich limit
    outcome = await deliver(renderer, body)
    assert len(renderer.rich) == 1  # tried once, never re-sent as rich
    assert renderer.documents[0]["file_data"] == body.encode("utf-8")
    assert renderer.texts == []
    assert outcome.message_id == 888


async def test_short_text_whose_rich_send_timed_out_goes_as_one_html_message():
    renderer = Renderer(rich_error=PYROGRAM_TIMEOUT)
    outcome = await deliver(renderer, "پاسخ کوتاه")
    assert renderer.documents == []
    assert len(renderer.texts) == 1 and "پاسخ کوتاه" in renderer.texts[0]
    assert outcome.message_id == 555


def meta() -> dict:
    return {
        "user_id": "u1",
        "platform": "telegram",
        "chat_id": 1,
        "reply_to_message_id": 9,
        "message_id": 3,
        "bot_name": "test",
    }


async def test_timeout_fallback_is_recorded_in_the_ledger_and_delivered():
    await ledger.register("t", "ocr", "u1", meta())
    token = await ledger.claim("t")
    renderer = Renderer(rich_error=PYROGRAM_TIMEOUT)
    with ledger.sending("t", token):
        outcome = await deliver(renderer, "متن " * 3000)
        await ledger.note_receipt(outcome.message_id)
        await ledger.finish("t", token)
    row = await ledger.get("t")
    assert row["delivery_state"] == "delivered"
    assert row["message_ids"] == ["888"]
    assert [(s["kind"], s["error"]) for s in row["ambiguous_sends"]] == [
        ("rich", "TimeoutError")
    ]


async def escalated_row(uid: str, **extra) -> None:
    """Recreate the two production rows after PR #26 (attempts 2, escalated)."""
    await ledger.register(uid, "ocr", "u1", meta())
    await ledger.collection().update_one(
        {"task_uid": uid},
        {
            "$set": {
                "submitted_at": time.time() - 2 * 86400,
                "processing_state": "completed",
                "delivery_state": "escalated",
                "failure_type": "delivery_unconfirmed",
                "uncertain_failure_type": "TimeoutError",
                "uncertain_resends": 1,
                "attempts": 2,
                "message_ids": [],
                "prepared_artifact_id": "cached",
                **extra,
            },
            "$unset": {
                key: ""
                for key in ("fallback_resends", "ambiguous_sends")
                if key not in extra
            },
        },
    )


async def recover():
    handler = AsyncMock()
    with (
        patch("apps.ai.task_poller._handle_completed_task", handler),
        patch.object(feedback_cases, "for_task", AsyncMock()),
    ):
        await ledger.recover_once()
    return handler


async def test_escalated_unconfirmed_rows_get_exactly_one_more_resend():
    for uid in ("01a17753", "01a177a3"):
        await escalated_row(uid)
    await recover()
    for uid in ("01a17753", "01a177a3"):
        row = await ledger.get(uid)
        assert row["delivery_state"] == "retry"
        assert row["fallback_resends"] == 1
        assert row["retry_at"] > time.time() + 20

    # The resend fails again: it escalates and is not retried a third time.
    await ledger.collection().update_many(
        {},
        {
            "$set": {
                "delivery_state": "escalated",
                "failure_type": "delivery_unconfirmed",
            }
        },
    )
    handler = await recover()
    handler.assert_not_awaited()
    for uid in ("01a17753", "01a177a3"):
        assert (await ledger.get(uid))["delivery_state"] == "escalated"


async def test_rows_that_already_fell_back_are_not_retried():
    await escalated_row(
        "fell-back",
        ambiguous_sends=[{"kind": "rich", "error": "TimeoutError", "at": 1}],
    )
    await escalated_row("other-failure", failure_type="delivery_deadline")
    await escalated_row("no-cache", prepared_artifact_id=None)
    await recover()
    for uid in ("fell-back", "other-failure", "no-cache"):
        assert (await ledger.get(uid))["delivery_state"] == "escalated"


async def test_long_result_goes_as_a_pdf_a_phone_can_open():
    renderer = Renderer()
    body = "س" * 150000
    with patch.object(delivery, "_result_as_pdf", AsyncMock(return_value=b"%PDF-1")):
        await deliver(renderer, body)
    assert renderer.documents[0]["file_data"] == b"%PDF-1"
    assert renderer.documents[0]["file_name"].endswith(".pdf")


async def test_long_result_keeps_markdown_when_pdf_fails():
    renderer = Renderer()
    body = "س" * 150000
    with patch.object(delivery, "_result_as_pdf", AsyncMock(return_value=None)):
        await deliver(renderer, body)
    assert renderer.documents[0]["file_data"] == body.encode("utf-8")
    assert renderer.documents[0]["file_name"].endswith(".md")
