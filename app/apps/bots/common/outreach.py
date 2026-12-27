"""
The founder's hello: ask new users for feedback, and remind them if they go quiet.

Owner request (2026-12-23): everyone who starts the bot gets a hello signed by
the founder, and someone who stops is asked why. Answers go through the support
channel (``support.py``), so the owner reads and answers them in the admin chat.

Owner request (2026-12-27): the message to a quiet user reminds them that they
can use Mirza, and asks what is in the way. So its words follow where the user
stopped (``_stage``), and it has one-tap answers and a "no more messages"
button. The answers are counted, and so is who asked for work again; the daily
report shows both (``summary``). With ``OUTREACH_WINBACK`` the users from
before the founder messages get the reminder too, once, a few a day.

A user who blocked the bot can not be messaged by it at all. In that case the
admin is told who it was, so the founder can ask them personally.

Off unless ``OUTREACH_ENABLED`` is set. A chat first seen after that is
contacted at most twice; an older one only with ``OUTREACH_WINBACK``, once.

A typed answer counts too ("reply right here"): the first short plain message
within a day of a founder message goes to support, unless it replies to another
message or asks for work.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
from collections import Counter as Tally
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.models import (
    BotOutreach,
    BotUser,
    FeedbackCase,
    MessageLog,
    TaskDelivery,
)
from apps.bots.common.unreachable import is_user_unreachable
from server.config import Settings
from utils.i18n import button, text
from utils.prom import REGISTRY, Counter

logger = logging.getLogger(__name__)

CALLBACK = "support:hello"
WHY_CALLBACK = "outreach:why:"
MUTE_CALLBACK = "outreach:mute"
# Ends the data of a button of the preview: it answers and records nothing.
_PREVIEW = ":p"
HELLO_AFTER = 3600
QUIET_AFTER = 3 * 24 * 3600
# Where a quiet user had stopped; the reminder's words follow it.
STAGES = ("silent", "served", "wall", "quiet")
REASONS = ("quality", "price", "confused", "no_need", "other_tool")
_REASON_ROWS = (("quality", "price"), ("confused",), ("no_need", "other_tool"))
# These answers ask for a sentence more; it goes to the founder.
_ASKS_MORE = ("quality", "other_tool")
# "Not enough credit, the free model can do it": only after these may a
# reminder speak of the free model. The next ones refuse without that way.
# After the last ones the work goes on anyway (the free model, a top-up).
_FREE_ASKED = ("free_offer_question", "free_choice_question")
_NO_CREDIT = (
    "free_choice_declined",
    "credit_overdue",
    "insufficient_credits",
    "insufficient_quota_task",
    "insufficient_quota_task_detailed",
    "insufficient_quota_postpaid",
    "insufficient_quota_postpaid_detailed",
)
# ``processing`` is all a free-model tap on a task leaves in the log.
_GOES_ON = (
    "free_offer_accepted",
    "free_choice_accepted",
    "purchase_charged",
    "processing",
)
WINBACK = "winback"
# Old users are many: a few a day, so a bad reaction shows before all got it.
WINBACK_PER_DAY = 30
WINBACK_SCAN_EVERY = 3600
# Asking for work within this time after a reminder counts as coming back.
RETURN_WINDOW = 14 * 24 * 3600
# The message log is kept this long (its TTL index); older chats are unknown.
LOG_KEPT = 30 * 24 * 3600
_MEDIA = frozenset({"voice", "audio", "video", "document", "photo", "image"})
# What the bot sends as a result. Its only voice is the sample of the first run.
_FILES = _MEDIA - {"voice"}
RETURN_SCAN_EVERY = 600
# The loop ticks every few seconds; who is quiet is looked at this often.
REMIND_SCAN_EVERY = 300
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
_winback_scan_at = 0.0
_return_scan_at = 0.0
_remind_scan_at = 0.0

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
REMINDERS = REGISTRY.register(
    Counter(
        "mirza_bot_outreach_reminders_total",
        "Reminders sent to quiet users, by where they had stopped.",
        {"platform": _PLATFORMS, "stage": STAGES, "source": ("new", WINBACK)},
    )
)
REASONS_TOTAL = REGISTRY.register(
    Counter(
        "mirza_bot_outreach_reasons_total",
        "One-tap answers under a reminder; each user and answer once.",
        {"platform": _PLATFORMS, "stage": STAGES, "reason": (*REASONS, "mute")},
    )
)
RETURNS = REGISTRY.register(
    Counter(
        "mirza_bot_outreach_returns_total",
        "Reminded users who asked for work again within two weeks.",
        {"platform": _PLATFORMS, "stage": STAGES},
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


@functools.cache
def _openings(*keys: str) -> tuple[str, ...]:
    """Return how each of these texts opens: its first line, up to a number."""
    found = set()
    for key in keys:
        for locale in ("fa", "en"):
            whole = text(f"messages.{key}", locale)
            opening = re.split(r"[<{\n]", whole, maxsplit=1)[0].strip()
            if opening:
                found.add(opening)
    return tuple(found)


def _opens_a_line(content: str, marks: tuple[str, ...]) -> bool:
    """Tell whether a line starts with these words; a transcript may only hold them."""
    return any(line.lstrip().startswith(marks) for line in content.splitlines())


def _gave_work(message: dict) -> bool:
    """Tell whether the user sent media, a file or a link; words can be anything."""
    kind = (message.get("content_type") or "text").lower()
    return message.get("sender_is_bot") is not True and (
        kind in _MEDIA
        or bool(message.get("file_name"))
        or "://" in (message.get("content") or "")
    )


def _asked(message: dict) -> bool:
    """Work, or a written line that is neither a menu button nor a command."""
    from apps.ai import user_needs_assurance as needs
    from apps.bots.common.menu import resolve_menu_action

    if _gave_work(message):
        return True
    written = (message.get("content") or "").strip()
    return (
        not written.startswith("/")
        and not resolve_menu_action(written)
        and needs.is_content_request(
            content=written,
            content_type=message.get("content_type"),
            sender_is_bot=message.get("sender_is_bot"),
        )
    )


def _is_result(message: dict, failed: set[str]) -> bool:
    """Tell a file or a task's answer in words from a menu, a notice or a hello."""
    from apps.ai import user_needs_assurance as needs

    kind = (message.get("content_type") or "text").lower()
    task = message.get("task_uid")
    if task in failed:
        return False  # the last word of a failed task is its error
    if kind in _FILES or message.get("file_name"):
        return True
    return bool(task) and needs.is_satisfying_reply(
        content=message.get("content") or "", content_type=kind
    )


