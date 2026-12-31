"""Language and speech-to-text preference callbacks."""

from __future__ import annotations

from apps.bots.common import keyboards as kb
from apps.bots.common import settings
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import BotRuntimeContext
from utils.i18n import button, text


async def _handle_stt_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    user_id: str | None,
) -> None:
    """Show the speech-to-text model choice, or save the one picked."""
    engine = data.rsplit(":", 1)[-1]
    if engine != "menu" and engine not in settings.STT_ENGINES:
        return
    if engine != "menu" and user_id:
        await settings.set_preferred_stt_engine(user_id, engine)
    current = (
        await settings.get_stt_engine(user_id)
        if user_id
        else settings.DEFAULT_STT_ENGINE
    )
    message = (
        text("messages.stt_engine_prompt", locale=locale)
        if engine == "menu"
        else text(
            "messages.stt_engine_changed",
            locale=locale,
            engine=button(f"stt_{current}", locale=locale),
        )
    )
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        message,
        inline_keyboard=kb.settings_stt_keyboard(current),
    )


async def _handle_format_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    user_id: str | None,
) -> None:
    """Show the message shape choice, or save the one picked."""
    value = data.rsplit(":", 1)[-1]
    if value != "menu" and value not in settings.MESSAGE_FORMATS:
        return
    if value != "menu" and user_id:
        await settings.set_message_format(user_id, value)
    current = (
        await settings.get_message_format(user_id)
        if user_id
        else settings.DEFAULT_MESSAGE_FORMAT
    )
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        text("messages.message_format_prompt", locale=locale),
        inline_keyboard=kb.settings_format_keyboard(current, locale),
    )


async def handle_settings_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    user_id: str | None,
) -> bool:
    """Handle settings:* callbacks. Returns True when handled."""
    # "settings:model:*" buttons on old messages belong to the removed model
    # picker; they open the settings screen and change nothing.
    if data == "settings:lang:menu" or data.startswith("settings:model:"):
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text("messages.settings_prompt", locale=locale),
            inline_keyboard=kb.settings_language_keyboard(
                current_lang=locale, message_format=event.platform == "telegram"
            ),
        )
        return True

    if data.startswith("settings:lang:"):
        lang = data.rsplit(":", 1)[-1]
        if user_id:
            await settings.set_preferred_language(user_id, lang)
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.language_changed", locale=lang),
            reply_to=event.message_id,
        )
        return True

    if data in {"settings:confirm:menu", "settings:confirm:on", "settings:confirm:off"}:
        user = await settings.get_bot_user(user_id) if user_id else None
        fa = locale == "fa"
        if not user or user.platform != event.platform or str(event.chat_id) != str(user_id):
            await ctx.renderer.send_text(
                event.chat_id,
                "این تنظیم رو در گفتگوی خصوصی بات تغییر بده." if fa else "Open settings in your private chat with the bot.",
            )
            return True
        mode = data.rsplit(":", 1)[-1]
        if mode != "menu":
            user.confirm_media = mode == "on"
            await user.save()
        choices = [
            ("on", "قبل از پردازش بپرس" if fa else "Ask first"),
            ("off", "پردازش فوری" if fa else "Process immediately"),
        ]
        rows = [[kb.InlineButton(
            ("✅ " if user.confirm_media == (option == "on") else "") + label,
            callback_data=f"settings:confirm:{option}",
        )] for option, label in choices]
        rows.append([kb.InlineButton("بازگشت" if fa else "Back", callback_data="settings:lang:menu")])
        await ctx.renderer.edit_message(
            event.chat_id, event.message_id,
            "در گفتگوی خصوصی، قبل از پردازش فایل، صدا و لینک ازت اجازه بگیرم؟" if fa
            else "Ask before processing files, voice messages and links in private chat?",
            inline_keyboard=kb.InlineKeyboard(rows=rows),
        )
        return True

    if data.startswith("settings:format:"):
        await _handle_format_callback(data, event, ctx, locale, user_id)
        return True

    if data.startswith("settings:stt:"):
        await _handle_stt_callback(data, event, ctx, locale, user_id)
        return True

    return False
