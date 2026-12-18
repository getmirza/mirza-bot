"""One editable vote per viewer and summary, without storing the message body."""

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime

from pymongo.asynchronous.collection import AsyncCollection

from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.models import FeedbackCase

logger = logging.getLogger(__name__)


def collection() -> AsyncCollection:
    """Return the private collection for this feature."""
    return FeedbackCase.get_pymongo_collection().database["SummaryVote"]


async def handle_vote(
    event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> None:
    """Acknowledge only after a successful upsert."""
    if not event.callback_id:
        return
    answer = (
        "نظر ثبت نشد. دوباره امتحان کن."
        if locale == "fa"
        else "Vote not saved. Try again."
    )
    if (
        event.sender
        and event.sender.id
        and event.chat_id
        and event.message_id
        and event.data in {"summary_vote:up", "summary_vote:down"}
    ):
        ref = {
            "platform": event.platform,
            "bot": ctx.bot_name,
            "chat": str(event.chat_id),
            "message": str(event.message_id),
        }
        key = hashlib.sha256(
            json.dumps([ref, str(event.sender.id)], sort_keys=True).encode()
        ).hexdigest()
        try:
            async with asyncio.timeout(2):
                await collection().update_one(
                    {"_id": key},
                    {
                        "$set": {
                            **ref,
                            "helpful": event.data == "summary_vote:up",
                            "updated_at": datetime.now(UTC),
                        }
                    },
                    upsert=True,
                )
        except Exception:
            logger.exception("Could not save summary vote")
        else:
            answer = (
                "ممنون، نظرت ثبت شد." if locale == "fa" else "Thanks for your feedback."
            )
    await ctx.renderer.answer_callback(event.callback_id, answer, raw_event=event.raw)
