"""Shared helpers: alert ADMIN with the user's original message + context."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from apps.bots.common.events import MessageEvent
from apps.bots.common.keyboards import InlineKeyboard
from apps.bots.common.models import BotUser
from apps.bots.common.renderer_registry import BotRenderer

logger = logging.getLogger(__name__)


async def load_inbound_preview(
    *,
    chat_id: int | str | None,
    message_id: int | str | None,
    platform: str | None = None,
) -> str | None:
    """Best-effort MessageLog snippet for when Telegram forward fails."""
    if chat_id is None or message_id is None:
        return None
    try:
        from apps.bots.common.models import MessageLog

        query: dict[str, Any] = {
            "direction": "inbound",
            "chat_id": str(chat_id),
            "message_id": str(message_id),
        }
        if platform:
            query["platform"] = platform
        row = await MessageLog.find_one(query)
        if row is None:
            return None
        bits = [row.content, row.file_name, row.content_type]
        preview = next((str(b).strip() for b in bits if b), None)
        if preview and len(preview) > 500:
            return preview[:500] + "…"
        return preview
    except Exception:
        logger.debug("admin_notify: MessageLog preview failed", exc_info=True)
        return None


async def notify_admin_with_user_message(
    renderer: BotRenderer,
    *,
    admin_id: int | str,
    user_chat_id: int | str | None,
    user_message_id: int | str | None,
    context_text: str,
    platform: str | None = None,
    inline_keyboard: InlineKeyboard | None = None,
) -> bool:
    """
    Forward the user's message to admin, then send a short context caption.

    Never raises. If forward fails, appends a MessageLog preview into context.
    """
    if str(admin_id) == str(user_chat_id):
        return False

    forwarded = None
    forward_ok = False
    if (
        user_chat_id is not None
        and user_message_id is not None
        and hasattr(renderer, "forward_message")
    ):
        try:
            forwarded = await asyncio.wait_for(
                renderer.forward_message(user_chat_id, user_message_id, admin_id),
                timeout=15,
            )
            forward_ok = forwarded is not None
        except Exception:
            logger.exception(
                "admin_notify: forward failed chat=%s mid=%s",
                user_chat_id,
                user_message_id,
            )

    body = context_text
    if not forward_ok:
        preview = await load_inbound_preview(
            chat_id=user_chat_id,
            message_id=user_message_id,
            platform=platform,
        )
        if preview:
            body = f"{context_text}\n\nدرخواست کاربر:\n{preview}"
        else:
            body = f"{context_text}\n\n(فوروارد پیام کاربر ناموفق بود)"

    reply_to: int | str | None = None
    if forward_ok and forwarded is not None:
        mid = getattr(forwarded, "id", None) or getattr(
            forwarded, "message_id", None
        )
        if mid is not None:
            reply_to = mid
        elif isinstance(forwarded, (list, tuple)) and forwarded:
            first = forwarded[0]
            reply_to = getattr(first, "id", None) or getattr(
                first, "message_id", None
            )
    try:
        send = (
            renderer.send_inline_text(
                admin_id, body, inline_keyboard, reply_to=reply_to
            )
            if inline_keyboard is not None
            else renderer.send_text(admin_id, body, reply_to=reply_to)
        )
        await asyncio.wait_for(send, timeout=10)
        return True
    except Exception:
        logger.exception("admin_notify: failed to send context to admin %s", admin_id)
        return False


async def notify_admin_new_signup(
    renderer: BotRenderer,
    *,
    event: MessageEvent,
    bot_user: BotUser,
) -> None:
    """Alert admin when a brand-new bot user finishes contact onboarding."""
    from apps.ai.routes import _admin_chat_id_for_platform

    platform = getattr(event, "platform", None) or getattr(bot_user, "platform", None)
    admin_id = _admin_chat_id_for_platform(str(platform) if platform else None)
    if not admin_id:
        return

    sender = getattr(event, "sender", None)
    username = getattr(sender, "username", None) if sender else None
    first_name = getattr(sender, "first_name", None) if sender else None
    phone = getattr(bot_user, "phone_number", None) or "—"
    platform_uid = (
        getattr(bot_user, "platform_user_id", None)
        or getattr(bot_user, "telegram_user_id", None)
        or "—"
    )
    usso = (
        getattr(bot_user, "usso_user_id", None)
        or getattr(bot_user, "user_id", None)
        or "—"
    )
    handle = f"@{username}" if username else "—"
    if username:
        link = f"https://t.me/{username}"
    elif str(platform_uid).isdigit():
        link = f"tg://user?id={platform_uid}"
    else:
        link = "—"

    context = "\n".join(
        [
            "🆕 یوزر جدید ثبت‌نام کرد — صحبت کن",
            f"name: {first_name or '—'}",
            f"username: {handle}",
            f"phone: {phone}",
            f"platform: {platform or '?'}",
            f"chat: {getattr(event, 'chat_id', '—')}",
            f"platform_uid: {platform_uid}",
            f"usso: {usso}",
            f"link: {link}",
        ]
    )
    await notify_admin_with_user_message(
        renderer,
        admin_id=admin_id,
        user_chat_id=getattr(event, "chat_id", None),
        user_message_id=getattr(event, "message_id", None),
        context_text=context,
        platform=str(platform) if platform else None,
    )
