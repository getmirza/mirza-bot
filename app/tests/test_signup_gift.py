"""A new bot account is given its signup gift, and asked for again if needed."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import signup_gift
from apps.bots.common.events import MessageEvent, Sender
from apps.bots.common.handlers import contact
from apps.bots.common.models import BotUser
from utils.clients.finance import ShopClient

GIVEN = {"granted": True, "coins": "100", "days": 14}
ALREADY = {"granted": False, "coins": None, "days": None}


def _event(chat_type: str = "private") -> MessageEvent:
    return MessageEvent(
        platform="bale",
        chat_id=1,
        message_id=1,
        text="hi",
        chat_type=chat_type,
        sender=Sender(id="1", is_bot=False, username="ali"),
    )


def _user(user_id: str = "u-1", **fields: object) -> BotUser:
    return BotUser(user_id=user_id, usso_user_id=user_id, platform="bale", **fields)


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://shop.test/rewards/signup-gifts")
    return httpx.HTTPStatusError(
        "refused", request=request, response=httpx.Response(status, request=request)
    )


async def _sign_up(
    shop: AsyncMock, bot_user: BotUser, *, is_new: bool = True, chat: str = "private"
) -> list[str]:
    """Run the after-signup steps; return what happened, in order."""
    order: list[str] = []
    shop.side_effect = _recording(order, "shop asked", shop.side_effect)
    renderer = SimpleNamespace(
        send_text=AsyncMock(side_effect=_recording(order, "welcome sent")),
    )
    ctx = SimpleNamespace(platform="bale", renderer=renderer, bot_name="mirza")
    with (
        patch.object(ShopClient, "grant_signup_gift", shop),
        patch.object(
            contact.team_invites, "pop_pending_invite", AsyncMock(return_value=None)
        ),
        patch.object(
            contact.referrals, "pop_pending_gift", AsyncMock(return_value=None)
        ),
        patch.object(contact.trial, "should_offer", lambda *args: False),
        patch("apps.bots.common.admin_notify.notify_admin_new_signup", AsyncMock()),
    ):
        await contact.finish_onboarding(_event(chat), ctx, "fa", bot_user, is_new)
    return order


def _recording(order: list[str], label: str, then: object = None) -> object:
    def record(*args: object, **kwargs: object) -> object:
        order.append(label)
        if isinstance(then, BaseException):
            raise then
        return then(*args, **kwargs) if callable(then) else None

    return record


@pytest.mark.asyncio
async def test_new_account_is_given_the_gift_before_its_welcome() -> None:
    shop = AsyncMock(side_effect=lambda user_id: GIVEN)
    bot_user = _user()

    order = await _sign_up(shop, bot_user)

    shop.assert_awaited_once_with("u-1")
    # The shop's own gift message reaches the user while the bot waits here.
    assert order == ["shop asked", "welcome sent"]
    assert bot_user.signup_gift_pending is False


@pytest.mark.asyncio
async def test_account_made_in_a_group_is_given_the_gift_too() -> None:
    shop = AsyncMock(side_effect=lambda user_id: GIVEN)

    order = await _sign_up(shop, _user(), chat="group")

    assert order == ["shop asked"]


@pytest.mark.asyncio
async def test_an_account_that_already_existed_is_not_asked_for() -> None:
    shop = AsyncMock(side_effect=lambda user_id: GIVEN)

    order = await _sign_up(shop, _user(), is_new=False)

    assert order == ["welcome sent"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (httpx.ConnectError("shop is down"), "ConnectError"),
        (httpx.ReadTimeout("slow"), "ReadTimeout"),
        (_http_error(404), "http 404"),
        (_http_error(401), "http 401"),
    ],
)
async def test_shop_failure_does_not_stop_the_signup_and_the_gift_stays_owed(
    error: Exception, detail: str
) -> None:
    shop = AsyncMock(side_effect=error)
    bot_user = _user()

    with patch.object(signup_gift.request_events, "emit") as emit:
        order = await _sign_up(shop, bot_user)

    assert order == ["shop asked", "welcome sent"]
    stored = await BotUser.find_one({"usso_user_id": "u-1"})
    assert stored is not None
    assert stored.signup_gift_pending is True
    events = [c for c in emit.call_args_list if c.args[0] == "signup_gift"]
    assert [(c.kwargs["status"], c.kwargs["detail"]) for c in events] == [
        ("fail", detail)
    ]


@pytest.mark.asyncio
async def test_account_without_a_usso_id_waits_and_the_shop_is_not_asked() -> None:
    shop = AsyncMock(side_effect=lambda user_id: GIVEN)
    bot_user = BotUser(user_id="local-1", usso_user_id="", platform="bale")

    await _sign_up(shop, bot_user)

    shop.assert_not_awaited()
    assert bot_user.signup_gift_pending is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "status", "detail"),
    [(GIVEN, "ok", "100 coins"), (ALREADY, "skip", "already given")],
)
async def test_each_ask_is_reported_as_an_event(
    answer: dict, status: str, detail: str
) -> None:
    with (
        patch.object(ShopClient, "grant_signup_gift", AsyncMock(return_value=answer)),
        patch.object(signup_gift.request_events, "emit") as emit,
    ):
        assert await signup_gift.ask(_user()) is True

    emit.assert_called_once_with(
        "signup_gift", status=status, detail=detail, refs=["user:u-1"]
    )


@pytest.mark.asyncio
async def test_retry_asks_again_until_the_shop_answers() -> None:
    # Accounts left by other tests in this database are not part of this one.
    await BotUser.find({"signup_gift_pending": True}).delete()
    owed = _user("owed", signup_gift_pending=True)
    had_it = _user("had-it", signup_gift_pending=True)
    still_down = _user("still-down", signup_gift_pending=True)
    no_id = BotUser(
        user_id="local", usso_user_id="", platform="bale", signup_gift_pending=True
    )
    settled = _user("settled")
    for bot_user in (owed, had_it, still_down, no_id, settled):
        await bot_user.save()

    async def shop(user_id: str) -> dict:
        if user_id == "still-down":
            raise httpx.ConnectError("shop is down")
        return GIVEN if user_id == "owed" else ALREADY

    asked = AsyncMock(side_effect=shop)
    with patch.object(ShopClient, "grant_signup_gift", asked):
        assert await signup_gift.retry_pending() == 2
        assert await signup_gift.retry_pending() == 0

    assert sorted(call.args[0] for call in asked.await_args_list) == [
        "had-it",
        "owed",
        "still-down",
        "still-down",
    ]
    pending = {
        user.user_id
        for user in await BotUser.find({"signup_gift_pending": True}).to_list()
    }
    assert pending == {"still-down", "local"}


@pytest.mark.asyncio
async def test_shop_client_asks_the_signup_gift_route(
    no_signup_gift_call: object,
) -> None:
    response = MagicMock()
    response.json.return_value = GIVEN
    client = AsyncMock()
    client.post.return_value = response
    service = MagicMock()
    service.__aenter__ = AsyncMock(return_value=client)
    service.__aexit__ = AsyncMock(return_value=False)

    with patch("utils.clients.finance.service_client", return_value=service) as opened:
        result = await no_signup_gift_call("u-1")  # type: ignore[operator]

    assert result == GIVEN
    client.post.assert_awaited_once_with(
        "/rewards/signup-gifts", json={"user_id": "u-1"}
    )
    response.raise_for_status.assert_called_once()
    # The welcome waits for this call, so it may not hang for a minute.
    assert opened.call_args.kwargs["request_timeout"] <= 10


@pytest.mark.asyncio
async def test_retry_loop_goes_on_after_a_failed_pass() -> None:
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) > 2:
            raise asyncio.CancelledError

    passes = AsyncMock(side_effect=[RuntimeError("database away"), 1])
    with (
        patch.object(signup_gift.asyncio, "sleep", wait),
        patch.object(signup_gift, "retry_pending", passes),
        pytest.raises(asyncio.CancelledError),
    ):
        await signup_gift.run_signup_gift_retry()

    assert passes.await_count == 2
    assert set(waits) == {signup_gift.RETRY_INTERVAL_SECONDS}


@pytest.mark.asyncio
async def test_a_broken_gift_step_never_breaks_the_signup() -> None:
    shop = AsyncMock(side_effect=httpx.ConnectError("shop is down"))
    bot_user = _user()

    with patch.object(BotUser, "save", AsyncMock(side_effect=RuntimeError("no db"))):
        order = await _sign_up(shop, bot_user)

    assert order == ["shop asked", "welcome sent"]
