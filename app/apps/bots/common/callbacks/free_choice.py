"""
Handle taps on "run this on the free tier?" for a transcription waiting for credit.

``ffc:free:<task>`` runs the task on the free tier (exactly as automatic
routing did before). ``ffc:decline:<task>`` ends it without processing and
offers the top-up button. Repeated taps are answered by the toolkit with the
same state, or 409 once the question is closed, and then change nothing.
"""

from __future__ import annotations

import logging

import httpx

from apps.ai import delivery_ledger, pending_tasks, request_events
from apps.bots.common import keyboards
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from utils.i18n import text

logger = logging.getLogger(__name__)

_PREFIX = "ffc:"
_CHOICES = frozenset({"free", "decline"})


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
        status = await TranscribeClient.choose_free_fallback(task_uid, choice)
    except httpx.HTTPError:
        logger.exception(
            "free_choice.answer_failed task=%s choice=%s", task_uid, choice
        )
        await ctx.renderer.send_text(
            event.chat_id, text("messages.free_choice_failed", locale=ui_locale)
        )
        return True
    if status == 409:
        # Already answered: the first answer stands and nothing changes here.
        return True

    request_events.emit(
        "free_choice.answered",
        status="info",
        refs=[f"task:{task_uid}"],
        trace_id=meta.get("trace_id"),
        detail=choice,
    )
    if choice == "free":
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            text("messages.free_choice_accepted", locale=ui_locale),
        )
        return True

    # Declined: nothing is processed. The user gets a final message, so the
    # delivery is closed (outcome failed) and no recovery picks it up again.
    await pending_tasks.remove(task_uid)
    await delivery_ledger.note_failed(task_uid, "free_choice_declined")
    await delivery_ledger.collection().update_one(
        {"task_uid": task_uid}, {"$set": {"delivery_state": "delivered"}}
    )
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        text("messages.free_choice_declined", locale=ui_locale),
        inline_keyboard=keyboards.buy_credits_keyboard(),
    )
    return True
