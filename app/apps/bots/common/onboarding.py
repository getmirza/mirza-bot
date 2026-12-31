"""Onboarding: contact verification and USSO user provisioning."""

from __future__ import annotations

import logging

from apps.accounts.clients import usso_accounts_client
from apps.accounts.handlers import (
    invalidate_usso_user_cache,
    usso_identifier_type_for_platform,
)
from apps.bots.common import models
from apps.bots.common.events import CallbackEvent, MessageEvent
from utils.i18n import text
from utils.texttools import is_phone, normalize_phone

logger = logging.getLogger(__name__)

SUPPORTED_LOCALES = {"fa", "en"}


def detect_locale(language_code: str | None) -> str:
    """Map Telegram language_code to a supported bot locale."""
    if not language_code:
        return "fa"
    code = language_code.lower().split("-")[0]
    return code if code in SUPPORTED_LOCALES else "fa"


async def get_bot_user(
    messenger_user_id: str, platform: str | None = None
) -> models.BotUser | None:
    """
    Return the local bot user record for a messenger-scoped user id.

    Pass *platform* wherever the record decides whose account is used: the same
    number can belong to two different people on Telegram and Bale.
    """
    scope = {"platform": platform} if platform else {}
    by_platform = await models.BotUser.find_one({
        **scope,
        "platform_user_id": messenger_user_id,
    })
    if by_platform:
        return by_platform
    return await models.BotUser.find_one({
        **scope,
        "telegram_user_id": messenger_user_id,
    })


async def adopt_account_preferences(bot_user: models.BotUser) -> None:
    """Start a newly connected messenger with the account's language and engine."""
    if not bot_user.usso_user_id:
        return
    other = await models.BotUser.find_one({
        "usso_user_id": bot_user.usso_user_id,
        "platform": {"$ne": bot_user.platform},
    })
    if other is not None:
        bot_user.preferred_language = other.preferred_language
        bot_user.preferred_stt_engine = other.preferred_stt_engine
        bot_user.message_format = other.message_format


# Platforms whose messenger id alone is enough to create an account. The
# messenger vouches for the id, and a shared contact proves nothing beyond the
# account's own number, so asking for it only costs privacy.
CONTACTLESS_SIGNUP_PLATFORMS = frozenset({"telegram", "bale"})


def allows_contactless_signup(platform: str | None) -> bool:
    """Return True when users of *platform* may sign up without a phone."""
    return (platform or "telegram") in CONTACTLESS_SIGNUP_PLATFORMS


async def _sync_usso_user(
    messenger_id: str,
    phone_number: str | None,
    platform: str,
    referrer_code: str | None = None,
    username: str | None = None,
) -> str:
    """
    Best-effort sync to USSO. Returns the USSO uid, or "" if unavailable.

    The messenger's own account wins: a phone already linked to a different
    account is not attached here (merging accounts is a separate flow). With
    no messenger account yet, an account found by phone is joined so
    onboarding through a second messenger reaches the same account. Without
    a phone, the account is created from the messenger id alone.
    """
    identifier_type = usso_identifier_type_for_platform(platform)
    try:
        async with usso_accounts_client() as usso:
            normalized_phone = normalize_phone(phone_number) if phone_number else ""
            usso_uid = ""
            phone_owner = ""
            if normalized_phone:
                by_messenger = await usso.get_user_by_identifier(
                    identifier_type, messenger_id
                )
                by_phone = await usso.get_user_by_identifier("phone", normalized_phone)
                phone_owner = str(by_phone.uid) if by_phone else ""
                if by_messenger:
                    usso_uid = str(by_messenger.uid)
                elif phone_owner:
                    usso_uid = phone_owner
            if not usso_uid:
                if referrer_code:
                    usso_user = await usso.get_or_create_user_by_identifier(
                        identifier_type,
                        messenger_id,
                        referrer_code=referrer_code,
                    )
                else:
                    usso_user = await usso.get_or_create_user_by_identifier(
                        identifier_type,
                        messenger_id,
                    )
                usso_uid = str(usso_user.uid)

            # An empty username tells USSO to drop a removed public username.
            await usso.ensure_identifier(
                usso_uid,
                identifier_type,
                messenger_id,
                meta_data={"username": username or ""},
            )
            if normalized_phone and phone_owner in {"", usso_uid}:
                await usso.ensure_identifier(usso_uid, "phone", normalized_phone)
            elif normalized_phone:
                logger.warning(
                    "Phone shared by %s=%s already belongs to another account; "
                    "keeping account %s without it.",
                    identifier_type,
                    messenger_id,
                    usso_uid,
                )
            return usso_uid
    except Exception:
        logger.warning(
            "USSO service unavailable during onboarding for %s=%s; "
            "continuing with a local-only account (will sync later).",
            identifier_type,
            messenger_id,
            exc_info=True,
        )
        return ""


