"""
The chat model is chosen by the bot, not by the user (owner, 2026-11-01).

The model picker showed raw model names that confused users, so it was
removed. Every chat runs on the automatic combo; old picker buttons and the
/models command now lead to the settings screen.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from apps.bots.common import context, keyboards, settings
from apps.bots.common.callbacks.prefs import handle_settings_callback
from apps.bots.common.events import CallbackEvent, MessageEvent, Sender
from apps.bots.common.models import BotUser


def _callbacks(keyboard: keyboards.InlineKeyboard) -> list[str]:
    return [b.callback_data for row in keyboard.rows for b in row if b.callback_data]


def test_settings_screen_has_no_model_button() -> None:
    callbacks = _callbacks(keyboards.settings_language_keyboard("fa"))
    assert not [c for c in callbacks if c.startswith("settings:model")]
    assert "settings:stt:menu" in callbacks


async def test_chat_uses_automatic_model_even_after_an_old_choice() -> None:
    await BotUser(
        user_id="u-old-pick",
        platform_user_id="tg-old-pick",
        telegram_user_id="tg-old-pick",
        preferred_model="anthropic/claude-sonnet-5",
    ).save()
    event = MessageEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        sender=Sender(id="tg-old-pick"),
        text="hi",
    )
    complete = AsyncMock(return_value="answer")
    with patch("apps.bots.common.context.CompletionClient.complete", complete):
        await context.chat_completion(
            event, "hi", messages=[{"role": "user", "content": "hi"}]
        )

    assert complete.await_args.kwargs["model"] == settings.DEFAULT_MODEL == "mirza-chat"


async def test_old_model_button_opens_settings_and_saves_nothing() -> None:
    await BotUser(
        user_id="u-old-button",
        platform_user_id="tg-old-button",
        telegram_user_id="tg-old-button",
        preferred_model="mirza-chat",
    ).save()
    renderer = AsyncMock()
    ctx = SimpleNamespace(renderer=renderer)
    data = "settings:model:anthropic/claude-sonnet-5"
    event = CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb",
        data=data,
        sender=Sender(id="tg-old-button"),
        metadata={},
    )

    assert await handle_settings_callback(data, event, ctx, "fa", "tg-old-button")

    stored = await BotUser.find_one({"platform_user_id": "tg-old-button"})
    assert stored is not None and stored.preferred_model == "mirza-chat"
    shown = renderer.edit_message.await_args
    assert shown.args[2] == "چی رو می‌خوای تغییر بدی؟"
    assert not [
        c
        for c in _callbacks(shown.kwargs["inline_keyboard"])
        if c.startswith("settings:model")
    ]


async def test_models_command_opens_settings() -> None:
    from apps.bots.common.handlers.messages import _handle_slash_commands

    renderer = AsyncMock()
    ctx = SimpleNamespace(renderer=renderer)
    event = MessageEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        sender=Sender(id="9"),
        text="/models",
    )

    assert await _handle_slash_commands(event, ctx, "/models", "fa")

    sent = renderer.send_inline_text.await_args
    assert sent.args[1] == "چی رو می‌خوای تغییر بدی؟"
