"""Persist inbound/outbound bot messages for short-term audit search."""

from __future__ import annotations

import logging
from typing import Any

from apps.ai import request_events
from apps.bots.common.events import MessageEvent, media_source_message_id
from apps.bots.common.handler_context import EventRenderer, sent_message_id
from apps.bots.common.keyboards import InlineKeyboard, ReplyKeyboard
from apps.bots.common.library_ref import public_forward_from
from apps.bots.common.models import MessageLog

logger = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 100_000
_TRUNCATION_MARKER = "\n…[truncated]"


def _truncate_content(value: str) -> str:
    if len(value) <= MAX_CONTENT_CHARS:
        return value
    keep = MAX_CONTENT_CHARS - len(_TRUNCATION_MARKER)
    return value[:keep] + _TRUNCATION_MARKER


def _str_or_none(value: object | None) -> str | None:
    if value is None:
        return None
    return str(value)


async def log_inbound(
    event: MessageEvent,
    *,
    bot_name: str | None = None,
    content: str | None = None,
    content_type: str | None = None,
) -> None:
    """Persist an inbound user message. Never raises."""
    try:
        sender = event.sender
        text_value = content
        if text_value is None:
            text_value = event.text or event.caption or ""
        # A group reply borrows the replied voice's file; the voice belongs
        # to the replied message, so this row must stay a plain text reply.
        own_file = (
            event.file
            if media_source_message_id(event) == str(event.message_id)
            else None
        )
        await MessageLog(
            direction="inbound",
            platform=event.platform,
            bot_name=bot_name,
            chat_id=str(event.chat_id),
            chat_type=event.chat_type,
            message_id=_str_or_none(event.message_id),
            reply_to_message_id=(
                _str_or_none(event.reply_to.message_id) if event.reply_to else None
            ),
            platform_user_id=_str_or_none(sender.id) if sender else None,
            sender_is_bot=sender.is_bot if sender else None,
            username=sender.username if sender else None,
            first_name=sender.first_name if sender else None,
            last_name=sender.last_name if sender else None,
            content=_truncate_content(text_value),
            content_type=content_type
            or (event.content_type if own_file or not event.file else "text"),
            file_name=own_file.file_name if own_file else None,
            file_id=own_file.file_id if own_file else None,
            forward_from=public_forward_from(event.metadata.get("forward_from")),
        ).save()
    except Exception:
        logger.exception("Failed to log inbound message for chat %s", event.chat_id)
    if event.sender and not event.sender.is_bot:
        from apps.bots.common import blocked

        await blocked.on_return(event.platform, event.chat_id, event.sender.id)
    kind = content_type or (event.content_type if event.file else "text")
    request_events.emit(
        "message.in",
        refs=[
            request_events.msg_ref(
                event.platform, bot_name, event.chat_id, event.message_id
            ),
            f"chat:{event.platform}:{event.chat_id}",
        ],
        detail=_inbound_detail(event, kind),
    )


def _inbound_detail(event: MessageEvent, kind: str) -> str:
    """Kind of message and, for a command or menu tap, which one (never text)."""
    value = (event.text or "").strip()
    if kind == "text" and value.startswith("/"):
        return f"command {value.split(maxsplit=1)[0][:40]}"
    if kind == "text" and len(value) <= 40 and value in _menu_labels():
        return f"menu {value}"
    if event.file and event.file.file_name and "." in event.file.file_name:
        return f"{kind} .{event.file.file_name.rsplit('.', 1)[-1][:10].lower()}"
    return kind


def _menu_labels() -> frozenset[str]:
    """Reply-keyboard button labels (safe to log: they are our own words)."""
    try:
        from utils.i18n import _load_locale

        buttons = _load_locale("fa").get("buttons", {})
        return frozenset(str(v) for v in buttons.values())
    except Exception:
        return frozenset()


