"""Balance questions in free chat are answered from the real balance."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.balance_intent import is_balance_question
from apps.bots.common.events import MessageEvent, PlatformCapabilities, Sender
from apps.bots.common.handler import BotRuntimeContext, handle_message_event
from tests.test_app_handler import FakeRenderer, _ok_verified

BALANCE_QUESTIONS = [
    "چقدر سکه دارم؟",
    "چقدر سکه دارم",
    "چند تا سکه دارم؟",
    "سکه‌هام چقدره؟",
    "سکه هام چنده",
    "تعداد سکه‌هام",
    "موجودی",
    "موجودی؟",
    "موجودیم چقدره",
    "موجودی سکه‌هام",
    "اعتبارم",
    "اعتبارم چقدره؟",
    "چقدر اعتبار دارم؟",
    "اعتبار دارم؟",
    "بدهی دارم؟",
    "بدهیم چقدره",
    "چقدر بدهکارم",
    "ببینم چقدر سکه دارم",
    "می‌خوام موجودی سکه‌هام رو ببینم",
    "موجودي",  # Arabic yeh is normalised
]

NOT_BALANCE_QUESTIONS = [
    "سلام",
    "سکه چیه؟",
    "سکه",
    "قیمت سکه امروز چقدره؟",
    "موجودی انبار چقدره؟",
    "اعتبار مدرک دانشگاه چقدره",
    "چطور سکه بخرم؟",
    "خرید سکه",
    "یک متن طولانی دربارهٔ اعتبار و موجودی و سکه و بدهی که باید خلاصه شود",
    "",
]


@pytest.mark.parametrize("message", BALANCE_QUESTIONS)
def test_balance_questions_are_detected(message: str) -> None:
    assert is_balance_question(message)


@pytest.mark.parametrize("message", NOT_BALANCE_QUESTIONS)
def test_other_questions_are_left_to_chat(message: str) -> None:
    assert not is_balance_question(message)


async def _send(
    message: str, *, platform: str, chat_type: str = "private"
) -> tuple[FakeRenderer, AsyncMock, AsyncMock]:
    renderer = FakeRenderer()
    ctx = BotRuntimeContext(
        bot_name="test_bot",
        platform=platform,
        renderer=renderer,
        capabilities=PlatformCapabilities(max_text_chars=4096),
        bot_username="mirza_bot",
    )
    event = MessageEvent(
        platform=platform,
        chat_id=100,
        chat_type=chat_type,
        message_id=10,
        text=message,
        sender=Sender(id=123),
    )
    chat = AsyncMock()
    balance = AsyncMock(return_value="موجودی تو: ۱۲ سکه")
    with (
        patch(
            "apps.bots.common.handlers.messages.resolve_verified_user",
            AsyncMock(return_value=_ok_verified(telegram_user_id="123")),
        ),
        patch("apps.bots.common.handlers.messages._handle_chat_text", chat),
        patch("apps.bots.common.billing.fetch_balance", balance),
    ):
        await handle_message_event(event, ctx)
    return renderer, chat, balance


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_balance_question_shows_real_balance_not_chat(platform: str) -> None:
    renderer, chat, balance = await _send("چقدر سکه دارم؟", platform=platform)

    chat.assert_not_called()
    balance.assert_awaited_once()
    assert [sent[1] for sent in renderer.sent] == ["موجودی تو: ۱۲ سکه"]


@pytest.mark.asyncio
async def test_ordinary_text_still_goes_to_chat() -> None:
    renderer, chat, balance = await _send("سکه چیه؟", platform="telegram")

    chat.assert_awaited_once()
    balance.assert_not_called()
    assert renderer.sent == []


@pytest.mark.asyncio
async def test_group_chat_never_shows_balance() -> None:
    _, chat, balance = await _send(
        "@mirza_bot چقدر سکه دارم؟", platform="telegram", chat_type="group"
    )

    balance.assert_not_called()
    chat.assert_awaited_once()
