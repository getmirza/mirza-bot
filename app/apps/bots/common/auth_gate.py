"""Verified-user resolution: USSO as source of truth with TTL cache."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

from usso import UserData

from apps.accounts.handlers import (
    get_existing_usso_user,
    get_personal_workspace_id,
    usso_identifier_type_for_platform,
)
from apps.bots.common import models
from apps.bots.common.events import CallbackEvent, InlineQueryEvent, MessageEvent
from apps.bots.common.onboarding import (
    adopt_account_preferences,
    allows_contactless_signup,
    get_bot_user,
)

logger = logging.getLogger(__name__)


class VerifiedUserStatus(StrEnum):
    """Outcome of resolving a messenger user for bot access."""

    ok = "ok"
    needs_contact = "needs_contact"
    no_platform_user = "no_platform_user"


@dataclass(frozen=True)
class VerifiedUser:
    """Resolved bot user ready for privileged flows."""

    usso_uid: str
    bot_user: models.BotUser
    from_cache: bool = False
    usso_revalidate_pending: bool = False


PlatformEvent = MessageEvent | CallbackEvent | InlineQueryEvent


def platform_user_id(event: PlatformEvent) -> str | None:
    """Messenger-scoped user id from a normalized event."""
    if event.sender:
        return str(event.sender.id)
    value = (
        event.metadata.get("user_id")
        or event.metadata.get("platform_user_id")
        or event.metadata.get("telegram_user_id")
    )
    return str(value) if value else None


async def _resolve_personal_workspace_id(usso_user: UserData) -> str:
    """Canonical personal workspace: USSO uid == user.uid when provisioned."""
    usso_uid = str(usso_user.uid)
    workspace_id = getattr(usso_user, "workspace_id", None)
    if workspace_id:
        return str(workspace_id)
    resolved = await get_personal_workspace_id(
        usso_uid,
        getattr(usso_user, "tenant_id", None),
    )
    return str(resolved) if resolved else usso_uid


def _membership_workspace_ids(
    bot_user: models.BotUser, usso_user: UserData | None = None
) -> set[str]:
    """Workspaces the user may legitimately keep as active (personal + teams)."""
    members: set[str] = set()
    if usso_user is not None:
        for raw in getattr(usso_user, "workspace_ids", None) or []:
            members.add(str(raw))
        claims = getattr(usso_user, "claims", None) or {}
        if isinstance(claims, dict):
            for raw in claims.get("workspace_ids") or []:
                members.add(str(raw))
            nested = claims.get("claims")
            if isinstance(nested, dict):
                for raw in nested.get("workspace_ids") or []:
                    members.add(str(raw))
        ws = getattr(usso_user, "workspace_id", None)
        if ws:
            members.add(str(ws))
        members.add(str(usso_user.uid))
    if bot_user.usso_user_id:
        members.add(str(bot_user.usso_user_id))
    members.update(str(x) for x in (bot_user.owned_workspace_ids or []))
    members.update(str(x) for x in (bot_user.known_workspaces or {}).keys())
    return members


async def _sync_usso_state_and_workspace(
    bot_user: models.BotUser, usso_user: UserData
) -> None:
    """
    Sync usso_user_id/usso_synced and default telegram_workspace_id.

    Personal workspace is always the USSO-provisioned one (uid == user.uid
    when present in workspace_ids). Team workspaces the user belongs to are
    kept; orphan / stale "personal" ids (historical get_personal_workspace
    bug) are reset to the canonical personal workspace.
    """
    usso_uid = str(usso_user.uid)
    personal = await _resolve_personal_workspace_id(usso_user)
    member_ids = _membership_workspace_ids(bot_user, usso_user)
    member_ids.add(personal)

    dirty = False
    if bot_user.usso_user_id != usso_uid or not bot_user.usso_synced:
        bot_user.usso_user_id = usso_uid
        bot_user.usso_synced = True
        dirty = True

    active = bot_user.telegram_workspace_id
    if active is None:
        bot_user.telegram_workspace_id = personal
        dirty = True
    elif active in {personal, usso_uid}:
        if active != personal:
            bot_user.telegram_workspace_id = personal
            dirty = True
    elif active in member_ids:
        # Explicit team / shared workspace — keep.
        pass
    else:
        logger.info(
            "Resetting orphan telegram_workspace_id %s -> personal %s for %s",
            active,
            personal,
            usso_uid,
        )
        bot_user.telegram_workspace_id = personal
        dirty = True

    if dirty:
        await bot_user.save()


async def _repair_cached_personal_workspace(bot_user: models.BotUser) -> None:
    """Repair a stale/orphan personal workspace while retaining selected teams."""
    if not bot_user.usso_user_id:
        return
    active_workspace = bot_user.telegram_workspace_id
    member_ids = _membership_workspace_ids(bot_user)
    if (
        active_workspace
        and active_workspace not in {bot_user.usso_user_id, None}
        and active_workspace in member_ids
    ):
        # Active team workspace — do not touch.
        return
    try:
        personal_workspace = await get_personal_workspace_id(bot_user.usso_user_id)
    except Exception:
        logger.exception(
            "Failed to repair personal workspace for %s", bot_user.usso_user_id
        )
        return
    personal_workspace = personal_workspace or bot_user.usso_user_id
    if personal_workspace and personal_workspace != active_workspace:
        bot_user.telegram_workspace_id = personal_workspace
        await bot_user.save()


async def _repair_local_only_usso_link(
    bot_user: models.BotUser,
    *,
    messenger_id: str,
    platform: str,
    username: str | None = None,
) -> models.BotUser:
    """
    Link a phone-verified local-only account to USSO when possible.

    Used when onboarding previously failed because of an unsupported
    identifier type (e.g. ``bale_id``) and left ``usso_user_id`` empty.
    """
    if bot_user.usso_user_id or not bot_user.phone_number:
        return bot_user
    try:
        from apps.bots.common.onboarding import _sync_usso_user

        repaired_uid = await _sync_usso_user(
            messenger_id,
            bot_user.phone_number,
            platform or bot_user.platform or "telegram",
            username=username,
        )
    except Exception:
        logger.exception(
            "Failed to repair USSO link for phone-verified user %s",
            messenger_id,
        )
        return bot_user
    if not repaired_uid:
        return bot_user
    bot_user.usso_user_id = repaired_uid
    bot_user.usso_synced = True
    if not bot_user.user_id or bot_user.user_id == messenger_id:
        bot_user.user_id = repaired_uid
    await adopt_account_preferences(bot_user)
    await bot_user.save()
    logger.info(
        "Repaired local-only bot user %s -> usso %s",
        messenger_id,
        repaired_uid,
    )
    return bot_user


def _identity_verified(bot_user: models.BotUser, platform: str) -> bool:
    """Return True for a verified phone or a contactless-signup messenger."""
    if bot_user.phone_verified:
        return True
    if getattr(bot_user, "linked_by_code", False) and bot_user.usso_user_id:
        return True
    return allows_contactless_signup(platform) and bool(bot_user.usso_user_id)


async def resolve_verified_user(
    event: PlatformEvent,
) -> tuple[VerifiedUserStatus, VerifiedUser | None]:
    """
    Resolve a verified user for bot flows.

    USSO is the source of truth; lookups are cached (see accounts.handlers).
    On USSO outage, allow users with a previously synced local profile.
    """
    messenger_id = platform_user_id(event)
    if not messenger_id:
        return VerifiedUserStatus.no_platform_user, None

    bot_user = await get_bot_user(messenger_id, event.platform)
    if not bot_user or not _identity_verified(bot_user, event.platform):
        return VerifiedUserStatus.needs_contact, None

    bot_user = await _repair_local_only_usso_link(
        bot_user,
        messenger_id=messenger_id,
        platform=event.platform,
        username=event.sender.username if event.sender else None,
    )

    identifier_type = usso_identifier_type_for_platform(event.platform)
    credentials = {"identifier_type": identifier_type, "identifier": messenger_id}

    usso_user = None
    usso_unavailable = False
    try:
        usso_user = await get_existing_usso_user(credentials)
    except Exception:
        usso_unavailable = True
        logger.exception(
            "USSO lookup failed for %s=%s; using last-known local state if any",
            identifier_type,
            messenger_id,
        )

    if usso_user is not None:
        usso_uid = str(usso_user.uid)
        await _sync_usso_state_and_workspace(bot_user, usso_user)
        return VerifiedUserStatus.ok, VerifiedUser(
            usso_uid=usso_uid,
            bot_user=bot_user,
            from_cache=True,
            usso_revalidate_pending=False,
        )

    if usso_unavailable:
        if bot_user.usso_user_id:
            # Identifier lookup can fail for Bale while the service-account
            # workspace listing remains available. Repair stale personal
            # workspace state before falling back to cached identity.
            await _repair_cached_personal_workspace(bot_user)
            return VerifiedUserStatus.ok, VerifiedUser(
                usso_uid=bot_user.usso_user_id,
                bot_user=bot_user,
                from_cache=True,
                usso_revalidate_pending=True,
            )
        return VerifiedUserStatus.needs_contact, None

    if bot_user.usso_synced and bot_user.usso_user_id:
        return VerifiedUserStatus.needs_contact, None

    if bot_user.usso_user_id:
        return VerifiedUserStatus.ok, VerifiedUser(
            usso_uid=bot_user.usso_user_id,
            bot_user=bot_user,
            from_cache=False,
            usso_revalidate_pending=True,
        )

    return VerifiedUserStatus.needs_contact, None


async def require_verified_user_for_start(
    event: MessageEvent,
) -> tuple[VerifiedUserStatus, VerifiedUser | None]:
    """Resolve verified user for /start menu vs contact prompt."""
    return await resolve_verified_user(event)
