"""Settings and language preference management."""

from __future__ import annotations

import logging

from apps.bots.common import models
from apps.bots.common.onboarding import SUPPORTED_LOCALES, get_bot_user

logger = logging.getLogger(__name__)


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

    bot_user.preferred_language = locale
    await bot_user.save()

    return bot_user


LANGUAGES: list[dict[str, str]] = [
    {"code": "fa", "label": "🇮🇷 فارسی"},
    {"code": "en", "label": "🇬🇧 English"},
]

# The router's "mirza-chat" combo fails over across several models and
# accounts. A single-account model such as codex/gpt-6.1-sol answers 429 for
# hours while that account cools down, so it is only an explicit choice.
DEFAULT_MODEL = "mirza-chat"

AVAILABLE_MODELS = [
    DEFAULT_MODEL,
    "codex/gpt-6.1-sol",
    "google/gemini-3.5-flash",
    "google/gemini-2.5-pro-preview-05-06",
    "google/gemini-2.5-flash-lite",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-4.8-fast",
    "deepseek/deepseek-v4-pro",
    "deepseek/deepseek-v4-flash",
]


def is_allowed_model(model: str) -> bool:
    """Return True when *model* is in the configured allowlist."""
    return model in AVAILABLE_MODELS


async def set_preferred_model(
    platform_user_id: str,
    model: str,
) -> models.BotUser | None:
    """Persist model preference locally (USSO profiles no longer store it)."""
    if not is_allowed_model(model):
        logger.warning("Rejected non-allowlisted model preference: %s", model)
        return None

    bot_user = await get_bot_user(platform_user_id)
    if not bot_user:
        return None

    bot_user.preferred_model = model
    await bot_user.save()

    return bot_user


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
    bot_user.preferred_stt_engine = engine
    await bot_user.save()
    return bot_user


async def get_stt_engine(platform_user_id: str) -> str:
    """Return the user's speech-to-text engine, else the standard one."""
    bot_user = await get_bot_user(platform_user_id)
    engine = getattr(bot_user, "preferred_stt_engine", None) if bot_user else None
    return engine if engine in STT_ENGINES else DEFAULT_STT_ENGINE


async def get_user_model(platform_user_id: str) -> str:
    """Return preferred model for a messenger user."""
    bot_user = await get_bot_user(platform_user_id)
    if (
        bot_user
        and bot_user.preferred_model
        and is_allowed_model(bot_user.preferred_model)
    ):
        return bot_user.preferred_model
    return DEFAULT_MODEL
