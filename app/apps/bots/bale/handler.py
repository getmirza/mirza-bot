"""Bale webhook dispatch into shared bot handlers."""

from __future__ import annotations

import logging
from typing import Any, cast

from apps.bots.bale.bot import BaleBot
from apps.bots.bale.normalizer import (
    normalize_bale_callback,
    normalize_bale_contact,
    normalize_bale_message,
)
from apps.bots.bale.renderer import BaleEventRenderer
from apps.bots.common.events import PlatformCapabilities
from apps.bots.common.handler import (
    BotRuntimeContext,
    handle_callback_event,
    handle_contact_event,
    handle_message_event,
)

logger = logging.getLogger(__name__)


def _get_bot(bot_name: str) -> BaleBot:
    from apps.bots.runtime.handlers import get_bot

    return cast(BaleBot, get_bot(bot_name))


async def handle_bale_update(payload: dict[str, Any], bot_name: str) -> None:
    """Dispatch a Bale update through shared orchestration."""
    from apps.bots.common.message_log import wrap_logging_renderer

    bot = _get_bot(bot_name)
    renderer = wrap_logging_renderer(
        BaleEventRenderer(bot), platform="bale", bot_name=bot_name
    )

    bot_user_id = getattr(bot, "bot_user_id", None)
    bot_username = getattr(bot, "me", bot_name)

    ctx = BotRuntimeContext(
        bot_name=bot_name,
        platform="bale",
        renderer=renderer,
        capabilities=PlatformCapabilities(
            supports_typing=True,
            supports_callback_buttons=True,
            supports_inline_query=False,
            max_text_chars=4096,
        ),
        bot_user_id=bot_user_id,
        bot_username=bot_username,
    )

    if callback := payload.get("callback_query"):
        callback_event = normalize_bale_callback(callback, bot_name)
        await handle_callback_event(callback_event, ctx)
        return

    message = payload.get("message")
    if not message:
        return

    if message.get("contact"):
        message_event, phone, contact_user_id = normalize_bale_contact(
            message, bot_name
        )
        await handle_contact_event(message_event, ctx, phone, contact_user_id)
        return

    message_event = normalize_bale_message(message, bot_name)
    await handle_message_event(message_event, ctx)
