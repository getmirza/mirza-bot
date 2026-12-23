"""Tell a user, in their bot chat, that a purchase they paid was charged."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal, InvalidOperation
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from apps.bots.common import models
from apps.bots.common.billing import fetch_balance, format_quota
from apps.bots.common.renderer_registry import find_renderer
from server.db import get_redis
from utils.i18n import text
from utils.webhook_auth import require_purchase_notify_key

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/billing",
    tags=["Billing"],
    dependencies=[Depends(require_purchase_notify_key)],
)

_CLAIM_PREFIX = "purchase_charged:"
_CLAIM_TTL_SECONDS = 7 * 24 * 3600


class PurchaseChargedPayload(BaseModel):
    """What the shop sends once a bot-initiated purchase is paid."""

    user_id: str
    workspace_id: str | None = None
    platform: Literal["telegram", "bale"]
    bot_name: str
    purchase_id: str
    coins: str


async def _claim(purchase_id: str) -> bool:
    """Return True only the first time a purchase is announced."""
    redis = get_redis()
    if redis is None:
        return True
    return bool(
        await redis.set(
            f"{_CLAIM_PREFIX}{purchase_id}", "1", nx=True, ex=_CLAIM_TTL_SECONDS
        )
    )


def _chat_id(bot_user: models.BotUser) -> int | str | None:
    raw = bot_user.platform_user_id or bot_user.telegram_user_id
    if not raw:
        return None
    return int(raw) if str(raw).isdecimal() else raw


@router.post("/purchase-charged")
async def purchase_charged(payload: PurchaseChargedPayload) -> dict[str, str]:
    """Send the "charged" message, with the new balance, to the buyer's chat."""
    bot_user = await models.BotUser.find_one({
        "usso_user_id": payload.user_id,
        "platform": payload.platform,
    })
    renderer = find_renderer(payload.bot_name)
    chat_id = _chat_id(bot_user) if bot_user else None
    if bot_user is None or renderer is None or chat_id is None:
        logger.warning(
            "Purchase %s not announced: user=%s bot=%s renderer=%s",
            payload.purchase_id,
            bot_user is not None,
            payload.bot_name,
            renderer is not None,
        )
        return {"status": "skipped"}
    if not await _claim(payload.purchase_id):
        return {"status": "duplicate"}

    locale = bot_user.preferred_language or "fa"
    try:
        coins = format_quota(Decimal(payload.coins))
    except (InvalidOperation, ValueError):
        coins = payload.coins
    message = text(
        "messages.purchase_charged",
        locale=locale,
        coins=coins,
        unit=text("labels.coin_unit", locale=locale),
    )
    balance = await fetch_balance(
        payload.user_id,
        locale=locale,
        workspace_id=payload.workspace_id or bot_user.telegram_workspace_id,
    )
    await renderer.send_text(chat_id, f"{message}\n\n{balance}")

    from apps.ai.free_offer import run_after_purchase
    from apps.ai.replay import replay_recent_failed_tasks_for_user

    asyncio.create_task(replay_recent_failed_tasks_for_user(payload.user_id))
    asyncio.create_task(run_after_purchase(payload.user_id))
    return {"status": "sent"}
