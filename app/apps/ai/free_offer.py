"""
Ask before using the free model, and finish the work after a top-up.

Without credit, the toolkit answers "free is available" instead of running
(``ask_before_free_fallback``). The user picks the free model or a top-up.
A task is replayed (``apps.ai.replay``); a chat question is kept here for a
day and answered on the tap, or right after the purchase. Source: owner,
2026-12-23.
"""

from __future__ import annotations

import json
import logging
import uuid

from apps.ai import request_events
from apps.bots.common import keyboards
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from server.db import get_redis
from utils.i18n import text

logger = logging.getLogger(__name__)

PREFIX = "ffo:"
# The toolkit's markers: a task's error text and the chat call's error code.
TASK_MARKER = "free_available"
CHAT_ERROR_CODE = "insufficient_quota_free_available"
_KEY = "free_offer:"
_USER_KEY = "free_offer_user:"
_TTL_SECONDS = 24 * 3600


class _NotOwnerError(Exception):
    """Someone else tapped the button of a waiting question."""


async def offer_chat(renderer: object, request: dict, *, chat: dict) -> object | None:
    """
    Keep an unanswered chat question and ask how to answer it.

    ``request`` is what the model needs, ``chat`` where the answer goes.
    Returns the sent message.
    """
    offer_id = uuid.uuid4().hex[:16]
    locale = chat["locale"]
    await _keep(offer_id, {**request, **chat})
    request_events.emit("free_offer.asked", status="info", detail="chat")
    return await renderer.send_inline_text(
        chat["chat_id"],
        text("messages.free_offer_question", locale=locale),
        keyboards.free_offer_keyboard(f"c:{offer_id}", locale),
        reply_to=chat["message_id"],
    )


async def _keep(offer_id: str, pending: dict) -> None:
    redis = get_redis()
    if redis is None:
        return
    user_key = f"{_USER_KEY}{pending['user_id']}"
    await redis.set(
        f"{_KEY}{offer_id}",
        json.dumps(pending, ensure_ascii=False),
        ex=_TTL_SECONDS,
    )
    await redis.sadd(user_key, offer_id)
    await redis.expire(user_key, _TTL_SECONDS)


async def _take(offer_id: str, user_id: str | None = None) -> dict | None:
    """
    Claim a waiting question; a second tap or purchase finds nothing.

    With ``user_id``, someone else's tap leaves the question where it is.
    """
    redis = get_redis()
    if redis is None:
        return None
    if user_id is not None:
        seen = await redis.get(f"{_KEY}{offer_id}")
        if seen and str(json.loads(seen)["user_id"]) != user_id:
            raise _NotOwnerError
    raw = await redis.getdel(f"{_KEY}{offer_id}")
    return json.loads(raw) if raw else None


async def _answer(offer_id: str, pending: dict, renderer: object) -> None:
    """Answer a kept question and reply to the user's original message."""
    from apps.ai.clients import CompletionClient
    from apps.bots.common import context
    from apps.bots.common.delivery import deliver_md_result

    locale = pending["locale"]
    try:
        reply = await CompletionClient.complete(
            pending["messages"],
            model=pending.get("model"),
            user_id=pending["user_id"],
            workspace_id=pending.get("workspace_id"),
            audit_source="free_offer",
        )
    except context.InsufficientCreditsError:
        await _keep(offer_id, pending)
        reply = context.failure_reply(
            text("messages.insufficient_credits", locale=locale),
            "insufficient_credits",
        )
    except Exception:
        logger.exception("free_offer.answer_failed")
        # Still unanswered: a later purchase answers it.
        await _keep(offer_id, pending)
        reply = context.failure_reply(
            text("messages.ai_error", locale=locale), "ai_error"
        )
    outcome = await deliver_md_result(
        renderer,
        chat_id=pending["chat_id"],
        message_id=pending["message_id"],
        result=reply,
        content_type="chat",
        user_id=pending["user_id"],
        workspace_id=pending.get("workspace_id"),
        locale=locale,
        include_actions=False,
        free_fallback=bool(getattr(reply, "free_fallback", False)),
    )
    if outcome.message_id is not None and not getattr(reply, "error_kind", None):
        await context.store_message(
            platform=pending["platform"],
            platform_chat_id=str(pending["chat_id"]),
            platform_message_id=str(outcome.message_id),
            role=context.MessageRole.assistant,
            content=reply,
            user_id=pending["user_id"],
            reply_to_platform_message_id=str(pending["message_id"]),
        )


async def run_after_purchase(user_id: str) -> None:
    """Answer the questions that waited for this user's top-up."""
    from apps.bots.common.renderer_registry import find_renderer

    redis = get_redis()
    if redis is None or not user_id:
        return
    await _run_waiting_transcriptions(user_id)
    offer_ids = await redis.smembers(f"{_USER_KEY}{user_id}")
    await redis.delete(f"{_USER_KEY}{user_id}")
    for raw in offer_ids:
        offer_id = raw.decode() if isinstance(raw, bytes) else str(raw)
        try:
            pending = await _take(offer_id)
            renderer = find_renderer(pending["bot_name"]) if pending else None
            if renderer is not None:
                await _answer(offer_id, pending, renderer)
        except Exception:
            logger.exception("free_offer.after_purchase_failed id=%s", offer_id)


async def _run_waiting_transcriptions(user_id: str) -> None:
    """Run the files still waiting on the question: the user paid instead."""
    from apps.ai import free_choice, replay
    from apps.ai.clients import TranscribeClient

    try:
        waiting = await free_choice.awaiting_uids(user_id)
    except Exception:
        logger.exception("free_offer.waiting_transcriptions_unreadable")
        return
    for task_uid in waiting:
        try:
            # Close the held task first; only a closed task can be replayed.
            if await TranscribeClient.choose_free_fallback(task_uid, "decline") != 200:
                continue
            await free_choice.close_declined(task_uid, "free_choice_paid")
            await replay.replay_task(task_uid, "transcribe")
        except Exception:
            logger.exception("free_offer.transcription_after_purchase id=%s", task_uid)


async def handle_free_offer_callback(
    data: str, event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> bool:
    """Handle ``ffo:`` taps ("use the free model"). Returns True when handled."""
    if not data.startswith(PREFIX):
        return False
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, _bot_user = verified
    kind, _, ref = data[len(PREFIX) :].partition(":")

    async def show(key: str) -> None:
        await ctx.renderer.edit_message(
            event.chat_id, event.message_id, text(f"messages.{key}", locale=locale)
        )

    if kind == "c":
        try:
            pending = await _take(ref, str(usso_uid))
        except _NotOwnerError:
            return True
        if pending is None:
            await show("free_choice_settled")
            return True
        await show("free_offer_accepted")
        await _answer(ref, pending, ctx.renderer)
    elif kind == "t":
        from apps.ai import replay

        try:
            _, task = await replay.fetch_task(ref, "promptic")
            if str(task.get("user_id")) != str(usso_uid):
                return True
            await replay.replay_task(ref, "promptic", free_approved=True)
        except replay.ReplayError:
            await show("free_choice_settled")
    request_events.emit("free_offer.accepted", status="info", detail=kind)
    return True
