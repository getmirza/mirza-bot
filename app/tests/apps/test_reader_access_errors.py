"""Jina access denials explain the limitation without claiming site support."""

from unittest.mock import AsyncMock, patch

import pytest

from apps.ai.routes import TaskWebhookPayload, _notify_task_error
from apps.bots.common.link_router import LinkKind, classify_url
from utils.i18n import text


def test_github_is_not_globally_disabled():
    assert classify_url("https://github.com/AgriciDaniel/claude-seo") == LinkKind.webpage


@pytest.mark.parametrize("locale", ["fa", "en"])
@pytest.mark.parametrize("report,denied", [
    ("Jina Reader error: 403", True),
    (" Jina Reader error: 403 ", True),
    ("Jina Reader error: 404", False),
    ("Jina Reader error: 429", False),
    ("Jina Reader error: 500", False),
    ("Another provider error: 403", False),
])
async def test_reader_denial_does_not_retry_or_show_technical_apology(locale, report, denied):
    renderer = AsyncMock()
    meta = {"chat_id": 12, "message_id": 34, "bot_name": "reader-test",
            "user_id": "owner", "locale": locale, "source_type": "webpage"}
    payload = TaskWebhookPayload(uid="reader-task", task_status="error", task_report=report)
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.insights.emit_job_event", AsyncMock()) as event,
        patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=None)),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()) as admin,
        patch("apps.ai.recovery.recover_failed_task", AsyncMock(return_value="generic")) as retry,
    ):
        await _notify_task_error(payload)
    remove.assert_awaited_once_with("reader-task")
    message = renderer.edit_message.await_args.args[2]
    if denied:
        retry.assert_not_awaited()
        admin.assert_not_awaited()
        assert message == text("messages.link_access_denied", locale=locale)
        assert "403" not in message and "Jina" not in message
        assert event.await_args.kwargs["attributes"]["reason"] == "link_access_denied"
        assert renderer.edit_message.await_args.kwargs["inline_keyboard"] is None
    else:
        retry.assert_awaited_once()
        assert message == "generic"


def test_reader_denial_is_not_a_successful_answer():
    from apps.ai.user_needs_assurance import is_satisfying_reply

    for locale in ("fa", "en"):
        assert not is_satisfying_reply(
            content=text("messages.link_access_denied", locale=locale), content_type="text"
        )


@pytest.mark.parametrize("locale", ["fa", "en"])
async def test_a_login_wall_is_explained_without_a_retry(locale):
    renderer = AsyncMock()
    meta = {"chat_id": 12, "message_id": 34, "bot_name": "reader-test",
            "user_id": "owner", "locale": locale, "source_type": "webpage"}
    payload = TaskWebhookPayload(
        uid="wall-task", task_status="error", task_report="link_login_required"
    )
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.insights.emit_job_event", AsyncMock()) as event,
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()) as admin,
        patch("apps.ai.recovery.recover_failed_task", AsyncMock()) as retry,
    ):
        await _notify_task_error(payload)
    retry.assert_not_awaited()
    admin.assert_not_awaited()
    message = renderer.edit_message.await_args.args[2]
    assert message == text("messages.link_login_required", locale=locale)
    assert event.await_args.kwargs["attributes"]["reason"] == "link_login_required"


@pytest.mark.parametrize("locale", ["fa", "en"])
async def test_wrong_language_youtube_transcript_gets_clear_message(locale):
    renderer = AsyncMock()
    meta = {"chat_id": 12, "message_id": 34, "bot_name": "yt-test",
            "user_id": "owner", "locale": locale, "source_type": "youtube"}
    payload = TaskWebhookPayload(
        uid="yt-task", task_status="error", task_report="transcript_language_mismatch"
    )
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.insights.emit_job_event", AsyncMock()) as event,
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.delivery_ledger.note_failed", AsyncMock()),
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=None)),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()) as admin,
        patch("apps.ai.recovery.recover_failed_task", AsyncMock(return_value="generic")) as retry,
    ):
        await _notify_task_error(payload)
    retry.assert_not_awaited()
    admin.assert_not_awaited()
    message = renderer.edit_message.await_args.args[2]
    assert message == text("messages.youtube_transcript_language_mismatch", locale=locale)
    assert "transcript_language_mismatch" not in message
    assert event.await_args.kwargs["attributes"]["reason"] == "transcript_language_mismatch"
