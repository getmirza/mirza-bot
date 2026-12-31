"""Admin alerts must forward the user's original message."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.ai import unanswered_watchdog
from apps.ai.unanswered_watchdog import format_stuck_admin_alert
from apps.bots.common.admin_notify import notify_admin_with_user_message


def test_watchdog_exempts_persian_typed_phone_numbers() -> None:
    row = SimpleNamespace(
        sender_is_bot=False,
        content_type="text",
        content="۰۹۳۶۷۱۶۹۷۲۹",
    )

    assert unanswered_watchdog._is_exempt_silence_row(row) is True


def test_watchdog_exempts_a_drawn_line() -> None:
    row = SimpleNamespace(sender_is_bot=False, content_type="text", content="——————-")

    assert unanswered_watchdog._is_exempt_silence_row(row) is True

    row.content_type = "voice"
    assert unanswered_watchdog._is_exempt_silence_row(row) is False


@pytest.mark.asyncio
async def test_notify_admin_forwards_then_sends_context() -> None:
    renderer = MagicMock()
    forwarded = SimpleNamespace(id=99)
    renderer.forward_message = AsyncMock(return_value=forwarded)
    renderer.send_text = AsyncMock(return_value=SimpleNamespace(id=100))

    await notify_admin_with_user_message(
        renderer,
        admin_id=1,
        user_chat_id=42,
        user_message_id=7,
        context_text="⚠️ error",
        platform="telegram",
    )

    renderer.forward_message.assert_awaited_once_with(42, 7, 1)
    renderer.send_text.assert_awaited_once()
    args, kwargs = renderer.send_text.await_args
    assert args[0] == 1
    assert args[1] == "⚠️ error"
    assert kwargs.get("reply_to") == 99


@pytest.mark.asyncio
async def test_notify_admin_fallback_preview_when_forward_fails() -> None:
    renderer = MagicMock()
    renderer.forward_message = AsyncMock(side_effect=RuntimeError("denied"))
    renderer.send_text = AsyncMock(return_value=SimpleNamespace(id=1))

    with patch(
        "apps.bots.common.admin_notify.load_inbound_preview",
        new=AsyncMock(return_value="https://example.com/video"),
    ):
        await notify_admin_with_user_message(
            renderer,
            admin_id=1,
            user_chat_id=42,
            user_message_id=7,
            context_text="⚠️ error",
        )

    body = renderer.send_text.await_args.args[1]
    assert "https://example.com/video" in body
    assert "درخواست کاربر" in body


def test_format_stuck_admin_alert_nonempty() -> None:
    text = format_stuck_admin_alert(
        {
            "source": "pending",
            "age_seconds": 700,
            "bot_name": "mirzabenevisbot",
            "chat_id": "71390093",
            "user_id": "u1",
            "task_type": "transcribe",
            "task_uid": "01abc",
            "reason": "pending_over_threshold",
            "request_preview": "https://x.com/foo",
        }
    )
    assert "منتظر جواب است" in text
    assert "01abc" in text


@pytest.mark.asyncio
async def test_message_log_silence_skips_bot_senders_and_immediate_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC).timestamp()
    stale = datetime.fromtimestamp(now - 700, tz=UTC)
    rows = [
        SimpleNamespace(
            message_id="bot-1",
            sender_is_bot=True,
            content="bot promo",
            created_at=stale,
            platform="telegram",
            chat_id="100",
            bot_name="mirza",
            platform_user_id="100",
            username="other_bot",
            file_name=None,
            content_type="text",
        ),
        SimpleNamespace(
            message_id="start-1",
            sender_is_bot=False,
            content="/start",
            created_at=stale,
            platform="telegram",
            chat_id="101",
            bot_name="mirza",
            platform_user_id="101",
            username=None,
            file_name=None,
            content_type="text",
        ),
        SimpleNamespace(
            message_id="contact-1",
            sender_is_bot=False,
            content="+989120408478",
            created_at=stale,
            platform="telegram",
            chat_id="102",
            bot_name="mirza",
            platform_user_id="102",
            username="human",
            file_name=None,
            content_type="contact",
        ),
        SimpleNamespace(
            message_id="phone-text-1",
            sender_is_bot=False,
            content="+989214313886",
            created_at=stale,
            platform="telegram",
            chat_id="102",
            bot_name="mirza",
            platform_user_id="102",
            username="human",
            file_name=None,
            content_type="text",
        ),
        SimpleNamespace(
            message_id="human-1",
            sender_is_bot=False,
            content="لطفاً کمک کن",
            created_at=stale,
            platform="telegram",
            chat_id="102",
            bot_name="mirza",
            platform_user_id="102",
            username="human",
            file_name=None,
            content_type="text",
        ),
        SimpleNamespace(
            message_id="audio-1",
            sender_is_bot=False,
            content="کلاس افسردگی.m4a",
            created_at=stale,
            platform="telegram",
            chat_id="103",
            bot_name="mirza",
            platform_user_id="103",
            username="human_audio",
            file_name="کلاس افسردگی.m4a",
            content_type="audio",
        ),
    ]

    class Query:
        def __init__(self, query: dict[str, object]) -> None:
            self.query = query

        async def to_list(self) -> list[SimpleNamespace]:
            if self.query.get("direction") == "outbound":
                return []
            return rows

    notify = AsyncMock()
    monkeypatch.setattr(
        "apps.ai.user_needs_assurance.is_pre_onboarding_request",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "apps.bots.common.models.MessageLog.find", lambda query: Query(query)
    )
    monkeypatch.setattr(
        "apps.bots.common.models.MessageLog.find_one", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        unanswered_watchdog.pending_tasks, "all_pending", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        unanswered_watchdog, "_claim_alert", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(unanswered_watchdog, "_notify_admin", notify)

    await unanswered_watchdog._scan_message_log_silence(now, 600)

    assert notify.await_count == 2
    assert {
        call.args[0]["reply_to_message_id"] for call in notify.await_args_list
    } == {"human-1", "audio-1"}


@pytest.mark.asyncio
async def test_notify_admin_new_signup_forwards_contact() -> None:
    from apps.bots.common.admin_notify import notify_admin_new_signup

    renderer = MagicMock()
    renderer.forward_message = AsyncMock(return_value=SimpleNamespace(id=1))
    renderer.send_text = AsyncMock(return_value=SimpleNamespace(id=2))

    event = SimpleNamespace(
        platform="telegram",
        chat_id=42,
        message_id=7,
        sender=SimpleNamespace(username="newuser", first_name="Ali"),
    )
    bot_user = SimpleNamespace(
        phone_number="09120000000",
        platform_user_id="42",
        telegram_user_id="42",
        usso_user_id="u-new",
        user_id="u-new",
        platform="telegram",
    )

    with patch(
        "apps.ai.routes._admin_chat_id_for_platform", return_value=99
    ):
        await notify_admin_new_signup(renderer, event=event, bot_user=bot_user)

    renderer.forward_message.assert_awaited_once_with(42, 7, 99)
    body = renderer.send_text.await_args.args[1]
    assert "کاربر تازه" in body
    assert "09120000000" in body
    assert "@newuser" in body
