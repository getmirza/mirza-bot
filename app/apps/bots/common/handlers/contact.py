"""Contact / onboarding message handling."""

from __future__ import annotations

import logging

from apps.ai import request_events
from apps.bots.common import referrals, signup_gift, team_invites, trial
from apps.bots.common.auth_gate import resolve_verified_user
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    _reject_bot_sender,
    event_user_id,
)
from apps.bots.common.handlers.menu import resolve_locale, send_main_menu
from apps.bots.common.handlers.messages import _accept_invite_and_notify
from apps.bots.common.models import BotUser
from apps.bots.common.onboarding import (
    contact_mismatch_message,
    contact_user_id_matches,
    get_or_create_bot_user_from_contact,
)
from utils.clients.finance import ShopClient
from utils.i18n import text

logger = logging.getLogger(__name__)


async def handle_contact_event(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    phone_number: str,
    contact_user_id: int | str,
) -> None:
    """Complete onboarding after the user shares a verified contact."""
    if await _reject_bot_sender(event, ctx, await resolve_locale(event)):
        return

    from apps.bots.common.message_log import log_inbound

    await log_inbound(
        event,
        bot_name=ctx.bot_name,
        content=phone_number,
        content_type="contact",
    )

    locale = await resolve_locale(event)
    if not contact_user_id_matches(event, contact_user_id):
        await ctx.renderer.send_text(
            event.chat_id,
            contact_mismatch_message(locale),
            reply_to=event.message_id,
        )
        return

    messenger_id = event_user_id(event)
    referral_code = (
        await referrals.pop_pending_referral(event.platform, messenger_id)
        if messenger_id
        else None
    )

    try:
        bot_user, is_new = await get_or_create_bot_user_from_contact(
            event,
            phone_number,
            referrer_code=referral_code,
        )
    except Exception as exc:
        logger.exception("Failed to complete onboarding for %s", event.chat_id)
        request_events.emit(
            "signup", status="fail", detail=type(exc).__name__,
            refs=[f"chat:{event.platform}:{event.chat_id}"],
        )  # fmt: skip
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.onboarding_error", locale=locale),
            reply_to=event.message_id,
        )
        return

    await finish_onboarding(
        event, ctx, locale, bot_user, is_new, referred=bool(referral_code)
    )


def _is_private_chat(event: MessageEvent | CallbackEvent) -> bool:
    """Callbacks carry no chat type; a private chat's id is the user's id."""
    if isinstance(event, MessageEvent):
        return event.chat_type == "private"
    return event.sender is not None and str(event.chat_id) == str(event.sender.id)


# These welcomes say how many coins the new account got; see signup_gift.
_WELCOMES_NAMING_SIGNUP_GIFT = frozenset(
    {"messages.onboarding_success", "messages.onboarding_referral"}
)


def _welcome_key(
    is_new: bool, team_name: str | None, gifted: bool, referred: bool
) -> str:
    """Pick the welcome text from who arrived and through which link."""
    if not is_new:
        return "messages.gift_received" if gifted else "messages.start"
    if team_name:
        return "messages.onboarding_team"
    if gifted:
        return "messages.onboarding_gift"
    if referred:
        return "messages.onboarding_referral"
    return "messages.onboarding_success"


async def _signup_gift(
    event: MessageEvent | CallbackEvent, bot_user: BotUser, is_new: bool
) -> signup_gift.SignupGift | None:
    """Ask for the signup gift of an account made just now."""
    if not (is_new and bot_user.usso_user_id):
        return None
    return await signup_gift.grant(
        bot_user.usso_user_id,
        refs=[
            f"chat:{event.platform}:{event.chat_id}",
            f"user:{bot_user.usso_user_id}",
        ],
    )


def _gift_values(
    message_key: str, locale: str, gift: signup_gift.SignupGift | None
) -> dict[str, str] | None:
    """Fill the gift placeholders of the welcomes that have them."""
    if message_key not in _WELCOMES_NAMING_SIGNUP_GIFT:
        return None
    return signup_gift.welcome_values(locale, gift)


async def finish_onboarding(
    event: MessageEvent | CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    bot_user: BotUser,
    is_new: bool,
    *,
    referred: bool = False,
) -> None:
    """Shared after-signup steps: log, notify, pending invite/gift, menu."""
    messenger_id = event_user_id(event)
    request_events.emit(
        "signup",
        status="ok",
        detail="new account" if is_new else "existing account",
        refs=[
            f"chat:{event.platform}:{event.chat_id}",
            *([f"user:{bot_user.usso_user_id}"] if bot_user.usso_user_id else []),
        ],
    )
    if is_new:
        try:
            from apps.bots.common.admin_notify import notify_admin_new_signup

            await notify_admin_new_signup(
                ctx.renderer, event=event, bot_user=bot_user
            )
        except Exception:
            logger.exception(
                "Failed to notify admin about new signup chat=%s", event.chat_id
            )

    welcome_gift = await _signup_gift(event, bot_user, is_new)

    invite_token = (
        await team_invites.pop_pending_invite(event.platform, messenger_id)
        if messenger_id
        else None
    )
    private = _is_private_chat(event)
    team_name = None
    if invite_token and bot_user.usso_user_id:
        team_name = await _accept_invite_and_notify(
            event,
            ctx,
            locale,
            invite_token,
            bot_user.usso_user_id,
            bot_user,
            announce=not (is_new and private),
        )

    gifted = False
    balance_line = ""

    gift_code = (
        await referrals.pop_pending_gift(event.platform, messenger_id)
        if messenger_id
        else None
    )
    if gift_code and bot_user.usso_user_id:
        if not bot_user.telegram_workspace_id:
            _, verified = await resolve_verified_user(event)
            if verified is not None:
                bot_user = verified.bot_user
        try:
            result = await ShopClient.redeem_gift_code(
                gift_code,
                bot_user.usso_user_id,
                workspace_id=bot_user.telegram_workspace_id,
            )
            if result.get("status") == "rewarded":
                from apps.bots.common.billing import fetch_balance

                gifted = True
                balance_line = await fetch_balance(
                    bot_user.usso_user_id,
                    locale=locale,
                    workspace_id=bot_user.telegram_workspace_id,
                )
        except Exception:
            logger.exception(
                "Failed to redeem pending gift code for %s", bot_user.usso_user_id
            )

    gift_text = text("messages.gift_redeemed", locale=locale)
    if balance_line:
        gift_text = f"{gift_text}\n\n{balance_line}"
    if not private:
        if gifted:
            await ctx.renderer.send_text(
                event.chat_id, gift_text, reply_to=event.message_id
            )
        return
    message_key = _welcome_key(is_new, team_name, gifted, referred)
    if gifted and message_key == "messages.onboarding_team":
        await ctx.renderer.send_text(event.chat_id, gift_text)
    await send_main_menu(
        ctx,
        event.chat_id,
        locale,
        reply_to=event.message_id,
        message_key=message_key,
        name=team_name or "",
        extra="" if message_key == "messages.onboarding_team" else balance_line,
        values=_gift_values(message_key, locale, welcome_gift),
    )
    if trial.should_offer(is_new, message_key):
        await trial.send_offer(ctx, event.chat_id, locale)