async def _failed_tasks(log: list[dict]) -> set[str]:
    """Return the tasks in this chat that ended without a result."""
    tasks = list({message["task_uid"] for message in log if message.get("task_uid")})
    if not tasks:
        return set()
    failed = TaskDelivery.get_pymongo_collection().find(
        {
            "task_uid": {"$in": tasks},
            "outcome": "failed",
            # Failed notes or a summary still deliver the transcript itself.
            "meta_data.auto_structure_failed": {"$ne": True},
        },
        {"task_uid": 1},
    )
    return {row["task_uid"] async for row in failed}


async def _works_elsewhere(row: dict) -> bool:
    """Tell whether this user writes to the bot in another chat, such as a group."""
    if not row.get("user_id"):
        return False
    other = await MessageLog.get_pymongo_collection().find_one({
        "platform": row["platform"],
        "platform_user_id": row["user_id"],
        "direction": "inbound",
        "chat_id": {"$ne": row["chat_id"]},
    })
    return other is not None


async def _stage(row: dict, now: float) -> str:
    """
    Where the user had stopped; it says only what their chat log proves.

    ``wall``: what they last sent was refused for credit with the free model
    offered, and no result came after. ``served``: a result reached them.
    ``silent``: they joined within the life of the log and sent nothing to
    work on. ``quiet``: anything else; the reminder then claims nothing.
    """
    free_asked = _openings(*_FREE_ASKED)
    refused = _openings(*_NO_CREDIT)
    goes_on = _openings(*_GOES_ON)
    asked = served = walled = False
    log = await (
        MessageLog
        .get_pymongo_collection()
        .find(
            {"platform": row["platform"], "chat_id": row["chat_id"]},
            sort=[("created_at", 1)],
        )
        .to_list(None)
    )
    failed = await _failed_tasks(log)
    for message in log:
        content = message.get("content") or ""
        if message.get("direction") == "inbound":
            if _asked(message):
                asked, walled = True, False
        elif content.lstrip().startswith(free_asked):
            walled = True
        elif _opens_a_line(content, goes_on):
            walled = False
        elif not _opens_a_line(content, refused) and _is_result(message, failed):
            served, walled = True, False
    if walled:
        return "wall"
    if served:
        return "served"
    joined_in_the_log = row["started_at"] > now - LOG_KEPT
    if log and joined_in_the_log and not asked and not await _works_elsewhere(row):
        return "silent"
    return "quiet"


