"""Admin alerts must forward the user's original message."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.ai.unanswered_watchdog import format_stuck_admin_alert
from apps.bots.common.admin_notify import notify_admin_with_user_message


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
    assert "نیاز کاربر باز است" in text
    assert "01abc" in text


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
    assert "یوزر جدید" in body
    assert "09120000000" in body
    assert "@newuser" in body
