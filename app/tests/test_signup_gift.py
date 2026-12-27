"""A new bot account gets its signup gift, and the welcome names what was given."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import signup_gift
from apps.bots.common.events import MessageEvent, Sender
from apps.bots.common.handlers import contact, menu
from apps.bots.common.models import BotUser
from utils.clients.finance import ShopClient


def _event(platform: str) -> MessageEvent:
    return MessageEvent(
        platform=platform,
        chat_id=1,
        message_id=1,
        text="hi",
        chat_type="private",
        sender=Sender(id="1", is_bot=False, username="ali"),
    )


def _ctx(platform: str) -> SimpleNamespace:
    renderer = SimpleNamespace(
        send_text=AsyncMock(),
        send_rich_html=AsyncMock(),
        send_voice=AsyncMock(),
        send_inline_text=AsyncMock(),
    )
    return SimpleNamespace(platform=platform, renderer=renderer, bot_name="mirza")


async def _welcome(
    platform: str, shop: AsyncMock, *, is_new: bool = True, locale: str = "fa"
) -> str:
    """Run the after-signup steps and return the welcome the user received."""
    ctx = _ctx(platform)
    with (
        patch.object(ShopClient, "grant_signup_gift", shop),
        patch.object(
            contact.team_invites, "pop_pending_invite", AsyncMock(return_value=None)
        ),
        patch.object(
            contact.referrals, "pop_pending_gift", AsyncMock(return_value=None)
        ),
        patch.object(contact.trial, "should_offer", lambda *args: False),
        patch.object(menu.Settings, "telegram_rich_enabled", True),
        patch("apps.bots.common.admin_notify.notify_admin_new_signup", AsyncMock()),
    ):
        await contact.finish_onboarding(
            _event(platform),
            ctx,
            locale,
            BotUser(user_id="u-1", usso_user_id="u-1", platform=platform),
            is_new,
        )
    sent = (
        ctx.renderer.send_rich_html
        if platform == "telegram"
        else ctx.renderer.send_text
    )
    assert sent.await_count == 1
    return sent.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_new_account_gets_the_gift_and_the_welcome_names_what_was_given(
    platform: str,
) -> None:
    shop = AsyncMock(return_value={"granted": True, "coins": "100", "days": 14})

    welcome = await _welcome(platform, shop)

    shop.assert_awaited_once_with("u-1")
    assert "۱۰۰ سکه هدیه داری؛ حدود ۸۰ دقیقه ویس، تا ۱۴ روز" in welcome
    assert "{" not in welcome


@pytest.mark.asyncio
async def test_english_welcome_names_the_gift_in_latin_digits() -> None:
    shop = AsyncMock(return_value={"granted": True, "coins": "50", "days": 14})

    welcome = await _welcome("bale", shop, locale="en")

    assert (
        "You have 50 coins as a gift: about 40 minutes of voice, for 14 days."
        in welcome
    )
    assert "{" not in welcome


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_welcome_promises_no_gift_when_the_shop_gave_none(platform: str) -> None:
    shop = AsyncMock(return_value={"granted": False, "coins": None, "days": None})

    welcome = await _welcome(platform, shop)

    assert "هدیه داری" not in welcome
    assert "{" not in welcome
    if platform == "telegram":
        assert "<summary>💳 هزینه‌ها</summary>" in welcome


@pytest.mark.asyncio
async def test_shop_failure_does_not_stop_the_signup_and_is_reported() -> None:
    shop = AsyncMock(side_effect=httpx.ConnectError("shop is down"))

    with patch.object(signup_gift.request_events, "emit") as emit:
        welcome = await _welcome("bale", shop)

    assert "هدیه داری" not in welcome
    assert "من میرزام" in welcome
    gift_events = [c for c in emit.call_args_list if c.args[0] == "signup_gift"]
    assert [c.kwargs["status"] for c in gift_events] == ["fail"]
    assert gift_events[0].kwargs["detail"] == "ConnectError"


@pytest.mark.asyncio
async def test_an_account_that_already_existed_is_not_given_the_gift_again() -> None:
    shop = AsyncMock(return_value={"granted": True, "coins": "100", "days": 14})

    welcome = await _welcome("bale", shop, is_new=False)

    shop.assert_not_awaited()
    assert "هدیه داری" not in welcome


@pytest.mark.asyncio
async def test_grant_reports_the_outcome_as_an_event() -> None:
    answers = [
        ({"granted": True, "coins": "100", "days": 14}, "ok", "100 coins"),
        ({"granted": False}, "skip", "none given"),
        ({"granted": True}, "fail", "answer"),
    ]
    for answer, status, detail in answers:
        with (
            patch.object(
                ShopClient, "grant_signup_gift", AsyncMock(return_value=answer)
            ),
            patch.object(signup_gift.request_events, "emit") as emit,
        ):
            gift = await signup_gift.grant("u-1", refs=["user:u-1"])
        assert (gift is not None) == (status == "ok")
        emit.assert_called_once()
        assert emit.call_args.args == ("signup_gift",)
        assert emit.call_args.kwargs["status"] == status
        assert emit.call_args.kwargs["detail"] == detail
        assert emit.call_args.kwargs["refs"] == ["user:u-1"]


@pytest.mark.parametrize(
    ("coins", "minutes"), [("50", "۴۰"), ("100", "۸۰"), ("150", "۱۲۰"), ("5", "۴")]
)
def test_welcome_says_about_how_many_minutes_of_voice_the_gift_buys(
    coins: str, minutes: str
) -> None:
    values = signup_gift.welcome_values(
        "fa", signup_gift.SignupGift(Decimal(coins), 14)
    )

    assert f"حدود {minutes} دقیقه ویس" in values["gift_summary"]
    assert values["gift_line"] == values["gift_summary"] + ".\n"


@pytest.mark.asyncio
async def test_shop_client_asks_the_signup_gift_route(
    no_signup_gift_call: object,
) -> None:
    response = MagicMock()
    response.json.return_value = {"granted": True, "coins": "100", "days": 14}
    client = AsyncMock()
    client.post.return_value = response
    service = MagicMock()
    service.__aenter__ = AsyncMock(return_value=client)
    service.__aexit__ = AsyncMock(return_value=False)

    with patch("utils.clients.finance.service_client", return_value=service) as opened:
        result = await no_signup_gift_call("u-1")  # type: ignore[operator]

    assert result == {"granted": True, "coins": "100", "days": 14}
    client.post.assert_awaited_once_with(
        "/rewards/signup-gifts", json={"user_id": "u-1"}
    )
    response.raise_for_status.assert_called_once()
    # The welcome waits for this call, so it may not hang for a minute.
    assert opened.call_args.kwargs["request_timeout"] <= 10
