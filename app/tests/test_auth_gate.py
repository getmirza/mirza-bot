"""Identity resolution: USSO SoT + TTL cache + outage fallback."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.auth_gate import VerifiedUserStatus, resolve_verified_user
from apps.bots.common.events import MessageEvent, Sender
from apps.bots.common.models import BotUser


def _event(user_id: str = "123") -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=1,
        message_id=1,
        text="hi",
        sender=Sender(id=user_id),
    )


def _bot_user(**kwargs: object) -> BotUser:
    defaults: dict[str, object] = {
        "user_id": "usso-1",
        "telegram_user_id": "123",
        "usso_user_id": "usso-1",
        "usso_synced": True,
        "phone_verified": True,
    }
    defaults.update(kwargs)
    return BotUser(**defaults)


@pytest.mark.asyncio
async def test_resolve_needs_contact_when_no_local_user() -> None:
    with patch(
        "apps.bots.common.auth_gate.get_bot_user",
        AsyncMock(return_value=None),
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.needs_contact
    assert verified is None


@pytest.mark.asyncio
async def test_resolve_ok_when_usso_returns_user() -> None:
    bot_user = _bot_user()
    usso = SimpleNamespace(uid="usso-1", workspace_id="ws-1")
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=usso),
        ),
        patch.object(BotUser, "save", AsyncMock()),
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.ok
    assert verified is not None
    assert verified.usso_uid == "usso-1"
    assert bot_user.telegram_workspace_id == "ws-1"


@pytest.mark.asyncio
async def test_resolve_skips_save_when_already_in_sync() -> None:
    """A user whose local state already matches USSO triggers no save."""
    bot_user = _bot_user(telegram_workspace_id="ws-cached")
    usso = SimpleNamespace(uid="usso-1", workspace_id="ws-cached")
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=usso),
        ),
        patch.object(BotUser, "save", AsyncMock()) as mock_save,
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.ok
    assert verified is not None
    mock_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_does_not_clobber_active_team_workspace() -> None:
    """
    A user already switched into a team workspace must not be reset.

    Membership comes from USSO workspace_ids (or owned_workspace_ids).
    Orphan personal ids are repaired; legitimate teams are kept.
    """
    bot_user = _bot_user(telegram_workspace_id="team-ws-1")
    usso = SimpleNamespace(
        uid="usso-1",
        workspace_id="usso-1",
        claims={"workspace_ids": ["usso-1", "team-ws-1"]},
    )
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=usso),
        ),
        patch.object(BotUser, "save", AsyncMock()) as mock_save,
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.ok
    assert verified is not None
    assert bot_user.telegram_workspace_id == "team-ws-1"
    mock_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_resets_orphan_personal_workspace() -> None:
    """Stale personal workspace (not in membership) resets to canonical personal."""
    bot_user = _bot_user(telegram_workspace_id="orphan-personal-ws")
    usso = SimpleNamespace(
        uid="usso-1",
        workspace_id="usso-1",
        claims={"workspace_ids": ["usso-1"]},
    )
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=usso),
        ),
        patch.object(BotUser, "save", AsyncMock()),
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.ok
    assert verified is not None
    assert bot_user.telegram_workspace_id == "usso-1"


@pytest.mark.asyncio
async def test_resolve_missing_workspace_uses_personal_scope() -> None:
    """A missing personal workspace falls back to the user's own scope."""
    bot_user = _bot_user()
    usso = SimpleNamespace(uid="usso-1", workspace_id=None)
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=usso),
        ),
        patch(
            "apps.bots.common.auth_gate.get_personal_workspace_id",
            AsyncMock(return_value="personal-ws-1"),
        ),
        patch.object(BotUser, "save", AsyncMock()),
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.ok
    assert verified is not None
    assert bot_user.telegram_workspace_id == "personal-ws-1"


@pytest.mark.asyncio
async def test_resolve_outage_allows_last_known() -> None:
    bot_user = _bot_user(usso_synced=False)
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(side_effect=RuntimeError("usso down")),
        ),
        patch(
            "apps.bots.common.auth_gate.get_personal_workspace_id",
            AsyncMock(return_value=None),
        ),
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.ok
    assert verified is not None
    assert verified.usso_revalidate_pending is True


@pytest.mark.asyncio
async def test_resolve_outage_repairs_stale_personal_workspace() -> None:
    bot_user = _bot_user(telegram_workspace_id="usso-1")
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(side_effect=RuntimeError("bale lookup unsupported")),
        ),
        patch(
            "apps.bots.common.auth_gate.get_personal_workspace_id",
            AsyncMock(return_value="personal-ws-1"),
        ),
        patch.object(BotUser, "save", AsyncMock()),
    ):
        status, verified = await resolve_verified_user(_event())

    assert status == VerifiedUserStatus.ok
    assert verified is not None
    assert bot_user.telegram_workspace_id == "personal-ws-1"


@pytest.mark.asyncio
async def test_resolve_outage_without_last_known_needs_contact() -> None:
    bot_user = _bot_user(usso_user_id="", usso_synced=False)
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(side_effect=RuntimeError("usso down")),
        ),
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.needs_contact
    assert verified is None


@pytest.mark.asyncio
async def test_resolve_repairs_local_only_phone_verified_user() -> None:
    """Bale users stuck without usso_user_id get linked on the next message."""
    bot_user = _bot_user(
        usso_user_id="",
        usso_synced=False,
        phone_number="989121234567",
        platform="bale",
    )
    usso = SimpleNamespace(uid="usso-repaired", workspace_id="ws-r")
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.onboarding._sync_usso_user",
            AsyncMock(return_value="usso-repaired"),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=usso),
        ),
        patch.object(BotUser, "save", AsyncMock()) as save,
    ):
        status, verified = await resolve_verified_user(
            MessageEvent(
                platform="bale",
                chat_id=1,
                message_id=1,
                text="hi",
                sender=Sender(id="712091689"),
            )
        )
    assert status == VerifiedUserStatus.ok
    assert verified is not None
    assert verified.usso_uid == "usso-repaired"
    assert bot_user.usso_user_id == "usso-repaired"
    assert bot_user.usso_synced is True
    save.assert_awaited()


@pytest.mark.asyncio
async def test_resolve_usso_not_found_for_synced_user_needs_contact() -> None:
    bot_user = _bot_user(usso_synced=True)
    with (
        patch(
            "apps.bots.common.auth_gate.get_bot_user",
            AsyncMock(return_value=bot_user),
        ),
        patch(
            "apps.bots.common.auth_gate.get_existing_usso_user",
            AsyncMock(return_value=None),
        ),
    ):
        status, verified = await resolve_verified_user(_event())
    assert status == VerifiedUserStatus.needs_contact
    assert verified is None
