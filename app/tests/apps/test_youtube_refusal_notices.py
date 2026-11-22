"""YouTube videos without a usable transcript get one honest message (2026-11-02)."""

from unittest.mock import AsyncMock, patch

import pytest

from apps.ai.routes import TaskWebhookPayload, _notify_task_error
from utils.i18n import text

_MISMATCH = "transcript_language_mismatch"
_NO_TRANSCRIPT_SENTENCE = "No transcript found for video ID: abc123"


@pytest.mark.parametrize("locale", ["fa", "en"])
@pytest.mark.parametrize(
    ("report", "key", "ledger_code"),
    [
        (_MISMATCH, "messages.youtube_transcript_language_mismatch", f"{_MISMATCH}:{_MISMATCH}"),
        (_NO_TRANSCRIPT_SENTENCE, "messages.youtube_no_transcript", "processing_error:no_transcript"),
        ("no_transcript", "messages.youtube_no_transcript", "processing_error:no_transcript"),
    ],
)
async def test_rejected_video_gets_plain_message_without_retry_or_admin_alert(
    locale, report, key, ledger_code
):
    renderer = AsyncMock()
    meta = {
        "chat_id": 12,
        "message_id": 34,
        "bot_name": "yt-test",
        "user_id": "owner",
        "locale": locale,
        "source_type": "youtube",
    }
    payload = TaskWebhookPayload(uid="yt-task", task_status="error", task_report=report)
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.insights.emit_job_event", AsyncMock()),
        patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        patch("apps.ai.delivery_ledger.note_failed", AsyncMock()) as ledger,
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=None)),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()) as admin,
        patch(
            "apps.ai.recovery.recover_failed_task", AsyncMock(return_value="generic")
        ) as retry,
    ):
        await _notify_task_error(payload)
    remove.assert_awaited_once_with("yt-task")
    retry.assert_not_awaited()
    admin.assert_not_awaited()
    assert renderer.edit_message.await_args.args[2] == text(key, locale=locale)
    assert ledger.await_args.args[1] == ledger_code


@pytest.mark.parametrize(
    "key",
    ["messages.youtube_transcript_language_mismatch", "messages.youtube_no_transcript"],
)
def test_messages_say_no_coins_were_used_and_name_no_code(key):
    for locale in ("fa", "en"):
        body = text(key, locale=locale)
        assert ("سکه‌ای کم نشد" if locale == "fa" else "No coins were used") in body
        assert "transcript_language_mismatch" not in body
