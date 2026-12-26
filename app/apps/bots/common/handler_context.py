"""Shared handler types and small helpers (avoids circular imports)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import weakref
from dataclasses import dataclass
from typing import Protocol

from apps.bots.common.auth_gate import (
    VerifiedUserStatus,
    platform_user_id,
    resolve_verified_user,
)
from apps.bots.common.events import (
    CallbackEvent,
    InlineQueryEvent,
    MessageEvent,
    PlatformCapabilities,
)
from apps.bots.common.keyboards import InlineKeyboard, ReplyKeyboard
from apps.bots.common.models import BotUser
from utils.i18n import text

logger = logging.getLogger(__name__)

# One signup at a time per messenger user (the bot runs as one process).
_signup_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


class EventRenderer(Protocol):
    """Render bot messages and UI on a messenger platform."""

    async def send_typing(self, chat_id: int | str) -> None:
        """Show a typing indicator in the chat."""
        ...

    async def send_text(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
        reply_keyboard: ReplyKeyboard | None = None,
    ) -> object | None:
        """Send a plain text message."""
        ...

    async def edit_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        text: str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> None:
        """Edit an existing message body or keyboard."""
        ...

    async def answer_callback(
        self,
        callback_id: int | str,
        text_value: str = "",
        raw_event: object | None = None,
    ) -> None:
        """Acknowledge a callback query."""
        ...

    async def send_contact_request(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
    ) -> None:
        """Ask the user to share a contact."""
        ...

    async def download_attached_file(
        self, event: MessageEvent | CallbackEvent
    ) -> tuple[bytes, str] | None:
        """Download the file attached to a message or callback event."""
        ...

    async def send_inline_text(
        self,
        chat_id: int | str,
        text_value: str,
        inline_keyboard: InlineKeyboard,
        reply_to: int | str | None = None,
    ) -> object | None:
        """Send text with an inline keyboard."""
        ...

    async def send_upload_action(self, chat_id: int | str) -> None:
        """Show an upload/progress chat action."""
        ...

    async def answer_inline_query(
        self,
        query_id: str,
        text_value: str,
        *,
        raw_event: object | None = None,
    ) -> None:
        """Answer an inline query with a text result."""
        ...

    async def send_document(
        self,
        chat_id: int | str,
        file_data: bytes,
        file_name: str,
        caption: str | None = None,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> object | None:
        """Send a document attachment."""
        ...

    async def download_document(
        self, chat_id: int | str, message_id: int | str
    ) -> bytes | None:
        """Download a previously sent document by message id."""
        ...

    async def send_voice(
        self,
        chat_id: int | str,
        file_data: bytes,
        caption: str | None = None,
        reply_to: int | str | None = None,
        duration: int = 0,
    ) -> object | None:
        """Send an ogg/opus voice message."""
        ...

    async def delete_message(self, chat_id: int | str, message_id: int | str) -> None:
        """Delete a chat message."""
        ...


@dataclass(frozen=True)
class BotRuntimeContext:
    """Runtime dependencies passed from platform adapters to handlers."""

    bot_name: str
    platform: str
    renderer: EventRenderer
    capabilities: PlatformCapabilities
    bot_user_id: int | str | None = None
    bot_username: str | None = None


def event_user_id(event: MessageEvent | CallbackEvent) -> str | None:
    """Return the platform user id for an event."""
    return platform_user_id(event)


def is_command(text_value: str, command: str) -> bool:
    """Return True when *text_value* is exactly *command* or starts with it."""
    return text_value == command or text_value.startswith(f"{command} ")


def strip_bot_mention(text_value: str, bot_username: str | None) -> str:
    """Remove an @bot mention from message text."""
    if not bot_username:
        return text_value
    pattern = re.compile(rf"@?{re.escape(bot_username)}\b", re.IGNORECASE)
    return pattern.sub("", text_value).strip()


def bot_return_url(ctx: BotRuntimeContext) -> str:
    """Build a deep-link URL back to this bot."""
    if ctx.platform == "bale":
        return f"https://ble.ir/{ctx.bot_username or ctx.bot_name}"
    return f"https://t.me/{ctx.bot_username or ctx.bot_name}"


def sent_message_id(message: object | None, fallback: int | str) -> int | str:
    """Extract a platform message identifier from a renderer response."""
    return (
        getattr(message, "id", None) or getattr(message, "message_id", None) or fallback
    )


async def prompt_contact(
    ctx: BotRuntimeContext,
    event: MessageEvent | CallbackEvent,
    locale: str,
) -> None:
    """Ask the user to share contact for verification."""
    await ctx.renderer.send_contact_request(
        event.chat_id,
        text("messages.start_contact", locale=locale),
    )


async def onboard_or_prompt(
    ctx: BotRuntimeContext,
    event: MessageEvent | CallbackEvent,
    locale: str,
    *,
    answer_follows: bool = False,
) -> bool:
    """
    Create the account from the messenger id, or ask for the contact.

    Returns True when the user now has an account. Platforms that still
    require a phone, bot senders, and a USSO outage fall back to the
    contact prompt. ``answer_follows``: the caller goes on to answer this
    same message, so the welcome alone does not count as its reply.
    """
    from apps.bots.common.onboarding import allows_contactless_signup

    sender = event.sender
    if (
        not allows_contactless_signup(event.platform)
        or sender is None
        or sender.is_bot
    ):
        await prompt_contact(ctx, event, locale)
        return False
    messenger_id = str(sender.id)
    from apps.bots.common.account_link import has_pending

    if await has_pending(event.platform, messenger_id):
        # They opened a connect link: an account made now would be a second one.
        await ctx.renderer.send_text(
            event.chat_id, text("messages.link_waiting", locale=locale)
        )
        return False
    async with signup_lock(event.platform, messenger_id):
        return await _onboard_locked(
            ctx, event, locale, messenger_id, answer_follows=answer_follows
        )


def signup_lock(platform: str, messenger_id: str) -> asyncio.Lock:
    """One lock per messenger user for everything that may create its account."""
    return _signup_locks.setdefault(f"{platform}:{messenger_id}", asyncio.Lock())


async def _onboard_locked(
    ctx: BotRuntimeContext,
    event: MessageEvent | CallbackEvent,
    locale: str,
    messenger_id: str,
    *,
    answer_follows: bool,
) -> bool:
    from apps.bots.common import referrals
    from apps.bots.common.onboarding import (
        get_bot_user,
        get_or_create_bot_user_from_messenger,
    )

    # Several first messages (an album, forwards) arrive together: only the
    # first one signs up, the others carry on with the account it made.
    status, verified = await resolve_verified_user(event)
    if status == VerifiedUserStatus.ok and verified is not None:
        return True
    from apps.bots.common.account_link import has_pending

    if await has_pending(event.platform, messenger_id):
        await ctx.renderer.send_text(
            event.chat_id, text("messages.link_waiting", locale=locale)
        )
        return False
    existing = await get_bot_user(messenger_id)
    if existing is not None and existing.usso_user_id:
        # A known account USSO no longer finds by messenger id: recover it by
        # phone as before instead of creating a fresh, empty account.
        await prompt_contact(ctx, event, locale)
        return False
    referral_code = await referrals.pop_pending_referral(event.platform, messenger_id)
    try:
        bot_user, is_new = await get_or_create_bot_user_from_messenger(
            event, referrer_code=referral_code
        )
    except Exception as exc:
        logger.exception("Contactless signup failed for %s", messenger_id)
        if referral_code:
            await referrals.stash_pending_referral(
                event.platform, messenger_id, referral_code
            )
        from apps.ai import request_events

        request_events.emit(
            "signup", status="fail", detail=type(exc).__name__,
            refs=[f"chat:{event.platform}:{event.chat_id}"],
        )  # fmt: skip
        await ctx.renderer.send_text(
            event.chat_id, text("messages.onboarding_error", locale=locale)
        )
        return False
    from apps.bots.common.handlers.contact import finish_onboarding
    from apps.bots.runtime.inbox import progress_text

    with progress_text() if answer_follows else contextlib.nullcontext():
        await finish_onboarding(
            event, ctx, locale, bot_user, is_new, referred=bool(referral_code)
        )
    return True


async def require_verified_user(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> tuple[str, BotUser] | None:
    """Resolve a verified user for a message, or prompt/onboard."""
    return await _require_verified(event, ctx, locale)


async def require_verified_callback(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> tuple[str, BotUser] | None:
    """Resolve a verified user for a callback, or prompt/onboard."""
    return await _require_verified(event, ctx, locale)


async def _require_verified(
    event: MessageEvent | CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> tuple[str, BotUser] | None:
    status, verified = await resolve_verified_user(event)
    if status == VerifiedUserStatus.no_platform_user:
        await ctx.renderer.send_text(
            event.chat_id, text("messages.no_user", locale=locale)
        )
        return None
    if status == VerifiedUserStatus.needs_contact or verified is None:
        if not await onboard_or_prompt(ctx, event, locale, answer_follows=True):
            return None
        # Carry on with the message that started the signup.
        status, verified = await resolve_verified_user(event)
        if status != VerifiedUserStatus.ok or verified is None:
            return None
    return verified.usso_uid, verified.bot_user


async def _reject_bot_sender(
    event: MessageEvent | CallbackEvent | InlineQueryEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    if event.sender is None or not event.sender.is_bot:
        return False

    blocked_message = text("messages.bot_user_blocked", locale=locale)
    if isinstance(event, InlineQueryEvent):
        await ctx.renderer.answer_inline_query(
            event.query_id, blocked_message, raw_event=event.raw
        )
    else:
        await ctx.renderer.send_text(
            event.chat_id,
            blocked_message,
            reply_to=event.message_id,
        )
    return True
