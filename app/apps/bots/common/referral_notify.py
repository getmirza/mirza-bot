"""The shop tells the bot a referrer earned a reward; the bot congratulates them."""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from apps.bots.common import models
from apps.bots.common.billing import format_quota
from apps.bots.common.renderer_registry import get_renderer_for_platform
from server.db import get_redis
from utils.i18n import text
from utils.webhook_auth import require_purchase_notify_key

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/billing",
    tags=["Billing"],
    dependencies=[Depends(require_purchase_notify_key)],
)

_CLAIM_PREFIX = "referral_reward:"
_CLAIM_TTL_SECONDS = 30 * 24 * 3600
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


class ReferralRewardPayload(BaseModel):
    """What the shop sends once the referrer's reward is granted."""

    referrer_user_id: str
    invitee_user_id: str
    coins: str


async def _claim(invitee_user_id: str) -> bool:
    """Return True only the first time an invitee's reward is announced."""
    redis = get_redis()
    if redis is None:
        return True
    return bool(
        await redis.set(
            f"{_CLAIM_PREFIX}{invitee_user_id}", "1", nx=True, ex=_CLAIM_TTL_SECONDS
        )
    )


class GiftNoticePayload(BaseModel):
    """What the shop sends once a user's gift has been granted."""

    user_id: str
    source: Literal["signup", "referral_invitee"]
    coins: str
    days: int


@router.post("/gift-notice")
async def gift_notice(payload: GiftNoticePayload) -> dict[str, str]:
    """Tell a user in their own chat that they received a gift."""
    bot_user = await models.BotUser.find_one({"usso_user_id": payload.user_id})
    raw_chat = (
        (bot_user.platform_user_id or bot_user.telegram_user_id) if bot_user else ""
    )
    renderer = get_renderer_for_platform(bot_user.platform) if bot_user else None
    if bot_user is None or renderer is None or not raw_chat:
        logger.warning(
            "Gift %s for %s not announced: user=%s renderer=%s",
            payload.source,
            payload.user_id,
            bot_user is not None,
            renderer is not None,
        )
        return {"status": "skipped"}
    if not await _claim(f"gift:{payload.source}:{payload.user_id}"):
        return {"status": "duplicate"}

    locale = bot_user.preferred_language or "fa"
    try:
        coins = format_quota(Decimal(payload.coins))
    except (InvalidOperation, ValueError):
        coins = payload.coins
    days = str(payload.days)
    if locale == "fa":
        coins, days = coins.translate(_PERSIAN_DIGITS), days.translate(_PERSIAN_DIGITS)
    chat_id = int(raw_chat) if str(raw_chat).isdecimal() else raw_chat
    try:
        await renderer.send_text(
            chat_id,
            text(
                f"messages.gift_{payload.source}",
                locale=locale,
                coins=coins,
                days=days,
            ),
        )
    except Exception as exc:
        # A user who signed up in a group has no private chat with the bot
        # yet. The gift is in their account; only this message is not sent.
        logger.warning(
            "Gift %s for %s not announced: %s",
            payload.source,
            payload.user_id,
            type(exc).__name__,
        )
        return {"status": "undelivered"}
    return {"status": "sent"}


@router.post("/referral-reward")
async def referral_reward(payload: ReferralRewardPayload) -> dict[str, str]:
    """Send the "your friend joined" message to the referrer's chat."""
    bot_user = await models.BotUser.find_one({"usso_user_id": payload.referrer_user_id})
    raw_chat = (
        (bot_user.platform_user_id or bot_user.telegram_user_id) if bot_user else ""
    )
    renderer = get_renderer_for_platform(bot_user.platform) if bot_user else None
    if bot_user is None or renderer is None or not raw_chat:
        logger.warning(
            "Referral reward for %s not announced: user=%s renderer=%s",
            payload.referrer_user_id,
            bot_user is not None,
            renderer is not None,
        )
        return {"status": "skipped"}
    if not await _claim(payload.invitee_user_id):
        return {"status": "duplicate"}

    locale = bot_user.preferred_language or "fa"
    try:
        coins = format_quota(Decimal(payload.coins))
    except (InvalidOperation, ValueError):
        coins = payload.coins
    if locale == "fa":
        coins = coins.translate(_PERSIAN_DIGITS)
    chat_id = int(raw_chat) if str(raw_chat).isdecimal() else raw_chat
    await renderer.send_text(
        chat_id, text("messages.referral_reward", locale=locale, coins=coins)
    )
    return {"status": "sent"}
