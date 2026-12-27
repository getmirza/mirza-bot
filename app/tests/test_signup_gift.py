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


async def _new_user(user_id: str, **fields: object) -> BotUser:
    """Store an account as a signup leaves it: its gift still owed."""
    fields.setdefault("usso_user_id", user_id)
    fields.setdefault("signup_gift_pending", True)
    bot_user = BotUser(user_id=user_id, platform="bale", **fields)
    await bot_user.save()
    return bot_user


async def _owed(user_id: str) -> bool:
    stored = await BotUser.find_one({"user_id": user_id})
    assert stored is not None
    return stored.signup_gift_pending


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
    bot_user = await _new_user("new-1")

    order = await _sign_up(shop, bot_user)

    shop.assert_awaited_once_with("new-1")
    # The shop's own gift message reaches the user while the bot waits here.
    assert order == ["shop asked", "welcome sent"]
    assert await _owed("new-1") is False


@pytest.mark.asyncio
async def test_account_made_in_a_group_is_given_the_gift_too() -> None:
    shop = AsyncMock(side_effect=lambda user_id: GIVEN)

    order = await _sign_up(shop, await _new_user("group-1"), chat="group")

    assert order == ["shop asked"]
    assert await _owed("group-1") is False


@pytest.mark.asyncio
async def test_an_account_that_already_existed_is_not_asked_for() -> None:
    shop = AsyncMock(side_effect=lambda user_id: GIVEN)
    bot_user = await _new_user("old-1", signup_gift_pending=False)

    order = await _sign_up(shop, bot_user, is_new=False)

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
    bot_user = await _new_user(f"fail-{detail}")

    with patch.object(signup_gift.request_events, "emit") as emit:
        order = await _sign_up(shop, bot_user)

    assert order == ["shop asked", "welcome sent"]
    assert await _owed(f"fail-{detail}") is True
    events = [c for c in emit.call_args_list if c.args[0] == "signup_gift"]
    assert [(c.kwargs["status"], c.kwargs["detail"]) for c in events] == [
        ("fail", detail)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{}, {"detail": "busy"}, {"granted": "yes"}, None])
async def test_an_answer_that_does_not_say_yes_or_no_leaves_the_gift_owed(
    answer: object,
) -> None:
    bot_user = await _new_user(f"odd-{id(answer)}")

    with patch.object(ShopClient, "grant_signup_gift", AsyncMock(return_value=answer)):
        assert await signup_gift.ask(bot_user) is False

    assert await _owed(bot_user.user_id) is True


@pytest.mark.asyncio
async def test_a_signup_cut_off_while_the_shop_is_asked_still_owes_the_gift() -> None:
    bot_user = await _new_user("cut-1")

    with (
        patch.object(
            ShopClient,
            "grant_signup_gift",
            AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await signup_gift.ask(bot_user)

    assert await _owed("cut-1") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_every_account_the_bot_makes_starts_with_its_gift_owed(
    platform: str,
) -> None:
    from apps.bots.common import onboarding

    def event(sender: str) -> MessageEvent:
        return MessageEvent(
            platform=platform,
            chat_id=1,
            message_id=1,
            text="hi",
            sender=Sender(id=sender, is_bot=False, username="ali"),
        )

    with (
        patch.object(
            onboarding, "_sync_usso_user", AsyncMock(side_effect=["acct-a", "acct-b"])
        ),
        patch.object(onboarding, "invalidate_usso_user_cache", AsyncMock()),
        patch.object(onboarding, "get_bot_user", AsyncMock(return_value=None)),
    ):
        by_messenger, new_a = await onboarding.get_or_create_bot_user_from_messenger(
            event(f"{platform}-70001")
        )
        by_contact, new_b = await onboarding.get_or_create_bot_user_from_contact(
            event(f"{platform}-70002"), "+989120000000"
        )

    assert (new_a, new_b) == (True, True)
    assert by_messenger.signup_gift_pending is True
    assert by_contact.signup_gift_pending is True
    await BotUser.find({"usso_user_id": {"$in": ["acct-a", "acct-b"]}}).delete()


@pytest.mark.asyncio
async def test_clearing_the_mark_does_not_undo_a_newer_change_to_the_account() -> None:
    stale = await _new_user("stale-1", preferred_language="fa")
    # While the shop is being asked, the user changes a setting.
    await BotUser.get_pymongo_collection().update_one(
        {"_id": stale.id}, {"$set": {"preferred_language": "en"}}
    )

    with patch.object(ShopClient, "grant_signup_gift", AsyncMock(return_value=GIVEN)):
        assert await signup_gift.ask(stale) is True

    stored = await BotUser.find_one({"user_id": "stale-1"})
    assert stored is not None
    assert (stored.preferred_language, stored.signup_gift_pending) == ("en", False)


@pytest.mark.asyncio
async def test_account_without_a_usso_id_waits_and_the_shop_is_not_asked() -> None:
    shop = AsyncMock(side_effect=lambda user_id: GIVEN)
    bot_user = await _new_user("local-1", usso_user_id="")

    await _sign_up(shop, bot_user)

    shop.assert_not_awaited()
    assert await _owed("local-1") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "status", "detail"),
    [(GIVEN, "ok", "100 coins"), (ALREADY, "skip", "already given")],
)
async def test_each_ask_is_reported_as_an_event(
    answer: dict, status: str, detail: str
) -> None:
    bot_user = await _new_user(f"event-{status}")
    with (
        patch.object(ShopClient, "grant_signup_gift", AsyncMock(return_value=answer)),
        patch.object(signup_gift.request_events, "emit") as emit,
    ):
        assert await signup_gift.ask(bot_user) is True

    emit.assert_called_once_with(
        "signup_gift", status=status, detail=detail, refs=[f"user:event-{status}"]
    )


