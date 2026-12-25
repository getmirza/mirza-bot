"""
User promises of the current bot, as black-box regression tests.

Source: docs/NEXT_VERSION_PLAN_2026-10.md section 2 (in the hub repo) and the
owner's P0 note on Trello card "هسته: تست قرارداد" (2026-11-11):
right output type, no lost processing, result delivery, failure notice.

Each test names the promise it guards (P1..P11). A test marked ``xfail`` is a
known gap of the current bot: the promise is not kept today. Do not delete an
xfail to make the suite green; fix the bot and remove the marker.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.ai.schemas import TaskWebhookPayload
from apps.bots.common.attachment_kind import classify_document_kind
from apps.bots.common.caption_classify import is_transcription_request
from apps.bots.common.delivery import FILE_THRESHOLD, deliver_result, rich_eligible
from server.config import Settings

# ---------------------------------------------------------------------------
# P4: the attachment is the subject. Without an instruction the basic job of
# that file type runs (audio/video -> transcribe, document/image -> OCR).
# ---------------------------------------------------------------------------


class TestP4OutputTypeFollowsAttachment:
    @pytest.mark.parametrize(
        ("mime", "name", "kind"),
        [
            ("audio/mpeg", "x.bin", "audio"),
            (None, "voice.m4a", "audio"),
            ("application/octet-stream", "meeting.OGG", "audio"),
            ("video/mp4", None, "video"),
            (None, "clip.mkv", "video"),
            ("application/pdf", "scan.pdf", "document"),
            ("image/jpeg", "photo.jpg", "document"),
            (None, None, "document"),
        ],
    )
    def test_document_attachment_routes_by_type(
        self, mime: str | None, name: str | None, kind: str
    ) -> None:
        assert classify_document_kind(mime, name) == kind

    @pytest.mark.parametrize(
        "caption",
        [None, "", "متنش رو بنویس", "لطفا پیاده کن", "transcribe", "please transcribe"],
    )
    def test_no_or_plain_caption_keeps_the_basic_job(self, caption: str) -> None:
        # No caption, or one that only repeats the basic job, keeps the basic job.
        assert is_transcription_request(caption) is True

    @pytest.mark.parametrize("caption", ["خلاصه‌اش کن و نکات مهم را بگو"])
    def test_real_instruction_is_not_read_as_plain_transcription(
        self, caption: str
    ) -> None:
        assert is_transcription_request(caption) is False


# ---------------------------------------------------------------------------
# P5: delivery shape is fixed. Telegram: formatted text. Bale: plain message.
# Longer than one message: a file. Every result replies to the user's message.
# ---------------------------------------------------------------------------


def _renderer(platform: str, *, rich: bool) -> MagicMock:
    renderer = MagicMock()
    renderer.platform = platform
    for name in (
        "send_message",
        "send_text",
        "send_inline_text",
        "send_document",
        "edit_message",
        "delete_message",
    ):
        setattr(renderer, name, AsyncMock(return_value=MagicMock(id=900)))
    if rich:
        renderer.send_rich_text = AsyncMock(return_value=MagicMock(id=901))
    else:
        del renderer.send_rich_text
    return renderer


class TestP5DeliveryShape:
    def test_telegram_short_result_is_formatted(self) -> None:
        with patch.object(Settings, "telegram_rich_enabled", True):
            assert rich_eligible(_renderer("telegram", rich=True), "سلام") is True

    def test_bale_is_never_formatted_rich(self) -> None:
        with patch.object(Settings, "telegram_rich_enabled", True):
            assert rich_eligible(_renderer("bale", rich=True), "سلام") is False

    def test_empty_result_is_not_sent_as_rich(self) -> None:
        with patch.object(Settings, "telegram_rich_enabled", True):
            assert rich_eligible(_renderer("telegram", rich=True), "") is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("platform", ["bale", "telegram"])
    async def test_short_result_is_one_reply_message(self, platform: str) -> None:
        renderer = _renderer(platform, rich=False)
        with patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=(None, None)),
        ):
            await deliver_result(
                renderer,
                chat_id=1,
                message_id=10,
                result="متن کوتاه نتیجه",
                content_type="document",
                include_actions=False,
            )
        renderer.send_document.assert_not_awaited()
        sends = (
            renderer.send_text.await_args_list
            + renderer.send_inline_text.await_args_list
        )
        assert len(sends) == 1
        assert sends[0].kwargs.get("reply_to") == 10

    @pytest.mark.asyncio
    @pytest.mark.parametrize("platform", ["bale", "telegram"])
    async def test_long_result_is_a_file(self, platform: str) -> None:
        renderer = _renderer(platform, rich=False)
        long_text = "کلمه " * (FILE_THRESHOLD + 10)
        with (
            patch(
                "apps.bots.common.delivery.MediaClient.upload_with_id",
                AsyncMock(return_value=(None, None)),
            ),
            patch(
                "apps.bots.common.titles.result_title",
                AsyncMock(return_value="نتیجه"),
            ),
        ):
            await deliver_result(
                renderer,
                chat_id=1,
                message_id=10,
                result=long_text,
                content_type="document",
                include_actions=False,
            )
        renderer.send_document.assert_awaited()


# ---------------------------------------------------------------------------
# P1: every request ends in a result, or the user knows exactly why not.
# ---------------------------------------------------------------------------


def _meta() -> dict:
    return {
        "chat_id": 100,
        "bot_name": "test_bot",
        "message_id": 55,
        "content_type": "document",
        "user_id": "u1",
        "locale": "fa",
    }


async def _run_failed_task(raw_error: str, renderer: MagicMock) -> None:
    from apps.ai.routes import _process_ocr_webhook

    payload = TaskWebhookPayload(
        uid="p1-fail", task_status="error", error=raw_error, meta_data={}
    )
    with (
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": _meta()}),
        ),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()),
        patch("apps.ai.insights.emit_job_event", AsyncMock()),
        patch("apps.ai.recovery.recover_failed_task", AsyncMock(return_value=None)),
        patch("apps.ai.recovery.auto_retry", AsyncMock(return_value=False)),
    ):
        await _process_ocr_webhook(payload)


def _user_texts(renderer: MagicMock) -> list[str]:
    texts: list[str] = []
    for mock in (
        renderer.edit_message,
        renderer.send_message,
        renderer.send_text,
        renderer.send_inline_text,
    ):
        for call in mock.await_args_list:
            texts.extend(a for a in call.args if isinstance(a, str))
            texts.extend(
                v for k, v in call.kwargs.items() if k == "text" and isinstance(v, str)
            )
    return texts


class TestP1FailureIsAnnounced:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw_error",
        ["boom: internal provider error", "insufficient_quota", "timeout"],
    )
    async def test_failed_task_tells_the_user(self, raw_error: str) -> None:
        renderer = _renderer("telegram", rich=False)
        await _run_failed_task(raw_error, renderer)
        texts = [t for t in _user_texts(renderer) if t.strip()]
        assert texts, "user got no message for a failed task"

    @pytest.mark.asyncio
    async def test_raw_provider_code_is_not_shown_to_the_user(self) -> None:
        renderer = _renderer("telegram", rich=False)
        await _run_failed_task("insufficient_quota", renderer)
        assert all("insufficient_quota" not in t for t in _user_texts(renderer))


# ---------------------------------------------------------------------------
# P2: nothing is done or delivered twice, even if the result arrives twice.
# ---------------------------------------------------------------------------


class TestP2DeliveredOnce:
    @pytest.mark.asyncio
    async def test_second_completion_for_same_task_is_not_delivered(self) -> None:
        from apps.ai.routes import _process_ocr_webhook

        renderer = _renderer("telegram", rich=False)
        deliver = AsyncMock(return_value=MagicMock(message_id=77, message_ids=[77]))
        meta = _meta()
        payload = TaskWebhookPayload(
            uid="p2-dup", task_status="completed", result="متن", meta_data={}
        )
        with (
            patch("apps.ai.routes.get_renderer", return_value=renderer),
            patch("apps.ai.routes.deliver_md_result", deliver),
            patch(
                "apps.ai.pending_tasks.get",
                AsyncMock(return_value={"meta_data": meta}),
            ),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await _process_ocr_webhook(payload)
            await _process_ocr_webhook(payload)
        assert deliver.await_count == 1


# ---------------------------------------------------------------------------
# P9/P10: a request is not lost while a service is down; it waits.
# ---------------------------------------------------------------------------


class TestP9PendingWorkSurvives:
    @pytest.mark.asyncio
    async def test_result_fetch_failure_does_not_drop_the_pending_task(self) -> None:
        from apps.ai.routes import _process_ocr_webhook

        renderer = _renderer("telegram", rich=False)
        remove = AsyncMock()
        payload = TaskWebhookPayload(uid="p9-fetch", task_status="completed")
        with (
            patch("apps.ai.routes.get_renderer", return_value=renderer),
            patch(
                "apps.ai.clients.OCRClient.get_result",
                AsyncMock(side_effect=ConnectionError("toolkit restarting")),
            ),
            patch(
                "apps.ai.pending_tasks.get",
                AsyncMock(return_value={"meta_data": _meta()}),
            ),
            patch("apps.ai.pending_tasks.remove", remove),
        ):
            await _process_ocr_webhook(payload)
        # Either the task stays pending (to be fetched again) or the user is
        # told what happened. Silence with a removed task breaks the promise.
        assert not remove.await_count or _user_texts(renderer)
