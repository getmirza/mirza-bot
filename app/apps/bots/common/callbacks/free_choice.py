"""
Handle taps on "run this on the free tier?" for a transcription waiting for credit.

``ffc:free:<task>`` runs the task on the free tier (exactly as automatic
routing did before). ``ffc:charge:<task>`` ends it, offers the top-up button
and runs the file again by itself after the purchase. The toolkit decides the single winner: a repeated
or losing tap gets 409, and the message is then shown as settled without
buttons.
"""

from __future__ import annotations

import logging

import httpx

from apps.ai import delivery_ledger, request_events
from apps.ai import free_choice as free_choice_state
from apps.bots.common import keyboards
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from utils.i18n import text

logger = logging.getLogger(__name__)

_PREFIX = "ffc:"
# "decline" stays for buttons sent before "charge" replaced it.
_CHOICES = frozenset({"free", "charge", "decline"})


async def handle_free_choice_callback(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> bool:
    """Handle ffc:* callbacks. Returns True when handled."""
    if not data.startswith(_PREFIX):
        return False

    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, _bot_user = verified

    choice, _, task_uid = data[len(_PREFIX) :].partition(":")
    if choice not in _CHOICES or not task_uid:
        return True

    row = await delivery_ledger.get(task_uid)
    if row is None or str(row.get("user_id")) != str(usso_uid):
        logger.warning("free_choice.not_owner task=%s", task_uid)
        return True

    from apps.ai.clients import TranscribeClient

    meta = row.get("meta_data") or {}
    ui_locale = meta.get("locale", locale)
    try:
        # For the toolkit, choosing a top-up closes the free question.
        status = await TranscribeClient.choose_free_fallback(
            task_uid, "free" if choice == "free" else "decline"
        )
    except httpx.HTTPError:
        logger.exception(
            "free_choice.answer_failed task=%s choice=%s", task_uid, choice
        )
        await ctx.renderer.send_text(
            event.chat_id, text("messages.free_choice_failed", locale=ui_locale)
        )
        return True
    if status == 409:
        # Already answered (or closed): show that, and drop the live buttons.
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text("messages.free_choice_settled", locale=ui_locale),
        )
        return True

    request_events.emit(
        "free_choice.answered",
        status="info",
        refs=[f"task:{task_uid}"],
        trace_id=meta.get("trace_id"),
        detail=choice,
    )
    if choice == "free":
        # The free queue may take a while: the wait limit starts again from here.
        await free_choice_state.restart_clock(task_uid)
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text("messages.free_choice_accepted", locale=ui_locale),
        )
        return True

    await free_choice_state.close_declined(task_uid, "free_choice_declined")
    if choice == "charge":
        from apps.ai.replay import record_user_failed_task

        # The purchase notice replays it, so the user sends nothing again.
        await record_user_failed_task(str(usso_uid), task_uid, "transcribe")
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        text(
            "messages.free_offer_waiting"
            if choice == "charge"
            else "messages.free_choice_declined",
            locale=ui_locale,
        ),
        inline_keyboard=keyboards.buy_credits_keyboard(),
    )
    return True
