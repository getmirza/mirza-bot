"""Registry of active platform renderers for webhook delivery."""

from __future__ import annotations

from typing import Protocol

from apps.bots.common.keyboards import InlineKeyboard, ReplyKeyboard


class BotRenderer(Protocol):
    """Minimal renderer used by AI webhook delivery."""

    async def send_text(
        self,
        chat_id: int | str,
        text_value: str,
        reply_to: int | str | None = None,
        reply_keyboard: ReplyKeyboard | None = None,
    ) -> object | None:
        """Send a text message."""
        ...

    async def edit_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        text: str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> None:
        """Edit an existing message."""
        ...

    async def send_typing(self, chat_id: int | str) -> None:
        """Show typing indicator."""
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

    async def send_photo(
        self,
        chat_id: int | str,
        file_data: bytes,
        caption: str | None = None,
        reply_to: int | str | None = None,
        inline_keyboard: InlineKeyboard | None = None,
    ) -> object | None:
        """Send a picture (shown in the chat, not as a file)."""
        ...

    async def delete_message(self, chat_id: int | str, message_id: int | str) -> None:
        """Delete a chat message."""
        ...

    async def forward_message(
        self,
        from_chat_id: int | str,
        message_id: int | str,
        to_chat_id: int | str,
    ) -> object | None:
        """Forward one message to another chat (admin alerts)."""
        ...

    async def download_document(
        self, chat_id: int | str, message_id: int | str
    ) -> bytes | None:
        """Download a document by message id."""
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


_renderers: dict[str, BotRenderer] = {}


def register_renderer(
    bot_name: str,
    renderer: BotRenderer,
    *,
    platform: str = "telegram",
) -> None:
    """Register a live renderer for a bot username (outbound sends are audited)."""
    from apps.bots.common.message_log import wrap_logging_renderer

    _renderers[bot_name] = wrap_logging_renderer(
        renderer, platform=platform, bot_name=bot_name
    )


def get_renderer(bot_name: str) -> BotRenderer | None:
    """Return the renderer for a bot, if connected."""
    return _renderers.get(bot_name)


def get_renderer_for_platform(platform: str | None) -> BotRenderer | None:
    """Prefer a live renderer whose wrapped platform matches."""
    wanted = (platform or "telegram").lower()
    for renderer in _renderers.values():
        inner = getattr(renderer, "_renderer", renderer)
        plat = getattr(inner, "platform", None)
        if plat and str(plat).lower() == wanted:
            return renderer
    # Fallback: first registered (better than nothing for single-bot deploys)
    if _renderers:
        return next(iter(_renderers.values()))
    return None


def find_platform_renderer(platform: str) -> tuple[str, BotRenderer] | None:
    """Return ``(bot_name, renderer)`` of a live bot on *platform*, no fallback."""
    wanted = platform.lower()
    for name, renderer in _renderers.items():
        inner = getattr(renderer, "_renderer", renderer)
        plat = getattr(renderer, "_platform", None) or getattr(inner, "platform", None)
        if plat and str(plat).lower() == wanted:
            return name, renderer
    return None


def find_renderer(bot_name: str) -> BotRenderer | None:
    """Return the renderer for a bot name, ignoring case (links are lowercase)."""
    exact = _renderers.get(bot_name)
    if exact is not None:
        return exact
    wanted = bot_name.casefold()
    for name, renderer in _renderers.items():
        if name.casefold() == wanted:
            return renderer
    return None
