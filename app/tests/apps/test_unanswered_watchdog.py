from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.ai import unanswered_watchdog
from apps.bots.common.models import MessageLog


@pytest.mark.asyncio
async def test_orphaned_processing_request_gets_timeout_and_admin_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(
        bot_name="telegram",
        platform="telegram",
        chat_id="user-chat",
        message_id="request-1",
        platform_user_id="user-1",
        username="reader",
        created_at=datetime.now(UTC),
        content="Please summarize this document",
        file_name="report.pdf",
        content_type="document",
        sender_is_bot=False,
    )
    renderer = SimpleNamespace(send_text=AsyncMock())
    monkeypatch.setattr(
        unanswered_watchdog, "_claim_alert", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(unanswered_watchdog, "_notify_admin", AsyncMock())
    monkeypatch.setattr(
        "apps.bots.common.renderer_registry.get_renderer", lambda _name: renderer
    )
    monkeypatch.setattr(
        "apps.bots.common.renderer_registry.get_renderer_for_platform",
        lambda _platform: renderer,
    )
    query = AsyncMock(return_value=[SimpleNamespace(content="در حال پردازش…")])
    monkeypatch.setattr(
        MessageLog,
        "find",
        lambda _query: SimpleNamespace(to_list=query),
    )

    await unanswered_watchdog._handle_unanswered_row(
        row,
        datetime.now(UTC).timestamp(),
        set(),
    )

    assert query.await_count == 1
    renderer.send_text.assert_awaited_once()
    assert renderer.send_text.await_args.kwargs["reply_to"] == "request-1"
    alert = unanswered_watchdog._notify_admin.await_args.args[0]
    assert alert["reason"] == "processing_without_pending_task"
    assert alert["request_preview"] == "Please summarize this document"


@pytest.mark.asyncio
async def test_final_reply_prevents_orphan_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(
        message_id="request-2",
        sender_is_bot=False,
        content="summarize this",
        content_type="text",
    )
    claim = AsyncMock(return_value=True)
    notify = AsyncMock()
    monkeypatch.setattr(unanswered_watchdog, "_claim_alert", claim)
    monkeypatch.setattr(unanswered_watchdog, "_notify_admin", notify)
    monkeypatch.setattr(
        MessageLog,
        "find",
        lambda _query: SimpleNamespace(
            to_list=AsyncMock(return_value=[SimpleNamespace(content="Done")])
        ),
    )

    await unanswered_watchdog._handle_unanswered_row(
        row,
        datetime.now(UTC).timestamp(),
        set(),
    )

    claim.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_request_is_not_closed_as_orphan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(
        message_id="request-3",
        sender_is_bot=False,
        content="summarize this",
        content_type="text",
    )
    claim = AsyncMock(return_value=True)
    notify = AsyncMock()
    monkeypatch.setattr(unanswered_watchdog, "_claim_alert", claim)
    monkeypatch.setattr(unanswered_watchdog, "_notify_admin", notify)

    await unanswered_watchdog._handle_unanswered_row(
        row,
        datetime.now(UTC).timestamp(),
        {"request-3"},
    )

    claim.assert_not_awaited()
    notify.assert_not_awaited()
