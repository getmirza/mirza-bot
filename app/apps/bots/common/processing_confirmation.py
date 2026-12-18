"""Opt-in private-chat consent for files and links."""

import hashlib
import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from pymongo.asynchronous.collection import AsyncCollection

from apps.bots.common.events import CallbackEvent, FileRef, MessageEvent, MessageRef
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
)
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.models import BotUser
from apps.bots.common.pricing import processing_estimate_line

logger = logging.getLogger(__name__)


def collection() -> AsyncCollection:
    """Return the private collection for this feature."""
    return BotUser.get_pymongo_collection().database["PendingMediaConsent"]


async def ask(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    value: str,
    user: str,
    workspace: str | None,
    locale: str,
) -> None:
    """Store a short-lived request without processing or downloading it."""
    fa = locale == "fa"
    if not event.sender or not event.message_id:
        await ctx.renderer.send_text(
            event.chat_id, "فرستنده مشخص نیست." if fa else "Unknown sender."
        )
        return
    scope = {
        "platform": event.platform,
        "bot": ctx.bot_name,
        "chat": str(event.chat_id),
        "sender": str(event.sender.id),
        "user": user,
        "workspace": workspace,
    }
    key = hashlib.sha256(
        json.dumps([scope, str(event.message_id)], sort_keys=True).encode()
    ).hexdigest()[:32]
    db = collection()
    await db.create_index("expires", expireAfterSeconds=0)
    row = {
        **scope,
        "expires": datetime.now(UTC) + timedelta(minutes=10),
        "payload": {
            "value": value,
            "metadata": {
                k: event.metadata[k]
                for k in ("forwarded", "forward_from", "message_thread_id")
                if k in event.metadata
            },
            "message_id": event.message_id,
            "content_type": event.content_type,
            "file": asdict(event.file) if event.file else None,
            "reply": event.reply_to.message_id if event.reply_to else None,
        },
    }
    await db.update_one({"_id": key}, {"$setOnInsert": row}, upsert=True)
    keyboard = InlineKeyboard(
        rows=[
            [
                InlineButton("پردازش کن" if fa else "Process", f"media_ok:go:{key}"),
                InlineButton("لغو" if fa else "Cancel", f"media_ok:cancel:{key}"),
            ]
        ]
    )
    body = (
        "پردازش این پیام ممکنه از اعتبارت کم کنه. تا ده دقیقه فرصت تأیید داری."
        if fa
        else "Processing this message may use credits. Confirm within 10 minutes."
    )
    estimate = processing_estimate_line(event.file, locale)
    if estimate:
        body += "\n" + estimate
    await ctx.renderer.send_inline_text(
        event.chat_id, body, keyboard, reply_to=event.message_id
    )


async def handle(event: CallbackEvent, ctx: BotRuntimeContext, locale: str) -> None:
    """Consume only the requesting user's pending action, at most once."""
    from apps.bots.common.handlers import messages

    _, choice, token = event.data.split(":", 2)
    if not event.sender or choice not in {"go", "cancel"}:
        return
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return
    user, profile = verified
    workspace = profile.telegram_workspace_id
    row = await collection().find_one_and_update(
        {
            "_id": token,
            "platform": event.platform,
            "bot": ctx.bot_name,
            "chat": str(event.chat_id),
            "sender": str(event.sender.id),
            "user": user,
            "workspace": workspace,
            "expires": {"$gt": datetime.now(UTC)},
            "payload": {"$exists": True},
        },
        {"$unset": {"payload": ""}},
    )
    fa = locale == "fa"
    if not row:
        await ctx.renderer.send_text(
            event.chat_id,
            "این درخواست قبلا بررسی شده، منقضی شده یا متعلق به این حساب نیست."
            if fa
            else "Already handled, expired or unavailable for this account.",
            reply_to=event.message_id,
        )
        return
    go = choice == "go"
    status = (
        ("تأیید شد." if fa else "Confirmed.")
        if go
        else ("لغو شد." if fa else "Cancelled.")
    )
    try:
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            status,
            inline_keyboard=InlineKeyboard(rows=[]),
        )
    except Exception:
        logger.warning("Unable to clear confirmation buttons", exc_info=True)
    if not go:
        return
    data = row["payload"]
    original = MessageEvent(
        platform=event.platform,
        chat_id=event.chat_id,
        sender=event.sender,
        message_id=data["message_id"],
        metadata=data["metadata"],
        content_type=data["content_type"],
        file=FileRef(**data["file"]) if data["file"] else None,
        reply_to=MessageRef(data["reply"]) if data["reply"] else None,
        text=data["value"] if not data["file"] else None,
        caption=data["value"] if data["file"] else None,
    )
    messages._attach_insight_identity(
        original, bot_user=profile, usso_uid=user, workspace_id=workspace
    )
    if original.file:
        original.file.metadata["download_by_file_id"] = True
        await messages._handle_attachment(
            original,
            ctx,
            usso_uid=user,
            locale=locale,
            text_value=data["value"],
            workspace_id=workspace,
        )
    else:
        await messages.handle_urls_message(
            original, ctx, data["value"], user, locale, workspace_id=workspace
        )
