"""Tell a user, in their bot chat, that a purchase they paid was charged."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal, InvalidOperation
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from apps.bots.common import models
from apps.bots.common.billing import fetch_balance, format_quota
from apps.bots.common.renderer_registry import (
    find_platform_renderer,
    find_renderer,
)
from server.config import Settings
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


class OwnerPaymentItem(BaseModel):
    """One purchased line."""

    name: str
    quantity: str = "1"


class OwnerPaymentPayload(BaseModel):
    """What the shop sends for every paid basket, so the owner hears about it."""

    user_id: str
    purchase_id: str
    # Empty when the store's price is not known (a Myket coin pack).
    amount: str
    currency: str
    # Persian store name for Bazaar and Myket purchases; empty for the gateway.
    source: str = ""
    items: list[OwnerPaymentItem]


_OWNER_CLAIM_PREFIX = "owner_payment:"
_CURRENCY_FA = {"IRR": "ریال", "IRT": "تومان", "USD": "دلار", "USDT": "تتر"}
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _money(amount: str, currency: str) -> str:
    try:
        number = Decimal(amount)
        shown = f"{number:,.0f}" if number == number.to_integral() else f"{number:,}"
    except (InvalidOperation, ValueError):
        shown = amount
    return f"{shown} {_CURRENCY_FA.get(currency.upper(), currency)}".translate(
        _PERSIAN_DIGITS
    )


def owner_payment_message(
    payload: OwnerPaymentPayload, contact: str | None = None
) -> str:
    """Persian notice for the owner: who paid, how much, and what they bought."""
    amount = _money(payload.amount, payload.currency) if payload.amount else "نامشخص"
    lines = [
        f"پرداخت تازه از {payload.source}" if payload.source else "پرداخت تازه",
        f"مبلغ: {amount}",
    ]
    lines.append("خرید:")
    for item in payload.items:
        count = f" (تعداد: {item.quantity.translate(_PERSIAN_DIGITS)})"
        lines.append(f"- {item.name}" + (count if item.quantity != "1" else ""))
    lines += [
        "",
        f"کاربر: {contact}" if contact else "کاربر:",
        payload.user_id,
        "شناسه‌ی پرداخت:",
        payload.purchase_id,
    ]
    return "\n".join(lines)


@router.post("/owner-payment-notice")
async def owner_payment_notice(payload: OwnerPaymentPayload) -> dict[str, str]:
    """Tell the owner (admin chat) that someone paid: user, amount, purchase."""
    if not Settings.admin_chat_id:
        logger.warning("Owner payment notice skipped: ADMIN_CHAT_ID is not set")
        return {"status": "skipped"}
    # No fallback to another platform: the admin id (and the buyer's phone in
    # the message) could reach a stranger who has that id there.
    found = find_platform_renderer("telegram")
    if found is None:
        logger.warning(
            "Payment %s not announced to owner: no telegram renderer",
            payload.purchase_id,
        )
        raise HTTPException(status_code=503, detail="telegram bot is not running")
    renderer = found[1]
    redis = get_redis()
    claim = f"{_OWNER_CLAIM_PREFIX}{payload.purchase_id}"
    if redis is not None and not await redis.set(
        claim, "1", nx=True, ex=_CLAIM_TTL_SECONDS
    ):
        return {"status": "duplicate"}
    sent = False
    try:
        bot_user = await models.BotUser.find_one({"usso_user_id": payload.user_id})
        contact = bot_user.phone_number if bot_user else None
        chat_id = Settings.admin_chat_id
        await renderer.send_text(
            int(chat_id) if chat_id.isdecimal() else chat_id,
            owner_payment_message(payload, contact),
        )
        sent = True
    finally:
        # A notice that did not go out must stay sendable.
        if not sent and redis is not None:
            await redis.delete(claim)
    return {"status": "sent"}
