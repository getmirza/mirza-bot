"""Telegram and Bale signup without a phone number (contactless onboarding)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common import handler_context, onboarding
from apps.bots.common.auth_gate import VerifiedUserStatus, resolve_verified_user
from apps.bots.common.events import MessageEvent, Sender
from apps.bots.common.models import BotUser


def _event(platform: str = "telegram", *, is_bot: bool = False) -> MessageEvent:
    return MessageEvent(
        platform=platform,
        chat_id=1,
        message_id=1,
        text="hi",
        sender=Sender(id="123", is_bot=is_bot, username="ali"),
    )


def _usso_client(**methods: AsyncMock) -> MagicMock:
    client = MagicMock()
    for name, mock in methods.items():
        setattr(client, name, mock)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_user_without_phone_is_verified(platform: str) -> None:
    bot_user = BotUser(
        user_id="usso-1",
        platform_user_id="123",
        usso_user_id="usso-1",
        phone_verified=False,
        platform=platform,
    )
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=SimpleNamespace(uid="usso-1", workspace_id="w")),
        ),
        patch.object(BotUser, "save", AsyncMock()),
    ):
        status, verified = await resolve_verified_user(_event(platform))
    assert status == VerifiedUserStatus.ok
    assert verified is not None and verified.usso_uid == "usso-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_sync_without_phone_creates_by_messenger_id_only(platform: str) -> None:
    get_or_create = AsyncMock(return_value=SimpleNamespace(uid="usso-9"))
    by_identifier = AsyncMock(return_value=None)
    ensure = AsyncMock()
    client = _usso_client(
        get_or_create_user_by_identifier=get_or_create,
        get_user_by_identifier=by_identifier,
        ensure_identifier=ensure,
    )
    with patch.object(onboarding, "usso_accounts_client", return_value=client):
        uid = await onboarding._sync_usso_user("123", None, platform)
    assert uid == "usso-9"
    by_identifier.assert_not_called()
    get_or_create.assert_awaited_once_with(f"{platform}_id", "123")
    assert [c.args[1] for c in ensure.await_args_list] == [f"{platform}_id"]


@pytest.mark.asyncio
async def test_sync_keeps_messenger_account_when_phone_is_on_another() -> None:
    """A phone already on another account must not hijack or split the user."""

    async def lookup(identifier_type: str, _identifier: str) -> SimpleNamespace:
        uid = "tg-account" if identifier_type == "telegram_id" else "bale-account"
        return SimpleNamespace(uid=uid)

    ensure = AsyncMock()
    client = _usso_client(
        get_user_by_identifier=AsyncMock(side_effect=lookup),
        get_or_create_user_by_identifier=AsyncMock(),
        ensure_identifier=ensure,
    )
    with patch.object(onboarding, "usso_accounts_client", return_value=client):
        uid = await onboarding._sync_usso_user("123", "09120000000", "telegram")
    assert uid == "tg-account"
    assert all(c.args[0] == "tg-account" for c in ensure.await_args_list)
    assert "phone" not in [c.args[1] for c in ensure.await_args_list]


def _ctx(platform: str) -> SimpleNamespace:
    renderer = SimpleNamespace(send_contact_request=AsyncMock(), send_text=AsyncMock())
    return SimpleNamespace(platform=platform, renderer=renderer)


def _signup_patches(existing: BotUser | None = None, resolved=None):
    status = resolved or (VerifiedUserStatus.needs_contact, None)
    return (
        patch.object(
            handler_context, "resolve_verified_user", AsyncMock(return_value=status)
        ),
        patch(
            "apps.bots.common.onboarding.get_bot_user",
            AsyncMock(return_value=existing),
        ),
        patch(
            "apps.bots.common.onboarding.get_or_create_bot_user_from_messenger",
            AsyncMock(return_value=(BotUser(user_id="u", usso_user_id="u"), True)),
        ),
        patch("apps.bots.common.handlers.contact.finish_onboarding", AsyncMock()),
        patch(
            "apps.bots.common.referrals.pop_pending_referral",
            AsyncMock(return_value=None),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_onboards_without_asking_for_contact(platform: str) -> None:
    ctx = _ctx(platform)
    p_resolve, p_get, p_create, p_finish, p_ref = _signup_patches()
    with p_resolve, p_get, p_create as create, p_finish as finish, p_ref:
        done = await handler_context.onboard_or_prompt(ctx, _event(platform), "fa")
    assert done is True
    create.assert_awaited_once()
    finish.assert_awaited_once()
    ctx.renderer.send_contact_request.assert_not_called()


@pytest.mark.asyncio
async def test_new_bale_user_gets_an_account_from_start(db: None) -> None:
    """Real storage and handlers; only the account service is faked."""
    from apps.bots.common.handlers.messages import handle_message_event

    account = SimpleNamespace(uid="usso-bale", workspace_id="w")
    client = _usso_client(
        get_or_create_user_by_identifier=AsyncMock(return_value=account),
        ensure_identifier=AsyncMock(),
    )
    ctx = _ctx("bale")
    ctx.bot_name = ctx.bot_username = "mirza_test"
    ctx.bot_user_id = 99
    event = _event("bale")
    event.text = "/start"
    event.sender.id = "bale-new-1"
    with (
        patch.object(onboarding, "usso_accounts_client", return_value=client),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=account),
        ),
        patch(
            "apps.bots.common.account_link.has_pending", AsyncMock(return_value=False)
        ),
        patch(
            "apps.bots.common.referrals.pop_pending_referral",
            AsyncMock(return_value=None),
        ),
        patch(
            "apps.bots.common.handlers.contact.finish_onboarding", AsyncMock()
        ) as done,
    ):
        await handle_message_event(event, ctx)
        status, _ = await resolve_verified_user(event)
    saved = await onboarding.get_bot_user("bale-new-1")
    assert saved is not None
    assert (saved.platform, saved.usso_user_id) == ("bale", "usso-bale")
    assert saved.phone_number is None and not saved.phone_verified
    assert status == VerifiedUserStatus.ok
    done.assert_awaited_once()
    ctx.renderer.send_contact_request.assert_not_called()


@pytest.mark.asyncio
async def test_sender_without_a_real_id_gets_no_account() -> None:
    """A Bale tap without a sender arrives as id 0; it must not share an account."""
    from apps.bots.bale.normalizer import normalize_bale_callback

    ctx = _ctx("bale")
    payload = {
        "id": "cb",
        "data": "x",
        "from": {"id": 0},
        "message": {"message_id": 1, "chat": {"id": 1}},
    }
    event = normalize_bale_callback(payload, "mirza_test")
    p_resolve, p_get, p_create, p_finish, p_ref = _signup_patches()
    with p_resolve, p_get, p_create as create, p_finish, p_ref:
        done = await handler_context.onboard_or_prompt(ctx, event, "fa")
    assert done is False
    create.assert_not_called()


@pytest.mark.asyncio
async def test_known_account_missing_in_usso_is_recovered_by_phone() -> None:
    """Never swap an existing user onto a fresh, empty account."""
    ctx = _ctx("telegram")
    legacy = BotUser(user_id="old", usso_user_id="old", phone_verified=True)
    p_resolve, p_get, p_create, p_finish, p_ref = _signup_patches(existing=legacy)
    with p_resolve, p_get, p_create as create, p_finish, p_ref:
        done = await handler_context.onboard_or_prompt(ctx, _event(), "fa")
    assert done is False
    create.assert_not_called()
    ctx.renderer.send_contact_request.assert_awaited_once()


@pytest.mark.asyncio
async def test_parallel_first_messages_sign_up_once() -> None:
    import asyncio

    ctx = _ctx("telegram")
    made: list[BotUser] = []
    verified = SimpleNamespace(usso_uid="u", bot_user=BotUser(user_id="u"))

    async def resolve(_event: object) -> tuple:
        if made:
            return VerifiedUserStatus.ok, verified
        return VerifiedUserStatus.needs_contact, None

    async def create(_event: object, referrer_code: object = None) -> tuple:
        await asyncio.sleep(0)
        made.append(BotUser(user_id="u", usso_user_id="u"))
        return made[-1], True

    _, p_get, _, p_finish, p_ref = _signup_patches()
    with (
        patch.object(handler_context, "resolve_verified_user", resolve),
        p_get,
        patch(
            "apps.bots.common.onboarding.get_or_create_bot_user_from_messenger",
            create,
        ),
        p_finish as finish,
        p_ref,
    ):
        results = await asyncio.gather(
            *(handler_context.onboard_or_prompt(ctx, _event(), "fa") for _ in range(3))
        )
    assert results == [True, True, True]
    assert len(made) == 1
    finish.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_welcome_menu_for_callback_in_group() -> None:
    from apps.bots.common.events import CallbackEvent
    from apps.bots.common.handlers import contact

    group_tap = CallbackEvent(chat_id=-100, message_id=5, sender=Sender(id="123"))
    with (
        patch.object(contact, "send_main_menu", AsyncMock()) as menu,
        patch.object(contact.team_invites, "pop_pending_invite", AsyncMock()),
        patch.object(
            contact.referrals, "pop_pending_gift", AsyncMock(return_value=None)
        ),
    ):
        await contact.finish_onboarding(
            group_tap, _ctx("telegram"), "fa", BotUser(user_id="u"), False
        )
    menu.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_bot_sender_is_still_asked_for_contact(platform: str) -> None:
    ctx = _ctx(platform)
    with patch(
        "apps.bots.common.onboarding.get_or_create_bot_user_from_messenger",
        AsyncMock(),
    ) as create:
        done = await handler_context.onboard_or_prompt(
            ctx, _event(platform, is_bot=True), "fa"
        )
    assert done is False
    create.assert_not_called()
    ctx.renderer.send_contact_request.assert_awaited_once()


@pytest.mark.asyncio
async def test_first_telegram_message_is_processed_after_onboarding() -> None:
    ctx = _ctx("telegram")
    bot_user = BotUser(user_id="usso-1", usso_user_id="usso-1")
    verified = SimpleNamespace(usso_uid="usso-1", bot_user=bot_user)
    resolve = AsyncMock(
        side_effect=[
            (VerifiedUserStatus.needs_contact, None),
            (VerifiedUserStatus.ok, verified),
        ]
    )
    with (
        patch.object(handler_context, "resolve_verified_user", resolve),
        patch.object(
            handler_context, "onboard_or_prompt", AsyncMock(return_value=True)
        ),
    ):
        result = await handler_context.require_verified_user(_event(), ctx, "fa")
    assert result == ("usso-1", bot_user)


@pytest.mark.asyncio
async def test_typed_phone_is_not_rejected_on_telegram() -> None:
    from apps.bots.common.handlers import messages

    ctx = _ctx("telegram")
    with patch(
        "apps.bots.blog_automation.handle_message", AsyncMock(return_value=False)
    ):
        handled = await messages._handle_early_message(
            _event(), ctx, "+989121234567", "fa"
        )
    assert handled is False
    ctx.renderer.send_contact_request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_new", "referred", "team", "gifted", "message_key"),
    [
        (True, False, None, False, "messages.onboarding_success"),
        (True, True, None, False, "messages.onboarding_referral"),
        (True, False, None, True, "messages.onboarding_gift"),
        (True, False, "Acme", False, "messages.onboarding_team"),
        (False, False, None, False, "messages.start"),
        (False, True, None, False, "messages.start"),
        (False, False, None, True, "messages.gift_received"),
    ],
)
async def test_welcome_depends_on_who_arrives_and_how(
    is_new: bool, referred: bool, team: str | None, gifted: bool, message_key: str
) -> None:
    from apps.bots.common.handlers import contact

    ctx = _ctx("telegram")
    status = {"status": "rewarded" if gifted else "invalid_code"}
    with (
        patch.object(contact, "send_main_menu", AsyncMock()) as menu,
        patch.object(
            contact.team_invites,
            "pop_pending_invite",
            AsyncMock(return_value="tok" if team else None),
        ),
        patch.object(
            contact, "_accept_invite_and_notify", AsyncMock(return_value=team)
        ),
        patch.object(
            contact.referrals, "pop_pending_gift", AsyncMock(return_value="code")
        ),
        patch.object(
            contact.ShopClient, "redeem_gift_code", AsyncMock(return_value=status)
        ),
        patch("apps.bots.common.admin_notify.notify_admin_new_signup", AsyncMock()),
        patch("apps.bots.common.billing.fetch_balance", AsyncMock(return_value="bal")),
    ):
        await contact.finish_onboarding(
            _event(),
            ctx,
            "fa",
            BotUser(user_id="u", usso_user_id="u", telegram_workspace_id="w"),
            is_new,
            referred=referred,
        )
    assert menu.await_args.kwargs["message_key"] == message_key
    ctx.renderer.send_text.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "rich_fails", "rich_calls", "plain_calls"),
    [("telegram", False, 1, 0), ("telegram", True, 1, 1), ("bale", False, 0, 1)],
)
async def test_welcome_is_rich_on_telegram_and_plain_otherwise(
    platform: str, rich_fails: bool, rich_calls: int, plain_calls: int
) -> None:
    from apps.bots.common.handlers import menu

    ctx = _ctx(platform)
    ctx.renderer.send_rich_html = AsyncMock(
        side_effect=RuntimeError("rejected") if rich_fails else None
    )
    ctx.renderer.send_text = AsyncMock()
    with patch.object(menu.Settings, "telegram_rich_enabled", True):
        await menu.send_main_menu(
            ctx, 1, "fa", message_key="messages.onboarding_team", name="<A&B>"
        )
    assert ctx.renderer.send_rich_html.await_count == rich_calls
    assert ctx.renderer.send_text.await_count == plain_calls
    for call in (
        *ctx.renderer.send_rich_html.await_args_list,
        *ctx.renderer.send_text.await_args_list,
    ):
        assert "&lt;A&amp;B&gt;" in call.args[1]
        assert call.kwargs["reply_keyboard"] is not None


@pytest.mark.parametrize(("locale", "gift"), [("fa", "۵۰ سکه"), ("en", "50 coins")])
def test_only_new_user_welcomes_promise_the_signup_gift(locale: str, gift: str) -> None:
    from utils.i18n import text

    for key in ("onboarding_success", "onboarding_referral"):
        assert gift in text(f"messages.{key}", locale=locale)
        assert gift in text(f"messages.{key}_rich", locale=locale)
    for key in ("start", "gift_received", "onboarding_team", "onboarding_gift"):
        assert gift not in text(f"messages.{key}", locale=locale)
