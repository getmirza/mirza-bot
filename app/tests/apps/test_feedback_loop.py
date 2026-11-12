from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common.events import MessageEvent
from apps.bots.common.feedback import (
    FEEDBACK_ADMIN_TAG,
    is_feedback_text,
    notify_admin_of_feedback,
)


@pytest.mark.parametrize(
    "msg",
    [
        "یه باگ پیدا کردم",
        "کیفیتش بد بود",
        "چرا کار نمی‌کنه؟",
        "چرا کار نمیکنه",
        "پیشنهاد دارم",
        "با پشتیبانی صحبت کنم",
        "ادمین کجاست",
        "ربات مشکل داره",
        "this is a bug",
        "The bot is not working",
    ],
)
def test_feedback_detected(msg: str) -> None:
    assert is_feedback_text(msg)


@pytest.mark.parametrize(
    "msg",
    [
        "hi",
        "خلاصه کن",
        "/start",
        "debugging tips please",
        "",
        None,
        "باگ " * 600,
        # 2026-10-26: these opened support cases instead of being answered.
        "ترجمه انگلیسی :نه مشکلی نداره بنظرم",
        "به نظرم خوبه",
        "ترجمه کن: این اشتباه رایجه",
        "translate: the app is broken",
    ],
)
def test_non_feedback_ignored(msg: str | None) -> None:
    assert not is_feedback_text(msg)


async def test_admin_alert_forwards_with_tag() -> None:
    renderer = MagicMock()
    event = MessageEvent(
        chat_id=42,
        message_id=7,
        text="باگ",
        sender=SimpleNamespace(username="ali", first_name="Ali"),
    )
    with (
        patch("apps.ai.routes._admin_chat_id_for_platform", return_value=1),
        patch(
            "apps.bots.common.feedback.notify_admin_with_user_message", AsyncMock()
        ) as notify,
    ):
        assert await notify_admin_of_feedback(renderer, event, "باگ") is True
    kw = notify.call_args.kwargs
    assert kw["admin_id"] == 1
    assert kw["user_chat_id"] == 42 and kw["user_message_id"] == 7
    assert kw["context_text"].startswith(FEEDBACK_ADMIN_TAG)
    assert "@ali" in kw["context_text"] and "chat: 42" in kw["context_text"]


async def test_admin_alert_never_raises() -> None:
    event = MessageEvent(chat_id=42, message_id=7, text="باگ")
    with patch("apps.ai.routes._admin_chat_id_for_platform", side_effect=RuntimeError):
        assert await notify_admin_of_feedback(MagicMock(), event, "باگ") is False


async def test_handle_chat_text_routes_feedback_into_support_case() -> None:
    """A feedback-keyword message joins the support channel, not the AI chat."""
    from apps.bots.common.handlers import messages as handler

    renderer = MagicMock()
    renderer.send_text = AsyncMock()
    ctx = SimpleNamespace(renderer=renderer, bot_name="b", bot_username=None)
    event = MessageEvent(chat_id=1, message_id=2, text="باگ دارد")
    with (
        patch.object(handler.context, "store_message", AsyncMock()),
        patch.object(
            handler.context, "chat_completion", AsyncMock(return_value="answer")
        ) as completion,
        patch.object(handler.support, "submit", AsyncMock()) as submit,
    ):
        await handler._handle_chat_text(
            event, ctx, usso_uid="u", locale="fa", text_value="باگ دارد"
        )
    submit.assert_awaited_once()
    assert submit.call_args.kwargs["text_value"] == "باگ دارد"
    assert submit.call_args.kwargs["user_id"] == "u"
    completion.assert_not_awaited()


async def test_non_feedback_does_not_alert() -> None:
    from apps.bots.common.handlers import messages as handler

    renderer = MagicMock()
    renderer.send_text = AsyncMock()
    ctx = SimpleNamespace(renderer=renderer, bot_name="b", bot_username=None)
    event = MessageEvent(chat_id=1, message_id=2, text="hi")
    with (
        patch.object(handler.context, "store_message", AsyncMock()),
        patch.object(handler.context, "chat_completion", AsyncMock(return_value="a")),
        patch.object(handler.support, "submit", AsyncMock()) as alert,
        patch.object(
            handler,
            "deliver_md_result",
            AsyncMock(return_value=SimpleNamespace(message_id=9)),
        ),
    ):
        await handler._handle_chat_text(
            event, ctx, usso_uid="u", locale="fa", text_value="hi"
        )
    alert.assert_not_awaited()


async def test_digest_has_feedback_bucket() -> None:
    from apps.ai import user_needs_assurance as una

    item = {"chat_id": 5, "username": "ali", "preview": "باگ", "message_id": "1"}
    buckets = {
        k: [] for k in ("met", "unmet_stuck", "unmet_failed", "unmet_silence")
    } | {"feedback": [item]}
    renderer = MagicMock()
    renderer.send_text = AsyncMock()
    with (
        patch.object(una, "_classify_window", AsyncMock(return_value=buckets)),
        patch("apps.ai.routes._admin_chat_id_for_platform", return_value=1),
        patch(
            "apps.bots.common.renderer_registry.get_renderer_for_platform",
            return_value=renderer,
        ),
    ):
        counts = await una.run_needs_digest_once()
    assert counts["feedback"] == 1
    body = renderer.send_text.call_args.args[1]
    assert "🗣 حرف کاربرها (1):" in body
    assert "@ali" in body


async def test_digest_reports_spam_activity_and_cumulative() -> None:
    from apps.ai import user_needs_assurance as una

    buckets = {
        k: [] for k in ("met", "unmet_stuck", "unmet_failed", "unmet_silence", "feedback")
    } | {
        "met": [{"chat_id": 1, "message_id": "1"}],
        "spam": [{"chat_id": 9, "message_id": "2"}],
        "inbound_chats": ["1", "1", "9"],
    }
    renderer = MagicMock()
    renderer.send_text = AsyncMock()
    with (
        patch.object(una, "_classify_window", AsyncMock(return_value=buckets)),
        patch.object(
            una,
            "_cumulative_stats",
            AsyncMock(return_value={"users": 1234, "messages": 5678, "requests": None}),
        ),
        patch("apps.ai.routes._admin_chat_id_for_platform", return_value=1),
        patch(
            "apps.bots.common.renderer_registry.get_renderer_for_platform",
            return_value=renderer,
        ),
        # No newcomers in this window; users created by earlier tests in the
        # shared test database must not leak into the line checked below.
        patch(
            "apps.bots.common.models.BotUser.find",
            return_value=MagicMock(count=AsyncMock(return_value=0)),
        ),
    ):
        counts = await una.run_needs_digest_once()
    assert counts["spam"] == 1
    assert counts["active_users"] == 2
    assert counts["inbound_total"] == 3
    body = renderer.send_text.call_args.args[1]
    assert "👥 2 کاربر فعال · 1 درخواست" in body
    assert "اسپم" not in body  # zero-value and noise lines are left out
    assert "👤 کل کاربران: 1,234" in body
