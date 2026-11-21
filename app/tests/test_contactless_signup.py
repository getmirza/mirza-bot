"""Telegram signup without a phone number (contactless onboarding)."""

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
async def test_telegram_user_without_phone_is_verified() -> None:
    bot_user = BotUser(
        user_id="usso-1",
        telegram_user_id="123",
        usso_user_id="usso-1",
        phone_verified=False,
        platform="telegram",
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
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.ok
    assert verified is not None and verified.usso_uid == "usso-1"


@pytest.mark.asyncio
async def test_bale_user_without_phone_still_needs_contact() -> None:
    bot_user = BotUser(
        user_id="usso-1",
        platform_user_id="123",
        usso_user_id="usso-1",
        phone_verified=False,
        platform="bale",
    )
    with patch(
        "apps.bots.common.auth_gate.get_bot_user",
        AsyncMock(return_value=bot_user),
    ):
        status, _ = await resolve_verified_user(_event("bale"))
    assert status == VerifiedUserStatus.needs_contact


@pytest.mark.asyncio
async def test_sync_without_phone_creates_by_messenger_id_only() -> None:
    get_or_create = AsyncMock(return_value=SimpleNamespace(uid="usso-9"))
    by_identifier = AsyncMock(return_value=None)
    ensure = AsyncMock()
    client = _usso_client(
        get_or_create_user_by_identifier=get_or_create,
        get_user_by_identifier=by_identifier,
        ensure_identifier=ensure,
    )
    with patch.object(onboarding, "usso_accounts_client", return_value=client):
        uid = await onboarding._sync_usso_user("123", None, "telegram")
    assert uid == "usso-9"
    by_identifier.assert_not_called()
    get_or_create.assert_awaited_once_with("telegram_id", "123")
    assert [c.args[1] for c in ensure.await_args_list] == ["telegram_id"]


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


@pytest.mark.asyncio
async def test_telegram_onboards_without_asking_for_contact() -> None:
    ctx = _ctx("telegram")
    bot_user = BotUser(user_id="usso-1", usso_user_id="usso-1")
    with (
        patch(
            "apps.bots.common.onboarding.get_or_create_bot_user_from_messenger",
            AsyncMock(return_value=(bot_user, True)),
        ) as create,
        patch(
            "apps.bots.common.handlers.contact.finish_onboarding", AsyncMock()
        ) as finish,
        patch(
            "apps.bots.common.referrals.pop_pending_referral",
            AsyncMock(return_value=None),
        ),
    ):
        done = await handler_context.onboard_or_prompt(ctx, _event(), "fa")
    assert done is True
    create.assert_awaited_once()
    finish.assert_awaited_once()
    ctx.renderer.send_contact_request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "is_bot"), [("bale", False), ("telegram", True)])
async def test_contact_still_requested_where_contactless_is_not_allowed(
    platform: str, is_bot: bool
) -> None:
    ctx = _ctx(platform)
    with patch(
        "apps.bots.common.onboarding.get_or_create_bot_user_from_messenger",
        AsyncMock(),
    ) as create:
        done = await handler_context.onboard_or_prompt(
            ctx, _event(platform, is_bot=is_bot), "fa"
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
