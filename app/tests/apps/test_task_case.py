"""Task file (پرونده): categories, failure notes, lookup and the admin view."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import delivery_ledger, task_case
from apps.bots.common.events import MessageEvent
from apps.bots.common.models import MessageLog
from server.config import Settings

TRACE = "01a17eb6-d432-76dc-8cda-1f4a7095e527"
REF = "7095e527"  # the tracking code users see: last 8 hex digits of the trace
CHAT = "task-case-chat"


@pytest.fixture(autouse=True)
async def _clean_message_log():
    """MessageLog is not reset by conftest; drop the rows these tests add."""
    yield
    await MessageLog.get_pymongo_collection().delete_many({"chat_id": CHAT})


# ------------------------------------------------------------ categories


@pytest.mark.parametrize(
    "task_type,meta,expected",
    [
        ("transcribe", {"content_type": "voice", "audio_duration_seconds": 120}, "voice_short"),
        ("transcribe", {"content_type": "voice", "audio_duration_seconds": 300}, "voice_short"),
        ("transcribe", {"content_type": "voice", "audio_duration_seconds": 301}, "voice_long"),
        ("transcribe", {"content_type": "audio", "audio_duration_seconds": 900}, "voice_long"),
        ("transcribe", {"content_type": "voice"}, "voice_unknown"),
        ("transcribe", {"content_type": "video", "audio_duration_seconds": 900}, "video"),
        ("ocr", {"content_type": "document", "source_type": "pdf"}, "ocr_pdf"),
        ("ocr", {"content_type": "document", "source_type": "jpg"}, "ocr_image"),
        ("ocr", {"content_type": "document", "source_type": "image/png"}, "ocr_image"),
        ("ocr", {"content_type": "photo"}, "ocr_image"),
        ("ocr", {"content_type": "document", "source_type": "srt"}, "ocr_other"),
        ("promptic", {"auto_structured": True}, "booklet"),
        ("promptic", {"action_name": "translate"}, "text_action"),
        ("youtube", {}, "youtube"),
        ("webpage", {}, "webpage"),
        ("mystery", {}, "other"),
    ],
)  # fmt: skip
def test_task_category(task_type: str, meta: dict, expected: str) -> None:
    assert task_case.task_category(task_type, meta) == expected
    assert expected in task_case.CATEGORY_LABELS


def test_long_voice_boundary_comes_from_settings() -> None:
    meta = {"content_type": "voice", "audio_duration_seconds": 200}
    with patch.object(Settings, "voice_long_min_seconds", 120):
        assert task_case.task_category("transcribe", meta) == "voice_long"
    assert task_case.task_category("transcribe", meta) == "voice_short"


def test_task_size() -> None:
    assert task_case.task_size({
        "audio_duration_seconds": 61.6,
        "source_type": "ogg",
    }) == {"duration_seconds": 62, "source_type": "ogg"}
    assert task_case.task_size({}) == {}


def test_completion_fields_use_the_measured_duration() -> None:
    meta = {"content_type": "voice"}
    fields = task_case.completion_fields(
        "transcribe", meta, {"usage": {"audio_duration_seconds": 420}}
    )
    assert fields == {"size.duration_seconds": 420, "category": "voice_long"}
    assert task_case.completion_fields("transcribe", meta, {}) == {}


# ------------------------------------------------------------- ledger


async def _register(uid: str, task_type: str = "transcribe", **meta: object) -> None:
    base = {
        "trace_id": TRACE,
        "platform": "telegram",
        "chat_id": CHAT,
        "reply_to_message_id": 7,
        "content_type": "voice",
    }
    await delivery_ledger.register(uid, task_type, "user-1", {**base, **meta})


@pytest.mark.asyncio
async def test_register_stores_category_and_size() -> None:
    await _register("t-1", audio_duration_seconds=400, source_type="ogg")
    row = await delivery_ledger.get("t-1")
    assert row["category"] == "voice_long"
    assert row["size"] == {"duration_seconds": 400, "source_type": "ogg"}


@pytest.mark.asyncio
async def test_classification_bug_never_blocks_registration() -> None:
    with patch.object(task_case, "task_category", side_effect=ValueError("bug")):
        await _register("t-safe", audio_duration_seconds=400)
        assert (
            task_case.completion_fields(
                "transcribe", {}, {"usage": {"audio_duration_seconds": 400}}
            )
            == {}
        )
    row = await delivery_ledger.get("t-safe")
    assert row is not None
    assert row["category"] is None


@pytest.mark.asyncio
async def test_note_failure_marks_empty_results_and_drops_url_queries() -> None:
    await _register("t-2")
    await task_case.note_failure("t-2", "processing_error", "completed_without_result")
    row = await delivery_ledger.get("t-2")
    assert row["failure_reason"] == "empty_result"
    assert row["result_empty"] is True

    await _register("t-3")
    await task_case.note_failure(
        "t-3",
        "processing_error",
        "fetch failed https://s3.example/f.ogg?X-Amz-Signature=secret",
    )
    row = await delivery_ledger.get("t-3")
    assert row["failure_reason"] == "processing_error"
    assert "secret" not in row["provider_error"]
    assert "https://s3.example/f.ogg" in row["provider_error"]


@pytest.mark.asyncio
async def test_find_rows_by_tracking_code_trace_and_uid() -> None:
    await _register("t-parent", audio_duration_seconds=900)
    await _register(
        "t-child", "promptic", auto_structured=True, task_uid="t-parent", trace_id=""
    )
    await _register("t-other", trace_id="01a17eb6-0000-7000-8000-000000000001")

    by_ref = [row["task_uid"] for row in await task_case.find_rows(REF)]
    assert by_ref == ["t-parent", "t-child"]
    by_trace = [row["task_uid"] for row in await task_case.find_rows(TRACE)]
    assert by_trace == ["t-parent", "t-child"]
    by_uid = [row["task_uid"] for row in await task_case.find_rows("t-parent")]
    assert by_uid == ["t-parent", "t-child"]
    assert await task_case.find_rows("ffffffff") == []
    assert await task_case.find_rows("") == []


# ------------------------------------------------------------- render


@pytest.mark.parametrize(
    "row,expected",
    [
        ({"result_empty": True, "failure_reason": "empty_result"}, "نتیجه خالی"),
        ({"failure_reason": "upstream_credit", "message_ids": ["9"]}, "اعتبار سرویس"),
        ({"processing_state": "timeout"}, "گیر کرده"),
        ({"delivery_state": "delivered"}, "تحویل شد"),
        ({"delivery_state": "retry", "failure_type": "FloodWait"}, "محدود کرد"),
        ({"delivery_state": "escalated", "failure_type": "Weird"}, "خطای ارسال (Weird)"),
        ({"delivery_state": "pending"}, "در حال پردازش"),
    ],
)  # fmt: skip
def test_status_line(row: dict, expected: str) -> None:
    assert expected in task_case.status_line(row)


@pytest.mark.asyncio
async def test_build_and_render_case_joins_every_store() -> None:
    await _register(
        "t-voice",
        audio_duration_seconds=420,
        source_type="ogg",
        user_prompt="<b>خلاصه کن</b>",
    )
    await task_case.note_failure("t-voice", "upstream_credit", "credits exhausted")
    await MessageLog(
        direction="inbound",
        platform="telegram",
        chat_id=CHAT,
        message_id="7",
        content="ویس جلسه",
    ).insert()
    await MessageLog(
        direction="outbound",
        platform="telegram",
        chat_id=CHAT,
        message_id="8",
        content="سرویس هوش مصنوعی الان در دسترس نیست",
        task_uid="t-voice",
    ).insert()

    case = await task_case.build_case(REF)
    assert case is not None
    text = task_case.render_case(case)

    assert "📁 پروندهٔ کار" in text
    assert f"کد پیگیری: {REF}" in text
    assert "ویس بلند · 7 دقیقه · ogg" in text
    assert "&lt;b&gt;خلاصه کن&lt;/b&gt;" in text  # user text is HTML-escaped
    assert "(دستور؛ به هوش مصنوعی رفت)" in text
    assert "«ویس جلسه»" in text
    assert "اعتبار سرویس هوش مصنوعی میرزا تمام شده بود" in text
    assert "سرویس هوش مصنوعی الان در دسترس نیست" in text
    assert "گزارش فنی سرویس: credits exhausted" in text
    assert "t-voice" in text

    assert await task_case.build_case("deadbeef") is None


def test_render_case_without_messages_says_so() -> None:
    case = {
        "code": "abc",
        "rows": [{"task_uid": "t-x", "category": "ocr_pdf", "meta_data": {}}],
        "timelines": {},
        "inbound": None,
        "outbound": [],
        "support": [],
    }
    text = task_case.render_case(case)
    assert "هیچ پیامی برای این کار ثبت نشده است" in text
    assert "OCR پی‌دی‌اف" in text


# ------------------------------------------------------------- command


def _admin_event(text_value: str) -> MessageEvent:
    return MessageEvent(platform="telegram", chat_id=1, message_id=3, text=text_value)


@pytest.mark.asyncio
async def test_track_command_is_admin_only() -> None:
    ctx = SimpleNamespace(renderer=AsyncMock())
    with patch("apps.bots.common.support.is_admin_chat", return_value=False):
        handled = await task_case.handle_track_command(
            _admin_event("/track x"), ctx, "/track x"
        )
    assert handled is False
    ctx.renderer.send_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_track_command_replies_with_the_case() -> None:
    await _register("t-cmd", audio_duration_seconds=60)
    ctx = SimpleNamespace(renderer=AsyncMock())
    with patch("apps.bots.common.support.is_admin_chat", return_value=True):
        assert await task_case.handle_track_command(
            _admin_event(f"/track {REF}"), ctx, f"/track {REF}"
        )
        assert await task_case.handle_track_command(
            _admin_event("/track"), ctx, "/track"
        )
        assert await task_case.handle_track_command(
            _admin_event("/track deadbeef"), ctx, "/track deadbeef"
        )
    sent = [call.args[1] for call in ctx.renderer.send_text.await_args_list]
    assert "ویس کوتاه" in sent[0]
    assert "استفاده: /track" in sent[1]
    assert "پیدا نشد" in sent[2]