@pytest.mark.asyncio
async def test_retry_asks_again_until_the_shop_answers() -> None:
    # Accounts left by other tests in this database are not part of this one.
    await BotUser.find({"signup_gift_pending": True}).delete()
    for user_id in ("owed", "had-it", "still-down"):
        await _new_user(user_id)
    await _new_user("no-id", usso_user_id="")
    await _new_user("settled", signup_gift_pending=False)

    async def shop(user_id: str) -> dict:
        if user_id == "still-down":
            raise httpx.ConnectError("shop is down")
        return GIVEN if user_id == "owed" else ALREADY

    asked = AsyncMock(side_effect=shop)
    with (
        patch.object(ShopClient, "grant_signup_gift", asked),
        patch.object(signup_gift, "logger") as log,
    ):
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
    assert pending == {"still-down", "no-id"}
    # A shop that stays down is one warning a pass per account, not an error.
    log.exception.assert_not_called()
    assert log.warning.call_count == 2


@pytest.mark.asyncio
async def test_gift_message_that_cannot_reach_the_user_is_not_an_error() -> None:
    from apps.bots.common import referral_notify

    await _new_user("no-chat", platform_user_id="555")
    renderer = SimpleNamespace(send_text=AsyncMock(side_effect=RuntimeError("blocked")))
    payload = referral_notify.GiftNoticePayload(
        user_id="no-chat", source="signup", coins="100", days=14
    )
    with (
        patch.object(
            referral_notify, "get_renderer_for_platform", lambda platform: renderer
        ),
        patch.object(referral_notify, "_claim", AsyncMock(return_value=True)),
    ):
        assert await referral_notify.gift_notice(payload) == {"status": "undelivered"}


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
    assert opened.call_args.kwargs["request_timeout"] <= 5


@pytest.mark.asyncio
async def test_retry_loop_goes_on_after_a_failed_pass() -> None:
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) > 2:
            raise asyncio.CancelledError

    passes = AsyncMock(side_effect=[RuntimeError("database away"), 1])
    # Only this module's view of asyncio is replaced, not the real sleep.
    clock = SimpleNamespace(sleep=wait, CancelledError=asyncio.CancelledError)
    with (
        patch.object(signup_gift, "asyncio", clock),
        patch.object(signup_gift, "retry_pending", passes),
        pytest.raises(asyncio.CancelledError),
    ):
        await signup_gift.run_signup_gift_retry()

    assert passes.await_count == 2
    assert set(waits) == {signup_gift.RETRY_INTERVAL_SECONDS}


@pytest.mark.asyncio
async def test_a_broken_gift_step_never_breaks_the_signup() -> None:
    shop = AsyncMock(side_effect=httpx.ConnectError("shop is down"))
    bot_user = await _new_user("broken-1")

    with patch.object(
        BotUser, "get_pymongo_collection", MagicMock(side_effect=RuntimeError("no db"))
    ):
        order = await _sign_up(shop, bot_user)

    assert order == ["shop asked", "welcome sent"]
