"""Purchase / products callback handlers."""

from __future__ import annotations

import logging

from apps.ai import request_events
from apps.bots.common import billing
from apps.bots.common import keyboards as kb
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    bot_return_url,
    require_verified_callback,
)
from utils.i18n import text

logger = logging.getLogger(__name__)


async def handle_billing_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle products/buy/menu:purchase callbacks. Returns True when handled."""
    if data.startswith("products_page:"):
        page = int(data.split(":", 1)[1])
        msg, products, total = await billing.fetch_products_page(
            locale=locale, page=page
        )
        keyboard = kb.products_keyboard(products, page, total)
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            msg,
            inline_keyboard=keyboard,
        )
        return True

    if data.startswith("buy:"):
        verified = await require_verified_callback(event, ctx, locale)
        if not verified:
            return True
        usso_uid, _bot_user = verified
        product_uid = data.split(":", 1)[1]
        return_url = bot_return_url(ctx)
        await ctx.renderer.answer_callback(event.callback_id, "⏳")
        timer = request_events.Timer()
        try:
            pay_url = await billing.purchase_product(product_uid, usso_uid, return_url)
            request_events.emit(
                "purchase.link",
                status="ok",
                refs=[f"product:{product_uid}", f"user:{usso_uid}"],
                duration_ms=timer.ms(),
            )
            await ctx.renderer.send_inline_text(
                event.chat_id,
                text("messages.purchase_prompt", locale=locale),
                kb.InlineKeyboard(rows=[[kb.InlineButton("💳 پرداخت", url=pay_url)]]),
                reply_to=event.message_id,
            )
        except Exception as exc:
            logger.exception("Purchase failed for product %s", product_uid)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            request_events.emit(
                "purchase.link",
                status="fail",
                refs=[f"product:{product_uid}", f"user:{usso_uid}"],
                duration_ms=timer.ms(),
                detail=f"{type(exc).__name__}" + (f" http={status}" if status else ""),
            )
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.purchase_error", locale=locale),
            )
        return True

    if data == "menu:purchase":
        msg, products, total = await billing.fetch_products_page(locale=locale, page=0)
        keyboard = kb.products_keyboard(products, 0, total)
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            msg,
            inline_keyboard=keyboard,
        )
        return True

    return False
