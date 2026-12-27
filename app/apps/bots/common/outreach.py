"""
The founder's hello: ask new users for feedback, and ask again if they go quiet.

Owner request (2026-12-23): everyone who starts the bot gets a hello signed by
the founder, and someone who stops is asked why. Answers go through the support
channel (``support.py``), so the owner reads and answers them in the admin chat.

A user who blocked the bot can not be messaged by it at all. In that case the
admin is told who it was, so the founder can ask them personally.

Off unless ``OUTREACH_ENABLED`` is set. Only chats first seen after that are
contacted, each at most twice.

A typed answer counts too ("reply right here"): the first short plain message
within a day of a founder message goes to support, unless it replies to another
message or asks for work.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.models import BotOutreach, BotUser, FeedbackCase, MessageLog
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
SEND_SECONDS = 20.0
# A typed answer is taken as the reply only when it is short and soon.
ANSWER_WINDOW = 24 * 3600
ANSWER_MAX = 500
_LINK = re.compile(r"https?://|www\.|t\.me/", re.IGNORECASE)
# A message naming a kind of work and asking for it is a request to the bot,
# not an answer to the founder. Both parts are needed: praise names work too.
_WORK = re.compile(
    r"خلاص|جزوه|ترجم|تبدیل|تایپ|زیرنویس|متن|ادغام|پادکست|(?<![آ-ی])ورد(?![آ-ی])|"
    r"پی[ \u200c]?دی[ \u200c]?اف|pdf|word",
    re.IGNORECASE,
)
_ASK = re.compile(
    r"(?<![آ-ی])(?:کن(?:ی|ید|ین)?|بده|بدید|بساز|بنویس|تهیه)(?![آ-ی])|"
    r"(?<![آ-ی])(?:می[ \u200c]?خوا|می[ \u200c]?شه|می[ \u200c]?تونی)"
)
_ARABIC_LETTERS = str.maketrans("يك", "یک")
# Set when the messenger asks the bot to slow down.
_paused_until = 0.0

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
        {"platform": _PLATFORMS, "via": ("button", "reply", "typed")},
    )
)


def _rows() -> AsyncCollection:
    return BotOutreach.get_pymongo_collection()


async def _seen_before(event: MessageEvent) -> bool:
    """
    Tell whether this user was already using the bot before today.

    The message log expires after 30 days, so the user record is checked too.
    """
    day_ago = datetime.now(UTC) - timedelta(days=1)
    user = str(event.sender.id) if event.sender else str(event.chat_id)
    known = await BotUser.get_pymongo_collection().find_one({
        "platform": event.platform,
        "$or": [{"platform_user_id": user}, {"telegram_user_id": user}],
        "created_at": {"$lt": day_ago},
    })
    if known is not None:
        return True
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


def _asks_for_work(text_value: str) -> bool:
    plain = text_value.translate(_ARABIC_LETTERS)
    return bool(_WORK.search(plain) and _ASK.search(plain))


async def is_typed_answer(event: MessageEvent, bot_name: str, text_value: str) -> bool:
    """
    Take the first short plain message after a founder message; only once.

    A reply to some other message and a request for work are left to the bot.
    Replies to the founder message itself are matched by ``is_reply``.
    """
    if (
        event.file is not None
        or event.reply_to is not None
        or not text_value
        or text_value.startswith("/")
        or len(text_value) > ANSWER_MAX
        or _LINK.search(text_value)
    ):
        return False
    chat = {
        "platform": event.platform,
        "bot_name": bot_name,
        "chat_id": str(event.chat_id),
    }
    if _asks_for_work(text_value):
        # They moved on to working with the bot: what follows ("make it
        # complete") belongs to the request. The next founder message reopens.
        await _rows().update_one(chat, {"$set": {"typed_closed": True}})
        logger.info("outreach_typed_skipped reason=work_request")
        return False
    since = time.time() - ANSWER_WINDOW
    claim = await _rows().update_one(
        {
            **chat,
            "typed_closed": None,
            "answered_at": None,
            "stopped": None,
            "$or": [{"hello_at": {"$gt": since}}, {"checkin_at": {"$gt": since}}],
        },
        {"$set": {"answered_at": time.time()}},
    )
    if claim.modified_count:
        REPLIES.inc(platform=event.platform, via="typed")
    return bool(claim.modified_count)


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


class _StopBatchError(Exception):
    """A send failed for a reason that would likely hit the next one too."""

    def __init__(self, seconds: float) -> None:
        super().__init__(seconds)
        self.seconds = seconds


def _slow_down_seconds(exc: Exception) -> float | None:
    """How long the messenger asked the bot to wait; None for other errors."""
    message = str(exc).lower()
    if type(exc).__name__.startswith("FloodWait"):
        value = getattr(exc, "value", None)
        return float(value) if isinstance(value, int | float) else 300.0
    if "too many requests" in message or "flood_wait" in message:
        return 300.0
    return None


async def _send(row: dict, kind: str, now: float) -> bool:
    """Claim and send one founder message; the claim makes it at most once."""
    from apps.bots.common.renderer_registry import get_renderer

    renderer = get_renderer(row["bot_name"])
    if renderer is None:
        return False
    claim = await _rows().update_one(
        {"uid": row["uid"], f"{kind}_at": None},
        {"$set": {f"{kind}_at": now, "typed_closed": None}},
    )
    if not claim.modified_count:
        return False
    locale = row.get("locale") or "fa"
    answer = InlineButton(button("outreach_answer", locale), callback_data=CALLBACK)
    try:
        sent = await asyncio.wait_for(
            renderer.send_inline_text(
                row["chat_id"],
                text(f"messages.outreach_{kind}", locale=locale),
                InlineKeyboard(rows=[[answer]]),
            ),
            SEND_SECONDS,
        )
    except Exception as exc:
        if is_user_unreachable(exc):
            OUTREACH.inc(platform=row["platform"], kind=kind, outcome="blocked")
            await _rows().update_one(
                {"uid": row["uid"]}, {"$set": {"stopped": "blocked"}}
            )
            await _tell_blocked(row)
            return False
        OUTREACH.inc(platform=row["platform"], kind=kind, outcome="failed")
        logger.warning("outreach_send_failed kind=%s", kind, exc_info=True)
        if wait := _slow_down_seconds(exc):
            # Nothing was delivered: give the claim back and wait.
            await _rows().update_one(
                {"uid": row["uid"]}, {"$set": {f"{kind}_at": None}}
            )
        else:
            # It may have arrived, so it is never sent again.
            await _rows().update_one(
                {"uid": row["uid"]}, {"$set": {"stopped": "failed"}}
            )
        raise _StopBatchError(wait or 300) from exc
    message_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    if message_id is not None:
        await _rows().update_one(
            {"uid": row["uid"]}, {"$push": {"message_ids": str(message_id)}}
        )
    OUTREACH.inc(platform=row["platform"], kind=kind, outcome="sent")
    return True


async def _wants_checkin(row: dict, now: float) -> bool:
    """Quiet for long enough, and not already talking to the founder."""
    if row.get("answered_at"):
        return False
    talking = await FeedbackCase.get_pymongo_collection().find_one({
        "kind": "user_support",
        "platform": row["platform"],
        "chat_id": row["chat_id"],
    })
    return talking is None and await _last_inbound(row) <= now - QUIET_AFTER


async def _send_due(now: float) -> int:
    from apps.bots.common.renderer_registry import get_renderer

    # A bot that is not running must not fill every batch.
    names = [
        name
        for name in await _rows().distinct("bot_name")
        if get_renderer(name) is not None
    ]
    base = {"stopped": None, "bot_name": {"$in": names}}
    sent = 0
    hello_due = base | {"hello_at": None, "started_at": {"$lte": now - HELLO_AFTER}}
    for row in await _rows().find(hello_due).to_list(length=BATCH):
        sent += await _send(row, "hello", now)
    checkin_due = base | {
        "checkin_at": None,
        "hello_at": {"$lte": now - QUIET_AFTER},
    }
    # Active users stay due, so this scan is not cut at BATCH before filtering.
    async for row in _rows().find(checkin_due):
        if sent >= BATCH:
            break
        if await _wants_checkin(row, now):
            sent += await _send(row, "checkin", now)
    return sent


async def run_once(now: float | None = None) -> int:
    """Send the founder messages that are due. Returns how many went out."""
    global _paused_until
    if not Settings.outreach_enabled:
        return 0
    now = now or time.time()
    if now < _paused_until:
        return 0
    if datetime.fromtimestamp(now, ZoneInfo("Asia/Tehran")).hour not in SEND_HOURS:
        return 0
    try:
        return await _send_due(now)
    except _StopBatchError as stop:
        _paused_until = now + stop.seconds
        return 0
