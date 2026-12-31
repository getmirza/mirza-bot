"""Settings and language preference management."""

from __future__ import annotations

import logging

from apps.bots.common import models
from apps.bots.common.onboarding import SUPPORTED_LOCALES, get_bot_user

logger = logging.getLogger(__name__)


async def _save_for_account(bot_user: models.BotUser, field: str, value: str) -> None:
    """Save a choice here and in the account's other messenger, if connected."""
    setattr(bot_user, field, value)
    await bot_user.save()
    if not bot_user.usso_user_id:
        return
    try:
        result = await models.BotUser.get_pymongo_collection().update_many(
            {
                "usso_user_id": bot_user.usso_user_id,
                "platform": {"$ne": bot_user.platform},
            },
            {"$set": {field: value}},
        )
    except Exception:
        # The choice is saved where the user made it; the other bot keeps its own.
        logger.exception("preference sync failed: field=%s", field)
        return
    logger.info(
        "preference saved: field=%s value=%s from=%s other_bots=%s",
        field, value, bot_user.platform, result.matched_count,
    )  # fmt: skip


async def set_preferred_language(
    platform_user_id: str,
    locale: str,
) -> models.BotUser | None:
    """Persist language preference locally (USSO profiles no longer store it)."""
    if locale not in SUPPORTED_LOCALES:
        locale = "fa"

    bot_user = await get_bot_user(platform_user_id)
    if not bot_user:
        return None

    await _save_for_account(bot_user, "preferred_language", locale)

    return bot_user


LANGUAGES: list[dict[str, str]] = [
    {"code": "fa", "label": "🇮🇷 فارسی"},
    {"code": "en", "label": "🇬🇧 English"},
]

# Every chat runs on the router's "mirza-chat" combo, which fails over across
# several models and accounts. Users do not pick a model: the picker showed raw
# model names that confused them, so the owner removed it on 2026-11-01.
DEFAULT_MODEL = "mirza-chat"


async def get_user_locale(platform_user_id: str) -> str:
    """Return preferred locale for a messenger user."""
    bot_user = await get_bot_user(platform_user_id)
    if bot_user and bot_user.preferred_language:
        return bot_user.preferred_language
    return "fa"


# Speech-to-text engines a user can pick, mapped to the AI Toolkit provider.
STT_ENGINES: dict[str, str] = {
    "standard": "soniox",
    "economy": "shenava",
}
DEFAULT_STT_ENGINE = "standard"


async def set_preferred_stt_engine(
    platform_user_id: str,
    engine: str,
) -> models.BotUser | None:
    """Persist the speech-to-text engine choice; unknown engines are ignored."""
    if engine not in STT_ENGINES:
        return None
    bot_user = await get_bot_user(platform_user_id)
    if not bot_user:
        return None
    await _save_for_account(bot_user, "preferred_stt_engine", engine)
    return bot_user


async def get_stt_engine(platform_user_id: str) -> str:
    """Return the user's speech-to-text engine, else the standard one."""
    bot_user = await get_bot_user(platform_user_id)
    engine = getattr(bot_user, "preferred_stt_engine", None) if bot_user else None
    return engine if engine in STT_ENGINES else DEFAULT_STT_ENGINE


# How a result looks in Telegram (owner, 2026-12-31: rich messages are wider
# than the others, so they go out only when needed unless the user says else).
MESSAGE_FORMATS = ("auto", "rich", "classic")
DEFAULT_MESSAGE_FORMAT = "auto"


async def set_message_format(
    platform_user_id: str,
    message_format: str,
) -> models.BotUser | None:
    """Persist the message shape choice; unknown values are ignored."""
    if message_format not in MESSAGE_FORMATS:
        return None
    bot_user = await get_bot_user(platform_user_id, "telegram")
    if not bot_user:
        return None
    await _save_for_account(bot_user, "message_format", message_format)
    return bot_user


async def get_message_format(platform_user_id: str) -> str:
    """Return the user's message shape, else automatic."""
    bot_user = await get_bot_user(platform_user_id, "telegram")
    value = getattr(bot_user, "message_format", None) if bot_user else None
    return value if value in MESSAGE_FORMATS else DEFAULT_MESSAGE_FORMAT
