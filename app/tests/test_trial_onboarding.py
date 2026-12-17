"""Tests for the first-run trial: a sample voice, its text, its summary."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common import trial
from apps.bots.common.events import CallbackEvent, Sender
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities
from apps.bots.common.handlers import contact, messages
from utils.i18n import text


def _ctx(platform: str = "telegram") -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform=platform,
        renderer=AsyncMock(),
        capabilities=PlatformCapabilities(),
    )


def _callback(data: str) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=9,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


def _data(call) -> list[str]:
    return [b.callback_data for row in call.args[2].rows for b in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_offer_sends_the_voice_then_one_clear_button(platform: str) -> None:
    ctx = _ctx(platform)
    assert await trial.send_offer(ctx, 9, "fa")
    voice = ctx.renderer.send_voice.await_args
    assert voice.args[1][:4] == b"OggS"
    invite = ctx.renderer.send_inline_text.await_args
    assert _data(invite) == ["trial:text"]


@pytest.mark.asyncio
async def test_offer_is_persian_only() -> None:
    ctx = _ctx()
    assert not await trial.send_offer(ctx, 9, "en")
    ctx.renderer.send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_offer_without_voice_shows_no_button() -> None:
    ctx = _ctx()
    ctx.renderer.send_voice.side_effect = RuntimeError("down")
    assert not await trial.send_offer(ctx, 9, "fa")
    ctx.renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_text_step_offers_the_summary() -> None:
    ctx = _ctx()
    assert await trial.handle_callback(_callback("trial:text"), ctx, "fa")
    sent = ctx.renderer.send_inline_text.await_args
    assert "صاحب‌خونه" in sent.args[1]
    assert _data(sent) == ["trial:summary"]


@pytest.mark.asyncio
async def test_summary_step_ends_with_the_call_to_action() -> None:
    ctx = _ctx()
    assert await trial.handle_callback(_callback("trial:summary"), ctx, "fa")
    sent = ctx.renderer.send_text.await_args.args[1]
    assert sent == text("messages.trial.summary").rstrip()
    assert "فوروارد" in sent


@pytest.mark.asyncio
async def test_other_callbacks_are_not_ours() -> None:
    assert not await trial.handle_callback(_callback("action:summarize"), _ctx(), "fa")


@pytest.mark.parametrize(
    ("flag", "is_new", "key", "expected"),
    [
        ("on", True, "messages.onboarding_success", True),
        ("on", True, "messages.onboarding_gift", True),
        ("on", True, "messages.onboarding_team", False),
        ("on", False, "messages.start", False),
        ("True", True, "messages.onboarding_success", True),
        ("off", True, "messages.onboarding_success", False),
    ],
)
def test_who_is_offered_the_trial(flag, is_new, key, expected) -> None:
    with patch.object(trial, "text", return_value=flag):
        assert trial.should_offer(is_new, key) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("flag", "calls"), [("on", 1), ("off", 0)])
async def test_new_user_gets_the_offer_after_the_welcome(flag, calls) -> None:
    ctx = _ctx()
    event = SimpleNamespace(
        platform="telegram", chat_id=9, message_id=1, chat_type="private",
        sender=Sender(id=9), metadata={},
    )
    user = MagicMock(usso_user_id="u1", telegram_workspace_id="ws")
    with (
        patch.object(contact, "_is_private_chat", return_value=True),
        patch.object(contact, "event_user_id", return_value=None),
        patch.object(contact, "send_main_menu", AsyncMock()),
        patch("apps.bots.common.admin_notify.notify_admin_new_signup", AsyncMock()),
        patch.object(trial, "text", return_value=flag),
        patch.object(trial, "send_offer", AsyncMock()) as offer,
    ):
        await contact.finish_onboarding(event, ctx, "fa", user, True)
    assert offer.await_count == calls


@pytest.mark.asyncio
async def test_start_try_link_welcomes_then_opens_the_trial() -> None:
    ctx = _ctx()
    order = []
    event = SimpleNamespace(
        platform="telegram", chat_id=9, message_id=1, chat_type="private",
        sender=Sender(id=9), metadata={},
    )
    verified = SimpleNamespace(usso_uid="u1", bot_user=MagicMock())
    with (
        patch.object(
            messages, "resolve_verified_user", AsyncMock(return_value=("ok", verified))
        ),
        patch.object(
            messages,
            "send_main_menu",
            AsyncMock(side_effect=lambda *a, **k: order.append("welcome")),
        ),
        patch.object(
            trial,
            "send_offer",
            AsyncMock(side_effect=lambda *a, **k: order.append("trial")),
        ),
    ):
        await messages._handle_start_command(event, ctx, "/start try", "fa")
    assert order == ["welcome", "trial"]