async def log_outbound(
    *,
    platform: str,
    bot_name: str | None,
    chat_id: int | str,
    content: str,
    content_type: str = "text",
    message_id: int | str | None = None,
    reply_to_message_id: int | str | None = None,
    platform_user_id: str | None = None,
    username: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    file_name: str | None = None,
    file_id: str | None = None,
    chat_type: str | None = None,
) -> None:
    """Persist an outbound bot message. Never raises."""
    from apps.ai.delivery_ledger import active_task_uid

    try:
        await MessageLog(
            direction="outbound",
            platform=platform,
            bot_name=bot_name,
            chat_id=str(chat_id),
            chat_type=chat_type,
            message_id=_str_or_none(message_id),
            reply_to_message_id=_str_or_none(reply_to_message_id),
            platform_user_id=platform_user_id or str(chat_id),
            username=username,
            first_name=first_name,
            last_name=last_name,
            content=_truncate_content(content or ""),
            content_type=content_type,
            file_name=file_name,
            file_id=file_id,
            task_uid=active_task_uid(),
        ).save()
    except Exception:
        logger.exception("Failed to log outbound message for chat %s", chat_id)
    from apps.ai.recovery import APOLOGY_PREFIXES

    task_uid = active_task_uid()
    failure = (content or "").startswith(APOLOGY_PREFIXES)
    request_events.emit(
        "message.out",
        status="fail" if failure else "ok",
        refs=[
            request_events.msg_ref(platform, bot_name, chat_id, message_id or "-"),
            *([f"task:{task_uid}"] if task_uid else []),
        ],
        detail=f"{content_type}{' failure notice' if failure else ''}",
    )