def _reminder(stage: str, locale: str, mark: str = "") -> tuple[str, InlineKeyboard]:
    """Return the reminder for a stage and its buttons; the preview sets ``mark``."""
    rows = [
        [
            InlineButton(
                button(f"outreach_why_{reason}", locale),
                callback_data=f"{WHY_CALLBACK}{reason}{mark}",
            )
            for reason in reasons
            # Someone who never got a result can not judge one.
            if not (stage == "silent" and reason == "quality")
        ]
        for reasons in _REASON_ROWS
    ]
    rows.append([
        InlineButton(button("outreach_answer", locale), callback_data=CALLBACK)
    ])
    rows.append([
        InlineButton(
            button("outreach_mute", locale), callback_data=f"{MUTE_CALLBACK}{mark}"
        )
    ])
    body = text(f"messages.outreach_remind_{stage}", locale=locale)
    return body, InlineKeyboard(rows=[row for row in rows if row])


async def _last_inbound(row: dict) -> float:
    """When the user last wrote to the bot (their start if nothing is logged)."""
    # A user who works with the bot in a group is not quiet.
    where = [{"chat_id": row["chat_id"]}]
    if row.get("user_id"):
        where.append({"platform_user_id": row["user_id"]})
    last = await MessageLog.get_pymongo_collection().find_one(
        {"platform": row["platform"], "direction": "inbound", "$or": where},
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
    locale = row.get("locale") or "fa"
    old = row.get("source") == WINBACK
    change = {f"{kind}_at": now, "typed_closed": None}
    if kind == "checkin":
        stage = await _stage(row, now)
        change["stage"] = stage
        body, keyboard = _reminder(stage, locale)
    else:
        answer = InlineButton(button("outreach_answer", locale), callback_data=CALLBACK)
        body = text("messages.outreach_hello", locale=locale)
        keyboard = InlineKeyboard(rows=[[answer]])
    claim = await _rows().update_one(
        {"uid": row["uid"], f"{kind}_at": None}, {"$set": change}
    )
    if not claim.modified_count:
        return False
    try:
        sent = await asyncio.wait_for(
            renderer.send_inline_text(row["chat_id"], body, keyboard), SEND_SECONDS
        )
    except Exception as exc:
        if is_user_unreachable(exc):
            OUTREACH.inc(platform=row["platform"], kind=kind, outcome="blocked")
            await _rows().update_one(
                {"uid": row["uid"]}, {"$set": {"stopped": "blocked"}}
            )
            if old:
                # Many old users have left; the founder is not told of each.
                from apps.bots.common import blocked

                await blocked.mark_user_blocked(row["platform"], row["user_id"])
            else:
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
    if kind == "checkin":
        REMINDERS.inc(
            platform=row["platform"],
            stage=change["stage"],
            source=WINBACK if old else "new",
        )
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
    global _remind_scan_at
    from apps.bots.common.renderer_registry import get_renderer

    # A bot that is not running must not fill every batch.
    names = [
        name
        for name in await _rows().distinct("bot_name")
        if get_renderer(name) is not None
    ]
    base = {"stopped": None, "bot_name": {"$in": names}}
    sent = 0
    hello_due = base | {
        "source": None,
        "hello_at": None,
        "started_at": {"$lte": now - HELLO_AFTER},
    }
    for row in await _rows().find(hello_due).to_list(length=BATCH):
        sent += await _send(row, "hello", now)
    if now < _remind_scan_at:
        return sent
    _remind_scan_at = now + REMIND_SCAN_EVERY
    checkin_due = base | {
        "checkin_at": None,
        "$or": [{"hello_at": {"$lte": now - QUIET_AFTER}}, {"source": WINBACK}],
    }
    old_left = await _winback_left(now)
    # Active users stay due, so this scan is not cut at BATCH before filtering.
    async for row in _rows().find(checkin_due):
        if sent >= BATCH:
            break
        old = row.get("source") == WINBACK
        if old and old_left <= 0:
            continue
        if await _wants_checkin(row, now) and await _send(row, "checkin", now):
            sent += 1
            old_left -= old
    return sent


async def _winback_left(now: float) -> int:
    """How many more old users may be reminded today; none when switched off."""
    if not Settings.outreach_winback:
        return 0
    # A user who blocked the bot got nothing, so takes no place. A failed send
    # may have arrived, and an outage must not open the day to everyone.
    today = await _rows().count_documents({
        "source": WINBACK,
        "checkin_at": {"$gt": now - 24 * 3600},
        "stopped": {"$ne": "blocked"},
    })
    return WINBACK_PER_DAY - today


async def _take_in_old_users(now: float) -> None:
    """
    Give the users from before the founder messages a row; once an hour.

    They get no hello. The reminder then reaches them like anyone who is quiet.
    """
    global _winback_scan_at
    from apps.bots.common.renderer_registry import find_platform_renderer
    from apps.bots.common.support import is_admin_chat

    if not Settings.outreach_winback or now < _winback_scan_at:
        return
    _winback_scan_at = now + WINBACK_SCAN_EVERY
    known = {
        (row["platform"], row["chat_id"])
        async for row in _rows().find({}, {"platform": 1, "chat_id": 1})
    }
    settled = {"blocked_at": None, "created_at": {"$lt": _utc(now - QUIET_AFTER)}}
    async for user in BotUser.get_pymongo_collection().find(settled):
        platform = user.get("platform") or "telegram"
        chat = str(user.get("platform_user_id") or user.get("telegram_user_id") or "")
        bot = find_platform_renderer(platform)
        if not chat or bot is None or (platform, chat) in known:
            continue
        if is_admin_chat(platform, chat):
            continue
        known.add((platform, chat))
        try:
            await BotOutreach(
                platform=platform,
                bot_name=bot[0],
                chat_id=chat,
                user_id=chat,
                locale=user.get("preferred_language") or "fa",
                started_at=_seconds(user["created_at"]),
                source=WINBACK,
            ).insert()
        except DuplicateKeyError:
            continue


def _utc(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _seconds(moment: datetime) -> float:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


async def _worked_again(row: dict) -> float | None:
    """
    When the user first sent work after the reminder, if they did.

    A written line does not count: it is often the answer the reminder asked for.
    """
    later = MessageLog.get_pymongo_collection().find(
        {
            "platform": row["platform"],
            "chat_id": row["chat_id"],
            "direction": "inbound",
            "created_at": {"$gt": _utc(row["checkin_at"])},
        },
        sort=[("created_at", 1)],
    )
    async for message in later:
        if _gave_work(message):
            return _seconds(message["created_at"])
    return None


async def _note_returns(now: float) -> None:
    """Mark the reminded users who sent work again; every ten minutes."""
    global _return_scan_at
    if now < _return_scan_at:
        return
    _return_scan_at = now + RETURN_SCAN_EVERY
    open_rows = {
        "stage": {"$ne": None},
        "checkin_at": {"$gt": now - RETURN_WINDOW},
        "returned_at": None,
    }
    async for row in _rows().find(open_rows):
        came = await _worked_again(row)
        if came is None:
            continue
        marked = await _rows().update_one(
            {"uid": row["uid"], "returned_at": None}, {"$set": {"returned_at": came}}
        )
        if marked.modified_count:
            RETURNS.inc(platform=row["platform"], stage=row["stage"])


async def handle_callback(
    event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> bool:
    """Take a tap under a reminder: why they stopped, or "no more messages"."""
    data = event.data or ""
    if not data.startswith((WHY_CALLBACK, MUTE_CALLBACK)):
        return False
    preview = data.endswith(_PREVIEW)
    data = data.removesuffix(_PREVIEW)
    reason = "mute" if data == MUTE_CALLBACK else data.removeprefix(WHY_CALLBACK)
    if reason != "mute" and reason not in REASONS:
        return False
    if not preview:
        await _note_reason(event, ctx.bot_name, reason)
    said = text(
        f"messages.outreach_said_{reason}",
        locale=locale,
        answer_button=button("outreach_answer", locale),
    )
    if reason not in _ASKS_MORE:
        await ctx.renderer.send_text(event.chat_id, said)
        return True
    from apps.bots.common import support

    if not preview:
        await support.set_pending(event, ctx.bot_name)
    # Their next message goes to the founder, so they get the way out of it.
    cancel = InlineButton(
        button("support_cancel", locale), callback_data=support.CANCEL_CALLBACK
    )
    await ctx.renderer.send_inline_text(
        event.chat_id, said, InlineKeyboard(rows=[[cancel]])
    )
    return True


async def _note_reason(event: CallbackEvent, bot_name: str, reason: str) -> None:
    now = time.time()
    # ``$min`` keeps the first time each reason was said, for the day's report.
    change: dict = {"$min": {f"reasons.{reason}": now}, "$set": {"reason_at": now}}
    if reason == "mute":
        change["$set"]["stopped"] = "muted"
    before = await _rows().find_one_and_update(
        {
            "platform": event.platform,
            "bot_name": bot_name,
            "chat_id": str(event.chat_id),
        },
        change,
    )
    if before is not None and reason not in (before.get("reasons") or {}):
        REASONS_TOTAL.inc(
            platform=event.platform, stage=before.get("stage") or "quiet", reason=reason
        )


async def preview(event: MessageEvent, ctx: BotRuntimeContext, locale: str) -> bool:
    """
    ``/reminders``: show every reminder in this chat, as a user would get it.

    For the admin, and for anyone on a bot with ``OUTREACH_PREVIEW`` (a test
    bot). The buttons answer like the real ones and record nothing.
    """
    from apps.bots.common.support import is_admin_chat

    if not (Settings.outreach_preview or is_admin_chat(event.platform, event.chat_id)):
        return False
    for stage in STAGES:
        body, keyboard = _reminder(stage, locale, _PREVIEW)
        await ctx.renderer.send_inline_text(event.chat_id, body, keyboard)
    return True


async def summary(since: float) -> dict:
    """Tell what the reminders did since then, and in all; for the daily report."""
    rows = _rows()
    # A claimed row of a user who had blocked the bot got no reminder.
    reminded = {"stage": {"$ne": None}, "stopped": {"$nin": ["blocked", "failed"]}}
    sent: Tally = Tally()
    async for row in rows.find(reminded | {"checkin_at": {"$gt": since}}):
        sent[row["stage"]] += 1
    reasons: Tally = Tally()
    async for row in rows.find({"reason_at": {"$gt": since}}):
        said = row.get("reasons") or {}
        reasons.update(reason for reason, at in said.items() if at > since)
    return {
        "sent": dict(sent),
        "reasons": dict(reasons),
        "returned": await rows.count_documents({"returned_at": {"$gt": since}}),
        "sent_total": await rows.count_documents(reminded),
        "returned_total": await rows.count_documents({"returned_at": {"$ne": None}}),
    }


async def run_once(now: float | None = None) -> int:
    """Send the founder messages that are due. Returns how many went out."""
    global _paused_until
    if not Settings.outreach_enabled:
        return 0
    now = now or time.time()
    try:
        await _note_returns(now)
    except Exception:
        logger.warning("outreach_note_returns_failed", exc_info=True)
    if now < _paused_until:
        return 0
    if datetime.fromtimestamp(now, ZoneInfo("Asia/Tehran")).hour not in SEND_HOURS:
        return 0
    try:
        await _take_in_old_users(now)
        return await _send_due(now)
    except _StopBatchError as stop:
        _paused_until = now + stop.seconds
        return 0
