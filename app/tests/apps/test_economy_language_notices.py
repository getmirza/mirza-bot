"""Economy speech-to-text: notes for other languages and refused files (2026-10-31)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import routes
from apps.ai.routes import TaskWebhookPayload, _notify_task_error
from utils.i18n import text


@pytest.mark.parametrize("locale", ["fa", "en"])
@pytest.mark.parametrize(
    ("report", "key"),
    [
        ("unsupported_language", "messages.stt_language_unsupported"),
        ("no_clear_speech", "messages.stt_no_clear_speech"),
    ],
)
async def test_refused_file_gets_its_own_message_without_retry(locale, report, key):
    renderer = AsyncMock()
    meta = {"chat_id": 12, "message_id": 34, "bot_name": "stt-test",
            "user_id": "owner", "locale": locale, "source_type": "voice"}
    payload = TaskWebhookPayload(uid="stt-task", task_status="error", task_report=report)
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.insights.emit_job_event", AsyncMock()),
        patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        patch("apps.ai.delivery_ledger.note_failed", AsyncMock()) as ledger,
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=None)),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()) as admin,
        patch("apps.ai.recovery.recover_failed_task", AsyncMock(return_value="generic")) as retry,
    ):
        await _notify_task_error(payload)
    remove.assert_awaited_once_with("stt-task")
    retry.assert_not_awaited()
    admin.assert_not_awaited()
    assert renderer.edit_message.await_args.args[2] == text(key, locale=locale)
    assert ledger.await_args.args[1] == f"processing_error:{report}"


@pytest.mark.parametrize(
    ("code", "locale", "name"),
    [("ar", "fa", "عربی"), ("tr", "en", "Turkish"), ("xx", "fa", "xx"), ("de", "de", "آلمانی")],
)
def test_language_name(code, locale, name):
    assert routes.language_name(code, locale) == name


@pytest.mark.parametrize("locale", ["fa", "en"])
def test_other_language_notice_names_the_language(locale):
    body = text(
        "messages.economy_other_language_notice",
        locale=locale,
        language=routes.language_name("ar", locale),
    )
    assert ("عربی" if locale == "fa" else "Arabic") in body
    assert "{language}" not in body


async def test_notice_replies_to_the_users_message_and_never_raises():
    renderer = SimpleNamespace(send_text=AsyncMock())
    await routes._send_notice(renderer, 42, {"reply_to_message_id": 7}, "note")
    assert renderer.send_text.await_args.args == (42, "note")
    assert renderer.send_text.await_args.kwargs["reply_to"] == 7

    broken = SimpleNamespace(send_text=AsyncMock(side_effect=RuntimeError))
    await routes._send_notice(broken, 42, {}, "note")  # no exception