class LoggingRenderer:
    """EventRenderer proxy that audits successful outbound sends."""

    _message_log_wrapped = True

    def __init__(
        self, renderer: EventRenderer, *, platform: str, bot_name: str
    ) -> None:
        """Wrap ``renderer`` and tag audit rows with platform and bot name."""
        self._renderer = renderer
        self._platform = platform
        self._bot_name = bot_name

    def __getattr__(self, name: str) -> Any:  # ruff: ignore[any-type] - proxy renderer methods
        """Delegate unaudited renderer methods to the wrapped renderer."""
        return getattr(self._renderer, name)

    async def send_text(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
        reply_keyboard: ReplyKeyboard | None = None,
    ) -> object | None:
        """Send text and audit it as an outbound message."""
        result = await self._renderer.send_text(
            chat_id, text_value, reply_to=reply_to, reply_keyboard=reply_keyboard
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=text_value,
            content_type="text",
            message_id=sent_message_id(result, reply_to or chat_id),
            reply_to_message_id=reply_to,
        )
        return result

    async def edit_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        text: str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> None:
        """Edit a message and audit successful text changes."""
        # Same call shape as callers use (text positional) so wrapped and raw
        # renderers behave identically.
        result = await self._renderer.edit_message(
            chat_id,
            message_id,
            text,
            inline_keyboard=inline_keyboard,
        )
        if text is None:
            return result

        reply_to: str | None = None
        try:
            previous = await MessageLog.find_one({
                "direction": "outbound",
                "platform": self._platform,
                "chat_id": str(chat_id),
                "message_id": str(message_id),
            })
            if previous is not None:
                reply_to = previous.reply_to_message_id
        except Exception:
            logger.debug("Failed to resolve edited message reply target", exc_info=True)

        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=text,
            content_type="text",
            message_id=message_id,
            reply_to_message_id=reply_to,
        )
        return result

    async def send_inline_text(
        self,
        chat_id: int | str,
        text_value: str,
        inline_keyboard: InlineKeyboard,
        reply_to: int | str | None = None,
    ) -> object | None:
        """Send text with an inline keyboard and audit it."""
        result = await self._renderer.send_inline_text(
            chat_id, text_value, inline_keyboard, reply_to=reply_to
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=text_value,
            content_type="text",
            message_id=sent_message_id(result, reply_to or chat_id),
            reply_to_message_id=reply_to,
        )
        return result

    async def send_contact_request(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
    ) -> None:
        """
        Ask for the phone number and audit the prompt (only on success).

        The inner renderer sends this through its own ``send_text``, bypassing this
        proxy, so without this method the prompt never reached the message log and
        users still in onboarding looked unanswered.
        """
        await self._renderer.send_contact_request(
            chat_id, text_value, reply_to=reply_to
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=text_value,
            content_type="text",
            message_id=reply_to or chat_id,
            reply_to_message_id=reply_to,
        )

    async def send_rich_html(
        self,
        chat_id: int | str,
        html_value: str,
        reply_to: int | str | None = None,
        reply_keyboard: ReplyKeyboard | None = None,
        *,
        is_rtl: bool = False,
    ) -> object | None:
        """Send Telegram Rich HTML and audit it (only on success)."""
        result = await self._renderer.send_rich_html(
            chat_id,
            html_value,
            reply_to=reply_to,
            reply_keyboard=reply_keyboard,
            is_rtl=is_rtl,
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=html_value,
            content_type="text",
            message_id=sent_message_id(result, reply_to or chat_id),
            reply_to_message_id=reply_to,
        )
        return result

    async def send_rich_text(
        self,
        chat_id: int | str,
        markdown: str,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
        *,
        is_rtl: bool = False,
    ) -> object | None:
        """Send a Telegram rich message and audit it (only on success)."""
        result = await self._renderer.send_rich_text(
            chat_id,
            markdown,
            reply_to=reply_to,
            inline_keyboard=inline_keyboard,
            is_rtl=is_rtl,
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=markdown,
            content_type="text",
            message_id=sent_message_id(result, reply_to or chat_id),
            reply_to_message_id=reply_to,
        )
        return result

    async def send_document(
        self,
        chat_id: int | str,
        file_data: bytes,
        file_name: str,
        caption: str | None = None,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> object | None:
        """Send a document and audit it as an outbound message."""
        result = await self._renderer.send_document(
            chat_id,
            file_data,
            file_name,
            caption=caption,
            reply_to=reply_to,
            inline_keyboard=inline_keyboard,
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=caption or "",
            content_type="document",
            message_id=sent_message_id(result, reply_to or chat_id),
            reply_to_message_id=reply_to,
            file_name=file_name,
        )
        return result

    async def send_voice(
        self,
        chat_id: int | str,
        file_data: bytes,
        caption: str | None = None,
        reply_to: int | str | None = None,
        duration: int = 0,
    ) -> object | None:
        """Send a voice message and audit it as an outbound message."""
        result = await self._renderer.send_voice(
            chat_id, file_data, caption=caption, reply_to=reply_to, duration=duration
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=caption or "",
            content_type="voice",
            message_id=sent_message_id(result, reply_to or chat_id),
            reply_to_message_id=reply_to,
        )
        return result

    async def send_photo(
        self,
        chat_id: int | str,
        file_data: bytes,
        caption: str | None = None,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> object | None:
        """Send a picture and audit it as an outbound message."""
        result = await self._renderer.send_photo(
            chat_id,
            file_data,
            caption=caption,
            reply_to=reply_to,
            inline_keyboard=inline_keyboard,
        )
        await log_outbound(
            platform=self._platform,
            bot_name=self._bot_name,
            chat_id=chat_id,
            content=caption or "",
            content_type="photo",
            message_id=sent_message_id(result, reply_to or chat_id),
            reply_to_message_id=reply_to,
        )
        return result


def wrap_logging_renderer(
    renderer: EventRenderer, *, platform: str, bot_name: str
) -> EventRenderer:
    """Wrap *renderer* so outbound sends are audited. Idempotent."""
    if isinstance(renderer, LoggingRenderer):
        return renderer
    return LoggingRenderer(renderer, platform=platform, bot_name=bot_name)
