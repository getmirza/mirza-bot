"""Onboarding: contact verification and USSO user provisioning."""

from __future__ import annotations

import logging

from apps.accounts.clients import usso_accounts_client
from apps.accounts.handlers import (
    invalidate_usso_user_cache,
    usso_identifier_type_for_platform,
)
from apps.bots.common import models
from apps.bots.common.events import MessageEvent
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


async def get_bot_user(messenger_user_id: str) -> models.BotUser | None:
    """Return the local bot user record for a messenger-scoped user id."""
    by_platform = await models.BotUser.find_one({
        "platform_user_id": messenger_user_id,
    })
    if by_platform:
        return by_platform
    return await models.BotUser.find_one({"telegram_user_id": messenger_user_id})


async def _sync_usso_user(
    messenger_id: str,
    phone_number: str,
    platform: str,
    referrer_code: str | None = None,
    username: str | None = None,
) -> str:
    """
    Best-effort sync to USSO. Returns the USSO uid, or "" if unavailable.

    First finds an existing USSO user by phone number so onboarding through a
    second messenger joins the same account. Every successful path then
    reconciles *both* the verified phone and the messenger identifier through
    USSO's first-class identifier API.
    """
    identifier_type = usso_identifier_type_for_platform(platform)
    try:
        async with usso_accounts_client() as usso:
            normalized_phone = normalize_phone(phone_number)
            existing = await usso.get_user_by_identifier("phone", normalized_phone)
            if existing:
                usso_uid = str(existing.uid)
            else:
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
            await usso.ensure_identifier(usso_uid, "phone", normalized_phone)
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
    existing = await get_bot_user(messenger_id)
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
