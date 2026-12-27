"""Main menu, products, and locale helpers for message orchestration."""


from __future__ import annotations

import html
import logging

from apps.accounts.clients import usso_accounts_client
from apps.bots.common import billing, settings
from apps.bots.common import keyboards as kb
from apps.bots.common.callbacks.team import send_team_menu
from apps.bots.common.events import MessageEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    bot_return_url,
    event_user_id,
)
from apps.bots.common.models import BotUser
from apps.bots.common.onboarding import detect_locale
from server.config import Settings
from utils.i18n import text
from utils.version import app_version

logger = logging.getLogger(__name__)


async def resolve_locale(event: MessageEvent) -> str:
    """Resolve the UI locale for an inbound message event."""
    user_id = event_user_id(event)
    if user_id:
        return await settings.get_user_locale(user_id)
    return detect_locale(str(event.metadata.get("language_code") or ""))


async def send_main_menu(
    ctx: BotRuntimeContext,
    chat_id: int | str,
    locale: str,
    *,
    reply_to: int | str | None = None,
    message_key: str = "messages.start",
    name: str = "",
    extra: str = "",
    values: dict[str, str] | None = None,
) -> None:
    """
    Send the main reply keyboard menu to a chat.

    On Telegram a ``<message_key>_rich`` text goes out as a rich message;
    Bale, and any rich send that fails, get the plain text. ``values`` fills
    the other placeholders of the text, already safe for HTML.
    """
    values = {**(values or {}), **({"name": html.escape(name)} if name else {})}
    plain = text(message_key, locale=locale, **values).rstrip()
    keyboard = kb.main_menu_keyboard()
    rich_key = f"{message_key}_rich"
    rich = text(rich_key, locale=locale, **values)
    if (
        ctx.platform == "telegram"
        and Settings.telegram_rich_enabled
        and rich != rich_key
    ):
        try:
            await ctx.renderer.send_rich_html(  # type: ignore[attr-defined]
                chat_id,
                f"{rich}<p>{extra}</p>" if extra else rich,
                reply_to=reply_to,
                reply_keyboard=keyboard,
                is_rtl=locale == "fa",
            )
        except Exception:
            logger.warning(
                "Rich %s failed for chat %s; sending plain text",
                message_key,
                chat_id,
                exc_info=True,
            )
        else:
            return
    await ctx.renderer.send_text(
        chat_id,
        f"{plain}\n\n{extra}" if extra else plain,
        reply_to=reply_to,
        reply_keyboard=keyboard,
    )


async def handle_menu_action(
    action: str,
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    usso_uid: str,
    bot_user: BotUser | None = None,
) -> bool:
    """Handle a main-menu text action; return True if consumed."""
    if action == "help":
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.help", locale=locale),
            reply_to=event.message_id,
            reply_keyboard=kb.main_menu_keyboard(),
        )
        return True

    if action == "info":
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.info", locale=locale, version=app_version()),
            reply_to=event.message_id,
            reply_keyboard=kb.main_menu_keyboard(),
        )
        return True

    if action == "version":
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.version", locale=locale, version=app_version()),
            reply_to=event.message_id,
        )
        return True

    if action in {"account", "balance"}:
        workspace_id = getattr(bot_user, "telegram_workspace_id", None)
        balance_msg = await billing.fetch_balance(
            usso_uid, locale=locale, workspace_id=workspace_id
        )
        if action == "account" and event.chat_type == "private":
            await ctx.renderer.send_inline_text(
                event.chat_id,
                balance_msg,
                kb.account_keyboard(event.platform),
                reply_to=event.message_id,
            )
            return True
        await ctx.renderer.send_text(
            event.chat_id,
            balance_msg,
            reply_to=event.message_id,
            reply_keyboard=kb.main_menu_keyboard(),
        )
        return True

    if action == "mirza_products":
        await ctx.renderer.send_inline_text(
            event.chat_id,
            text("messages.mirza_products", locale=locale),
            kb.mirza_products_keyboard(event.platform),
            reply_to=event.message_id,
        )
        return True

    # "/models" used to open the model picker; it now opens settings.
    if action in {"settings", "models"}:
        await ctx.renderer.send_inline_text(
            event.chat_id,
            text("messages.settings_prompt", locale=locale),
            kb.settings_language_keyboard(current_lang=locale),
            reply_to=event.message_id,
        )
        return True

    if action in {"purchase", "menu"}:
        await show_products(event, ctx, locale, page=0)
        return True

    if action == "pricing":
        await send_pricing(event, ctx, locale)
        return True

    if action == "saved":
        from apps.bots.common.callbacks.notes import (
            notes_workspace_id,
            send_notes_page,
        )

        await send_notes_page(
            ctx,
            chat_id=event.chat_id,
            user_id=usso_uid,
            workspace_id=notes_workspace_id(bot_user, usso_uid),
            locale=locale,
            reply_to=event.message_id,
        )
        return True

    if action == "team" and bot_user is not None:
        await send_team_menu(
            ctx, event.chat_id, locale, bot_user, usso_uid, reply_to=event.message_id
        )
        return True

    if action == "invite":
        async with usso_accounts_client() as client:
            code = await client.get_my_referral_code(usso_uid)
        message = (
            text(
                "messages.invite_link",
                locale=locale,
                link=f"{bot_return_url(ctx)}?start=ref_{code}",
            )
            if code
            else text("messages.invite_link_error", locale=locale)
        )
        await ctx.renderer.send_text(
            event.chat_id,
            message,
            reply_to=event.message_id,
        )
        return True

    return False


async def send_pricing(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> None:
    """Send the coin rate breakdown with a button to the /pricing web page."""
    await ctx.renderer.send_inline_text(
        event.chat_id,
        text("messages.pricing", locale=locale),
        kb.pricing_keyboard(),
        reply_to=event.message_id,
    )


async def show_products(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    page: int,
) -> None:
    """Send a paginated products list with purchase inline keyboard."""
    msg, products, total = await billing.fetch_products_page(locale=locale, page=page)
    if not products:
        await ctx.renderer.send_text(
            event.chat_id,
            msg,
            reply_to=event.message_id,
            reply_keyboard=kb.main_menu_keyboard(),
        )
        return
    keyboard = kb.products_keyboard(products, page, total)
    await ctx.renderer.send_inline_text(
        event.chat_id,
        msg,
        keyboard,
        reply_to=event.message_id,
    )
