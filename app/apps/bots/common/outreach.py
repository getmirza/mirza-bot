"""
The founder's hello: ask new users for feedback, and ask again if they go quiet.

Owner request (2026-12-23): everyone who starts the bot gets a hello signed by
the founder, and someone who stops is asked why. Answers go through the support
channel (``support.py``), so the owner reads and answers them in the admin chat.

A user who blocked the bot can not be messaged by it at all. In that case the
admin is told who it was, so the founder can ask them personally.

Off unless ``OUTREACH_ENABLED`` is set. Only chats first seen after that are
contacted, each at most twice.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.models import BotOutreach, BotUser, MessageLog
from apps.bots.common.unreachable import is_user_unreachable
from server.config import Settings
from utils.i18n import button, text
from utils.prom import REGISTRY, Counter

logger = logging.getLogger(__name__)

CALLBACK = "support:hello"
HELLO_AFTER = 3600
QUIET_AFTER = 3 * 24 * 3600
# No messages at night (Tehran time).
SEND_HOURS = range(9, 21)
BATCH = 20

_PLATFORMS = ("telegram", "bale")
OUTREACH = REGISTRY.register(
    Counter(
        "mirza_bot_outreach_total",
        "Founder messages to new users, by kind and outcome.",
        {
            "platform": _PLATFORMS,
            "kind": ("hello", "checkin"),
            "outcome": ("sent", "blocked", "failed"),
        },
    )
)
REPLIES = REGISTRY.register(
    Counter(
        "mirza_bot_outreach_replies_total",
        "Users who answered a founder message, by how they did it.",
        {"platform": _PLATFORMS, "via": ("button", "reply")},
    )
)


def _rows() -> AsyncCollection:
    return BotOutreach.get_pymongo_collection()


async def _seen_before(event: MessageEvent) -> bool:
    """Tell whether this chat was already using the bot before today."""
    day_ago = datetime.now(UTC) - timedelta(days=1)
    old = await MessageLog.get_pymongo_collection().find_one({
        "platform": event.platform,
        "chat_id": str(event.chat_id),
        "created_at": {"$lt": day_ago},
    })
    return old is not None


async def note_start(event: MessageEvent, bot_name: str) -> None:
    """Remember a new user's first /start. Never raises."""
    if not Settings.outreach_enabled or event.chat_type != "private":
        return
    try:
        key = {
            "platform": event.platform,
            "bot_name": bot_name,
            "chat_id": str(event.chat_id),
        }
        if await _rows().find_one(key) or await _seen_before(event):
            return
        sender = event.sender
        await BotOutreach(
            **key,
            user_id=str(sender.id) if sender else str(event.chat_id),
            username=(sender.username or "") if sender else "",
            locale="fa",
            started_at=time.time(),
        ).insert()
    except DuplicateKeyError:
        return
    except Exception:
        logger.warning("outreach_note_start_failed", exc_info=True)


async def is_reply(event: MessageEvent, bot_name: str) -> bool:
    """Tell whether the message is a reply to one of the founder messages."""
    if event.reply_to is None:
        return False
    found = await _rows().find_one({
        "platform": event.platform,
        "bot_name": bot_name,
        "chat_id": str(event.chat_id),
        "message_ids": str(event.reply_to.message_id),
    })
    if found:
        REPLIES.inc(platform=event.platform, via="reply")
    return found is not None


def note_button(event: CallbackEvent) -> None:
    """Count a tap on the answer button."""
    REPLIES.inc(platform=event.platform, via="button")


async def _last_inbound(row: dict) -> float:
    """When the user last wrote to the bot (their start if nothing is logged)."""
    last = await MessageLog.get_pymongo_collection().find_one(
        {
            "platform": row["platform"],
            "chat_id": row["chat_id"],
            "direction": "inbound",
        },
        sort=[("created_at", -1)],
    )
    if not last:
        return row["started_at"]
    created = last["created_at"]
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return max(created.timestamp(), row["started_at"])


async def _tell_blocked(row: dict) -> None:
    from apps.bots.common import blocked

    await blocked.mark_user_blocked(row["platform"], row["user_id"])
    user = await BotUser.get_pymongo_collection().find_one({
        "platform": row["platform"],
        "platform_user_id": row["user_id"],
    })
    contact = [f"شناسه: {row['user_id']}"]
    if row.get("username"):
        contact.append(f"@{row['username']}")
    if user and user.get("phone_number"):
        contact.append(user["phone_number"])
    await blocked._tell_admin(
        row["platform"],
        row["bot_name"],
        "🚪 کاربر تازه ربات را بلاک کرده و دیگر از ربات پیامی نمی‌گیرد.\n"
        "اگر می‌خواهی دلیلش را بدانی، خودت بپرس:\n" + " · ".join(contact),
    )


async def _send(row: dict, kind: str, now: float) -> bool:
    """Claim and send one founder message; the claim makes it at most once."""
    from apps.bots.common.renderer_registry import get_renderer

    renderer = get_renderer(row["bot_name"])
    if renderer is None:
        return False
    claim = await _rows().update_one(
        {"uid": row["uid"], f"{kind}_at": None}, {"$set": {f"{kind}_at": now}}
    )
    if not claim.modified_count:
        return False
    locale = row.get("locale") or "fa"
    answer = InlineButton(button("outreach_answer", locale), callback_data=CALLBACK)
    try:
        sent = await renderer.send_inline_text(
            row["chat_id"],
            text(f"messages.outreach_{kind}", locale=locale),
            InlineKeyboard(rows=[[answer]]),
        )
    except Exception as exc:
        blocked_bot = is_user_unreachable(exc)
        outcome = "blocked" if blocked_bot else "failed"
        OUTREACH.inc(platform=row["platform"], kind=kind, outcome=outcome)
        await _rows().update_one({"uid": row["uid"]}, {"$set": {"stopped": outcome}})
        if blocked_bot:
            await _tell_blocked(row)
        else:
            logger.warning("outreach_send_failed kind=%s", kind, exc_info=True)
        return False
    message_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    if message_id is not None:
        await _rows().update_one(
            {"uid": row["uid"]}, {"$push": {"message_ids": str(message_id)}}
        )
    OUTREACH.inc(platform=row["platform"], kind=kind, outcome="sent")
    return True


async def run_once(now: float | None = None) -> int:
    """Send the founder messages that are due. Returns how many went out."""
    if not Settings.outreach_enabled:
        return 0
    now = now or time.time()
    if datetime.fromtimestamp(now, ZoneInfo("Asia/Tehran")).hour not in SEND_HOURS:
        return 0
    sent = 0
    hello_due = {
        "stopped": None,
        "hello_at": None,
        "started_at": {"$lte": now - HELLO_AFTER},
    }
    for row in await _rows().find(hello_due).to_list(length=BATCH):
        sent += await _send(row, "hello", now)
    checkin_due = {
        "stopped": None,
        "checkin_at": None,
        "hello_at": {"$lte": now - QUIET_AFTER},
    }
    # Active users stay due, so this scan is not cut at BATCH before filtering.
    async for row in _rows().find(checkin_due):
        if sent >= BATCH:
            break
        if await _last_inbound(row) <= now - QUIET_AFTER:
            sent += await _send(row, "checkin", now)
    return sent
