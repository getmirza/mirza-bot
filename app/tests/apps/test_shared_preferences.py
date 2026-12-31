"""Language and speech engine follow the account across Telegram and Bale."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import account_link, onboarding, settings
from apps.bots.common.events import CallbackEvent, MessageEvent, Sender
from apps.bots.common.models import BotUser


def _ids() -> tuple[str, str, str]:
    seed = uuid.uuid4().hex
    return f"acc-{seed}", f"tg-{seed}", f"bale-{seed}"


async def _user(uid: str, messenger_id: str, platform: str, **values) -> BotUser:
    user = BotUser(
        user_id=uid or messenger_id,
        usso_user_id=uid,
        platform_user_id=messenger_id,
        telegram_user_id=messenger_id if platform == "telegram" else "",
        platform=platform,
        **values,
    )
    await user.save()
    return user


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_in", ["telegram", "bale"])
async def test_change_in_one_bot_applies_in_the_other(changed_in: str) -> None:
    uid, tg, bale = _ids()
    await _user(uid, tg, "telegram")
    await _user(uid, bale, "bale")
    source, other = (tg, bale) if changed_in == "telegram" else (bale, tg)

    await settings.set_preferred_language(source, "en")
    await settings.set_preferred_stt_engine(source, "economy")

    assert await settings.get_user_locale(other) == "en"
    assert await settings.get_stt_engine(other) == "economy"


@pytest.mark.asyncio
async def test_other_accounts_are_untouched() -> None:
    uid, tg, bale = _ids()
    await _user(uid, tg, "telegram")
    await _user(f"{uid}-other", bale, "bale")

    await settings.set_preferred_language(tg, "en")

    assert await settings.get_user_locale(bale) == "fa"


@pytest.mark.asyncio
async def test_users_without_an_account_do_not_share() -> None:
    _, tg, bale = _ids()
    await _user("", tg, "telegram")
    await _user("", bale, "bale")

    await settings.set_preferred_language(tg, "en")

    assert await settings.get_user_locale(tg) == "en"
    assert await settings.get_user_locale(bale) == "fa"


@pytest.mark.asyncio
async def test_second_bot_connected_by_code_starts_with_the_account_choices() -> None:
    uid, tg, bale = _ids()
    await _user(
        uid, tg, "telegram", preferred_language="en", preferred_stt_engine="economy"
    )
    event = CallbackEvent(
        platform="bale", chat_id=1, message_id=2, data="x", sender=Sender(id=bale)
    )

    await account_link._save_linked_bot_user(event, uid)

    assert await settings.get_user_locale(bale) == "en"
    assert await settings.get_stt_engine(bale) == "economy"


@pytest.mark.asyncio
@pytest.mark.parametrize("already_there", [False, True])
async def test_second_bot_joined_by_phone_starts_with_the_account_choices(
    already_there: bool,
) -> None:
    uid, tg, bale = _ids()
    await _user(
        uid, tg, "telegram", preferred_language="en", preferred_stt_engine="economy"
    )
    if already_there:
        await _user("", bale, "bale")
    event = MessageEvent(
        platform="bale",
        chat_id=1,
        chat_type="private",
        message_id=1,
        text="",
        sender=Sender(id=bale),
    )
    with (
        patch.object(onboarding, "_sync_usso_user", AsyncMock(return_value=uid)),
        patch.object(onboarding, "invalidate_usso_user_cache", AsyncMock()),
    ):
        await onboarding.get_or_create_bot_user_from_contact(event, "+989120000000")

    assert await settings.get_user_locale(bale) == "en"
    assert await settings.get_stt_engine(bale) == "economy"


@pytest.mark.asyncio
async def test_new_bale_user_gets_an_account_without_phone_and_own_defaults() -> None:
    uid, _, bale = _ids()

    @asynccontextmanager
    async def client():
        yield SimpleNamespace(
            get_or_create_user_by_identifier=AsyncMock(
                return_value=SimpleNamespace(uid=uid)
            ),
            ensure_identifier=AsyncMock(),
        )

    event = MessageEvent(
        platform="bale",
        chat_id=1,
        chat_type="private",
        message_id=1,
        text="/start",
        sender=Sender(id=bale),
    )
    with (
        patch.object(onboarding, "usso_accounts_client", client),
        patch.object(onboarding, "invalidate_usso_user_cache", AsyncMock()),
    ):
        user, is_new = await onboarding.get_or_create_bot_user_from_messenger(event)

    assert is_new
    assert user.usso_user_id == uid
    assert user.phone_number is None
    assert await settings.get_user_locale(bale) == "fa"


@pytest.mark.asyncio
async def test_same_number_on_the_other_messenger_is_another_person() -> None:
    """A Bale id equal to a Telegram id must never open the Telegram account."""
    from apps.bots.common import auth_gate

    uid, same_id, _ = _ids()
    await _user(uid, same_id, "telegram")
    event = MessageEvent(
        platform="bale",
        chat_id=1,
        chat_type="private",
        message_id=1,
        text="hi",
        sender=Sender(id=same_id),
    )
    outage = AsyncMock(side_effect=RuntimeError("USSO down"))
    with patch.object(auth_gate, "get_existing_usso_user", outage):
        status, verified = await auth_gate.resolve_verified_user(event)
    assert status == auth_gate.VerifiedUserStatus.needs_contact
    assert verified is None

    with (
        patch.object(
            onboarding, "_sync_usso_user", AsyncMock(return_value=f"{uid}-bale")
        ),
        patch.object(onboarding, "invalidate_usso_user_cache", AsyncMock()),
    ):
        user, is_new = await onboarding.get_or_create_bot_user_from_messenger(event)
    assert is_new
    assert user.usso_user_id == f"{uid}-bale"
    telegram_user = await onboarding.get_bot_user(same_id, "telegram")
    assert telegram_user is not None and telegram_user.usso_user_id == uid


@pytest.mark.asyncio
async def test_account_repaired_after_an_outage_takes_the_account_choices() -> None:
    from apps.bots.common import auth_gate

    uid, tg, bale = _ids()
    await _user(
        uid, tg, "telegram", preferred_language="en", preferred_stt_engine="economy"
    )
    user = await _user("", bale, "bale", phone_number="+989120000000")
    with patch.object(onboarding, "_sync_usso_user", AsyncMock(return_value=uid)):
        await auth_gate._repair_local_only_usso_link(
            user, messenger_id=bale, platform="bale"
        )
    assert await settings.get_user_locale(bale) == "en"
    assert await settings.get_stt_engine(bale) == "economy"
    # Only the two choices travel; the open workspace stays per bot.
    assert user.telegram_workspace_id is None


@pytest.mark.asyncio
async def test_known_phone_is_not_dropped_when_the_account_was_never_synced() -> None:
    """Otherwise a user who shared a phone would get a second, empty account."""
    uid, _, bale = _ids()
    await _user("", bale, "bale", phone_number="+989120000000", phone_verified=True)
    event = MessageEvent(
        platform="bale",
        chat_id=1,
        chat_type="private",
        message_id=1,
        text="hi",
        sender=Sender(id=bale),
    )
    sync = AsyncMock(return_value=uid)
    with (
        patch.object(onboarding, "_sync_usso_user", sync),
        patch.object(onboarding, "invalidate_usso_user_cache", AsyncMock()),
    ):
        await onboarding.get_or_create_bot_user_from_messenger(event)
    assert sync.await_args.args[1] == "+989120000000"
