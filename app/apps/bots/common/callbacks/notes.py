"""Saved-notes callbacks: save a result, page the list, open and delete."""

from __future__ import annotations

import logging
import math

from apps.bots.common import context, notes
from apps.bots.common import keyboards as kb
from apps.bots.common.callbacks.content import get_content
from apps.bots.common.delivery import deliver_result
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from apps.bots.common.pricing import _localize_digits
from utils.i18n import text

logger = logging.getLogger(__name__)


def notes_workspace_id(bot_user: object | None, usso_uid: str) -> str:
    """Notes live in the active workspace; the personal one is the user id."""
    return str(getattr(bot_user, "telegram_workspace_id", None) or usso_uid)


async def send_notes_page(
    ctx: BotRuntimeContext,
    *,
    chat_id: int | str,
    user_id: str,
    workspace_id: str,
    locale: str,
    page: int = 0,
    reply_to: int | str | None = None,
    edit_message_id: int | str | None = None,
) -> None:
    """Show one page of saved notes, as a new message or by editing one."""
    items, total = await notes.list_notes(
        user_id=user_id, workspace_id=workspace_id, page=page
    )
    if not items:
        message = text("messages.notes_empty", locale=locale)
        if edit_message_id is not None:
            await ctx.renderer.edit_message(chat_id, edit_message_id, message)
        else:
            await ctx.renderer.send_text(
                chat_id,
                message,
                reply_to=reply_to,
                reply_keyboard=kb.main_menu_keyboard(),
            )
        return
    pages = math.ceil(total / notes.PAGE_SIZE)
    shown = min(max(0, page), pages - 1)
    header = text(
        "messages.notes_list_header",
        locale=locale,
        total=_localize_digits(str(total), locale),
        page=_localize_digits(str(shown + 1), locale),
        pages=_localize_digits(str(pages), locale),
    )
    keyboard = kb.notes_list_keyboard(items, shown, total)
    if edit_message_id is not None:
        await ctx.renderer.edit_message(
            chat_id, edit_message_id, header, inline_keyboard=keyboard
        )
    else:
        await ctx.renderer.send_inline_text(
            chat_id, header, keyboard, reply_to=reply_to
        )


async def _save(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    usso_uid: str,
    workspace_id: str,
) -> None:
    content = await get_content(event, ctx, user_id=usso_uid)
    artifact = None
    try:
        artifact = await context.get_artifact_by_platform_message(
            event.platform,
            str(event.chat_id),
            str(event.message_id),
            user_id=usso_uid,
            workspace_id=None,
        )
    except Exception:
        logger.debug("Artifact lookup for note metadata failed", exc_info=True)

    result = await notes.save_note(
        user_id=usso_uid,
        workspace_id=workspace_id,
        content=content,
        platform=str(event.platform),
        source_type=getattr(artifact, "source_type", "") or "",
        base_name=getattr(artifact, "base_name", None),
        artifact_id=str(artifact.uid) if artifact is not None else None,
        source_chat_id=str(event.chat_id),
        source_message_id=str(event.message_id),
        media_url=getattr(artifact, "media_url", None),
    )
    key = {
        notes.SaveStatus.saved: "messages.note_saved",
        notes.SaveStatus.already_saved: "messages.note_already_saved",
        notes.SaveStatus.empty: "messages.no_content",
        notes.SaveStatus.limit_reached: "messages.note_limit_reached",
    }[result.status]
    await ctx.renderer.send_text(
        event.chat_id,
        text(key, locale=locale, limit=_localize_digits(str(notes.MAX_NOTES_PER_USER), locale)),
        reply_to=event.message_id,
    )


async def _open(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    usso_uid: str,
    workspace_id: str,
    note_uid: str,
) -> None:
    note = await notes.get_note(
        user_id=usso_uid, workspace_id=workspace_id, note_uid=note_uid
    )
    if note is None:
        await ctx.renderer.send_text(
            event.chat_id,
            text("messages.note_not_found", locale=locale),
            reply_to=event.message_id,
        )
        return
    await deliver_result(
        ctx.renderer,
        chat_id=event.chat_id,
        message_id=event.message_id,
        result=note.content,
        content_type="text",
        user_id=usso_uid,
        workspace_id=workspace_id,
        locale=locale,
        file_name_hint=note.title or None,
        include_actions=False,
    )
    title = note.title or text("labels.note_untitled", locale=locale)
    await ctx.renderer.send_inline_text(
        event.chat_id,
        text("messages.note_view_header", locale=locale, title=title),
        kb.note_view_keyboard(note.uid),
    )


async def _confirm_delete(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    usso_uid: str,
    workspace_id: str,
    note_uid: str,
) -> None:
    note = await notes.get_note(
        user_id=usso_uid, workspace_id=workspace_id, note_uid=note_uid
    )
    if note is None:
        await ctx.renderer.edit_message(
            event.chat_id, event.message_id, text("messages.note_not_found", locale=locale)
        )
        return
    title = note.title or text("labels.note_untitled", locale=locale)
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        text("messages.note_delete_confirm", locale=locale, title=title),
        inline_keyboard=kb.note_delete_confirm_keyboard(note.uid),
    )


async def handle_notes_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle ``note:*`` callbacks. Returns True when handled."""
    if not data.startswith("note:"):
        return False
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, bot_user = verified
    ui_locale = (bot_user.preferred_language if bot_user else None) or locale or "fa"
    workspace_id = notes_workspace_id(bot_user, usso_uid)

    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    if action == "save":
        await _save(event, ctx, ui_locale, usso_uid, workspace_id)
    elif action == "page":
        try:
            page = int(arg or 0)
        except ValueError:
            page = 0
        await send_notes_page(
            ctx,
            chat_id=event.chat_id,
            user_id=usso_uid,
            workspace_id=workspace_id,
            locale=ui_locale,
            page=page,
            edit_message_id=event.message_id,
        )
    elif action == "open" and arg:
        await _open(event, ctx, ui_locale, usso_uid, workspace_id, arg)
    elif action == "del" and arg:
        await _confirm_delete(event, ctx, ui_locale, usso_uid, workspace_id, arg)
    elif action == "delc" and arg:
        deleted = await notes.delete_note(
            user_id=usso_uid, workspace_id=workspace_id, note_uid=arg
        )
        key = "messages.note_deleted" if deleted else "messages.note_not_found"
        await ctx.renderer.send_text(
            event.chat_id, text(key, locale=ui_locale), reply_to=event.message_id
        )
        await send_notes_page(
            ctx,
            chat_id=event.chat_id,
            user_id=usso_uid,
            workspace_id=workspace_id,
            locale=ui_locale,
            page=0,
            edit_message_id=event.message_id,
        )
    return True