async def get_or_create_bot_user_from_messenger(
    event: MessageEvent | CallbackEvent,
    referrer_code: str | None = None,
) -> tuple[models.BotUser, bool]:
    """
    Create (or re-link) the account from the messenger id, without a phone.

    Returns the bot user and whether it is new. Raises when USSO cannot be
    reached: unlike the phone path there is nothing to reconcile later.
    """
    messenger_id = str(event.sender.id) if event.sender else ""
    if not messenger_id:
        raise ValueError("contactless signup needs a sender id")
    existing = await get_bot_user(messenger_id, event.platform)
    usso_uid = await _sync_usso_user(
        messenger_id,
        # Shared earlier, during an outage: it leads to the account they have.
        existing.phone_number if existing and existing.phone_verified else None,
        event.platform,
        referrer_code=referrer_code if existing is None else None,
        username=event.sender.username if event.sender else None,
    )
    if not usso_uid:
        raise RuntimeError("USSO unavailable for contactless signup")
    id_type = usso_identifier_type_for_platform(event.platform)
    if existing:
        existing.usso_user_id = usso_uid
        existing.usso_synced = True
        existing.platform_user_id = messenger_id
        if not existing.user_id or existing.user_id == messenger_id:
            existing.user_id = usso_uid
        await adopt_account_preferences(existing)
        await existing.save()
        bot_user, is_new = existing, False
    else:
        language_code = event.metadata.get("language_code")
        bot_user = models.BotUser(
            user_id=usso_uid,
            telegram_user_id=messenger_id if event.platform == "telegram" else "",
            platform_user_id=messenger_id,
            usso_user_id=usso_uid,
            usso_synced=True,
            preferred_language=detect_locale(
                language_code if isinstance(language_code, str) else None
            ),
            platform=event.platform,
        )
        await adopt_account_preferences(bot_user)
        await bot_user.save()
        is_new = True
    await invalidate_usso_user_cache({
        "identifier_type": id_type,
        "identifier": messenger_id,
    })
    return bot_user, is_new


async def get_or_create_bot_user_from_contact(
    event: MessageEvent,
    phone_number: str,
    referrer_code: str | None = None,
) -> tuple[models.BotUser, bool]:
    """
    Verify contact, sync to USSO best-effort, and persist local bot user.

    If USSO is temporarily unreachable, the bot user is still created/updated
    locally (unblocking the user) with ``usso_synced=False`` so it can be
    reconciled with USSO once the service recovers.
    """
    messenger_id = str(event.sender.id) if event.sender else ""
    language_code = event.metadata.get("language_code")
    locale = detect_locale(language_code if isinstance(language_code, str) else None)
    existing = await get_bot_user(messenger_id, event.platform)
    is_new = existing is None

    usso_uid = await _sync_usso_user(
        messenger_id,
        phone_number,
        event.platform,
        referrer_code=referrer_code if is_new else None,
        username=event.sender.username if event.sender else None,
    )
    synced = bool(usso_uid)
    id_type = usso_identifier_type_for_platform(event.platform)

    if existing:
        existing.phone_number = phone_number
        existing.phone_verified = True
        existing.platform_user_id = messenger_id
        if synced:
            existing.usso_user_id = usso_uid
            existing.usso_synced = True
        else:
            existing.usso_synced = existing.usso_synced and bool(existing.usso_user_id)
        existing.preferred_language = locale
        await adopt_account_preferences(existing)
        await existing.save()
        await invalidate_usso_user_cache({
            "identifier_type": id_type,
            "identifier": messenger_id,
        })
        return existing, False

    bot_user = models.BotUser(
        user_id=usso_uid or messenger_id,
        telegram_user_id=messenger_id if event.platform == "telegram" else "",
        platform_user_id=messenger_id,
        usso_user_id=usso_uid,
        usso_synced=synced,
        preferred_language=locale,
        phone_verified=True,
        phone_number=phone_number,
        platform=event.platform,
    )
    await adopt_account_preferences(bot_user)
    await bot_user.save()
    await invalidate_usso_user_cache({
        "identifier_type": id_type,
        "identifier": messenger_id,
    })
    return bot_user, True


def is_typed_phone_rejection(text_value: str) -> bool:
    """Return True when user typed a phone number instead of sharing contact."""
    stripped = text_value.strip()
    if not stripped:
        return False
    if stripped.startswith("/"):
        return False
    return is_phone(stripped)


def contact_user_id_matches(
    event: MessageEvent, contact_user_id: int | str | None
) -> bool:
    """
    Verify shared contact belongs to the sender.

    Missing or zero ``user_id`` must fail closed: messengers often omit it
    when the user shares someone else's address-book contact, and callers
    must never invent the sender id as a stand-in.
    """
    if contact_user_id is None or contact_user_id == "":
        return False
    try:
        if int(contact_user_id) == 0:
            return False
    except (TypeError, ValueError):
        pass
    sender_id = event.sender.id if event.sender else None
    return sender_id is not None and str(contact_user_id) == str(sender_id)


def onboarding_success_message(locale: str) -> str:
    """Localized message shown after successful onboarding."""
    return text("messages.onboarding_success", locale=locale)


def contact_mismatch_message(locale: str = "fa") -> str:
    """Localized message when contact does not match sender."""
    return text("messages.contact_mismatch", locale=locale)


def typed_phone_rejection_message(locale: str = "fa") -> str:
    """Localized message when user types phone instead of sharing contact."""
    return text("messages.typed_phone_rejected", locale=locale)
