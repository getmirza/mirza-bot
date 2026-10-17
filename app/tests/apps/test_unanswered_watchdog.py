from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.ai import unanswered_watchdog
from apps.bots.common.models import MessageLog


@pytest.fixture(autouse=True)
def _users_are_onboarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests are about delivery; the onboarding gate has its own tests below."""
    monkeypatch.setattr(
        "apps.ai.user_needs_assurance.is_pre_onboarding_request",
        AsyncMock(return_value=False),
    )


@pytest.mark.asyncio
async def test_request_before_onboarding_raises_no_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(
        message_id="pre-1",
        chat_id="c1",
        sender_is_bot=False,
        content="https://www.instagram.com/reel/abc/",
        content_type="text",
    )
    monkeypatch.setattr(
        "apps.ai.user_needs_assurance.is_pre_onboarding_request",
        AsyncMock(return_value=True),
    )
    claim = AsyncMock(return_value=True)
    notify = AsyncMock()
    monkeypatch.setattr(unanswered_watchdog, "_claim_alert", claim)
    monkeypatch.setattr(unanswered_watchdog, "_notify_admin", notify)
    find = AsyncMock()
    monkeypatch.setattr(
        MessageLog, "find", lambda _query: SimpleNamespace(to_list=find)
    )

    await unanswered_watchdog._handle_unanswered_row(
        row, datetime.now(UTC).timestamp(), set()
    )

    find.assert_not_awaited()
    claim.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_onboarding_check_does_not_hide_a_real_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(
        bot_name="telegram",
        platform="telegram",
        chat_id="c2",
        message_id="real-1",
        platform_user_id="u",
        username="x",
        created_at=datetime.now(UTC),
        content="https://x.com/a/status/1",
        file_name=None,
        content_type="text",
        sender_is_bot=False,
    )
    monkeypatch.setattr(
        "apps.ai.user_needs_assurance.is_pre_onboarding_request",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    notify = AsyncMock()
    monkeypatch.setattr(
        unanswered_watchdog, "_claim_alert", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(unanswered_watchdog, "_notify_admin", notify)
    monkeypatch.setattr(
        MessageLog,
        "find",
        lambda _query: SimpleNamespace(to_list=AsyncMock(return_value=[])),
    )

    await unanswered_watchdog._handle_unanswered_row(
        row, datetime.now(UTC).timestamp(), set()
    )

    notify.assert_awaited_once()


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
