r"""
User-needs assurance: make sure real user requests get real answers.

Complements the 10-minute unanswered watchdog with a periodic digest that
classifies recent inbound requests as met / unmet, so the admin's inbox
is the source of truth for \"are users getting what they need?\".
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from apps.ai import needs_report
from apps.ai.recovery import NON_FINAL_PREFIXES
from apps.bots.common import owner_text
from apps.bots.common.feedback import is_feedback_text
from apps.bots.common.menu import MENU_ACTIONS
from apps.bots.common.models import MessageLog
from apps.bots.common.text_limits import is_drawn_line
from server.config import Settings
from utils import background
from utils.work_scope import work_scope

logger = logging.getLogger(__name__)

# How often to DM admin a needs digest (default 3 hours).
DEFAULT_DIGEST_SECONDS = 3 * 60 * 60
# How often the loop checks whether the daily report is due.
REPORT_CHECK_SECONDS = 15 * 60
# Look back this far when building the digest.
DEFAULT_LOOKBACK_HOURS = 24
# A younger request may still be answered; the watchdog covers it meanwhile.
_ALERT_MIN_AGE_SECONDS = 10 * 60
# Only keeps two ticks from sending at once. That the owner was told is
# recorded after delivery (admin_notify), so a cut or failed send is repeated.
_FORWARD_CLAIM_TTL = 10 * 60

# Apologies promise a result later, so they never count as meeting the need.
_PROCESSING_PREFIXES = (
    "دارم",
    # File receipt (older wording); it used to count as the answer itself.
    "درخواست دریافت شد",
    "Request received",
    "درخواستت توی صف",
    "هنوز نتونستم",
    "هنوز دارم",
    "در حال",
    "Processing",
    "هنوز در حال پردازش",
    "هنوز در حال انجام",
    "Still processing",
    "پوزش",
    "Sorry",
)
_ERROR_SNIPPETS = (
    "فعلاً نمی‌تونم این لینک رو بخونم",
    "I can't read this link right now",
    "به خاطر صورتحساب عقب‌افتاده",
    "An overdue invoice is blocking",
    "اعتبارت برای این درخواست کافی نیست",
    "از «خرید سکه» حسابت رو شارژ کن",
    "خطایی رخ داد",
    "نتونستم این درخواست رو کامل کنم",
    "خطایی در پردازش",
    "بیش از حد طول کشید",
    "با ادمین تماس",
    "در پردازش این فایل مشکلی پیش آمده است",
    "پوزش می‌خواهیم؛ در پردازش این درخواست مشکلی پیش آمد",
    "پوزش میخواهیم؛ در پردازش این درخواست مشکلی پیش آمد",
    "An error occurred",
    "took too long",
    "اعتبار سکه برای این درخواست کافی نیست",
    "اعتبار قابل‌استفاده برای این درخواست کافی نیست",
    "This needs about",
    "Not enough coins for this",
    "Not enough credit for this",
    "You're out of coins",
)
# The user was told to top up or settle an invoice: an answer, not a failure.
_CREDIT_REFUSAL = re.compile(
    r"(?:اعتبار|سکه)[^.\n]{0,40}کافی نیست|صورتحساب عقب‌افتاده|"
    r"«خرید سکه» حسابت رو شارژ کن|"
    r"An overdue invoice is blocking|This needs about|out of coins|"
    r"(?:Not|not|don't have) enough (?:coins|credit)|credit is not enough|"
    # The free offer, and the reply to declining it or letting it expire.
    r"^اعتبارت تمام شده|باید حسابت رو شارژ کنی|^حسابت رو که شارژ کنی|"
    r"^Your credit has run out|need to top up your account|^Once you top up"
)
_MAX_REFUSAL_CHARS = 600
_SMALL_TALK_CHARS = 40
_NOISE_COMMANDS = {
    "/start",
    "/help",
    "/menu",
    "/gift",
    "/balance",
    "/lang",
    "/account",
    "/settings",
    "/info",
    "/version",
    "/models",
    "/profile",
}
_IMMEDIATE_MENU_ACTIONS = {"help", "account", "settings"}
_NON_ANSWER_REPLIES = {
    "باشه",
    "باشه عزیزم",
    "حتما",
    "حتماً",
    "چشم",
    "اوکی",
    "بله",
    "خیر",
    "ok",
    "okay",
    "sure",
    "yes",
    "no",
    "got it",
}
_CONTENT_BUCKETS = (
    "met",
    "no_credit",
    "small_talk",
    "unmet_stuck",
    "unmet_failed",
    "unmet_silence",
)
# The «taking longer than usual» notice (messages.task_delayed_apology).
_DELAY_NOTICE_PREFIXES = (
    "هنوز دارم روی درخواستت کار می‌کنم",
    "Sorry, this request is taking",
)
_PHONE_RE = re.compile(r"^[\s\d+\-()]{8,20}$")


def _is_immediate_menu_request(text: str) -> bool:
    first = text.split()[0].lower() if text.split() else ""
    return (
        first.startswith("/") and first.split("@")[0] in _NOISE_COMMANDS
    ) or MENU_ACTIONS.get(text) in _IMMEDIATE_MENU_ACTIONS


def _digest_seconds() -> int:
    raw = getattr(Settings, "needs_digest_seconds", None)
    if raw is None:
        return int(os.getenv("NEEDS_DIGEST_SECONDS", str(DEFAULT_DIGEST_SECONDS)))
    return int(raw)


def _lookback_hours() -> int:
    raw = getattr(Settings, "needs_lookback_hours", None)
    if raw is None:
        return int(os.getenv("NEEDS_LOOKBACK_HOURS", str(DEFAULT_LOOKBACK_HOURS)))
    return int(raw)


def _is_spam_text(text: str) -> bool:
    """Detect promotional/scam messages not tracked as real user needs."""
    lowered = text.lower()
    # Chinese spam bot signatures or massive link drops
    if any(char >= "\u4e00" and char <= "\u9fff" for char in text) and (
        "http" in lowered or "@" in lowered
    ):
        return True
    return "免费看片" in text or "双向联系" in text


def is_content_request(
    *,
    content: str,
    content_type: str | None,
    file_name: str | None = None,
    sender_is_bot: bool | None = None,
) -> bool:
    """Classify an inbound message as a real content request."""
    ct = (content_type or "text").lower()
    if sender_is_bot is not False or ct == "contact":
        return False
    if ct in {"voice", "audio", "video", "document", "photo", "image"}:
        return True
    if file_name:
        return True
    text = (content or "").strip()
    if not text:
        return False
    if is_drawn_line(text) or _is_immediate_menu_request(text):
        return False
    return _is_eligible_content_text(text)


def _is_eligible_content_text(text: str) -> bool:
    """Check whether text is content intent rather than spam or account data."""
    if _is_spam_text(text) or _PHONE_RE.match(text.replace(" ", "")):
        return False
    if "://" in text or text.startswith("www."):
        return True
    if len(text) >= 8:
        return True
    return _is_short_numeric_reply(text)


def _is_short_numeric_reply(text: str) -> bool:
    """Return whether a short numeric reply is a content-intent selection."""
    return text.isdigit() and len(text) <= 3


def is_satisfying_reply(
    *,
    content: str,
    content_type: str | None,
    file_name: str | None = None,
) -> bool:
    """
    Decide whether an outbound message meets the user's need.

    Processing heartbeats and error apologies do NOT count — those are why
    the admin lost confidence (Hamidi stayed on «در حال پردازش…»).
    Documents and non-error text/captions do count.
    """
    ct = (content_type or "text").lower()
    if ct in {"document", "photo", "image", "video", "audio", "voice"}:
        return True
    if file_name:
        return True
    text = (content or "").strip()
    if not text:
        return False
    if text.startswith((*_PROCESSING_PREFIXES, *NON_FINAL_PREFIXES)):
        return False
    if any(s in text for s in _ERROR_SNIPPETS) or is_credit_refusal(content=text):
        return False
    acknowledgement = re.sub(r"[^\w\s]", "", text.casefold()).strip()
    return acknowledgement not in _NON_ANSWER_REPLIES


def is_credit_refusal(*, content: str) -> bool:
    """Identify the reply that says the user's credit is not enough."""
    text = content or ""
    # Our own texts are short; a long answer may only mention the words.
    return (
        len(text) < _MAX_REFUSAL_CHARS
        and not text.startswith(NON_FINAL_PREFIXES)
        and bool(_CREDIT_REFUSAL.search(text))
    )


def is_failure_reply(*, content: str) -> bool:
    """Identify whether outbound text contains a known failure message."""
    text = (content or "").strip()
    return any(s in text for s in _ERROR_SNIPPETS) and not is_credit_refusal(
        content=text
    )


def _is_acknowledged_talk(row: MessageLog, latest: MessageLog | None) -> bool:
    """
    Tell whether a plain message only got «باشه» back.

    «برو بابا» → «باشه» needs nobody. A promise the bot then breaks is found by
    the friction judge, which reads the whole conversation.
    """
    if row.file_name or (row.content_type or "text") != "text" or latest is None:
        return False
    said = row.content or ""
    if len(said) > _SMALL_TALK_CHARS or "://" in said or "www." in said:
        return False
    words = re.sub(r"[^\w\s]", "", (latest.content or "").casefold()).strip()
    return words in _NON_ANSWER_REPLIES


async def _claim(key: str, ttl: int) -> bool:
    from server.db import get_redis

    redis = get_redis()
    if redis is None:
        return True
    return bool(await redis.set(f"needs_assurance:{key}", "1", nx=True, ex=ttl))


def _host_hint(text: str) -> str:
    for part in (text or "").split():
        if "://" in part or part.startswith("www."):
            try:
                host = urlparse(part if "://" in part else f"https://{part}").netloc
                return host or part[:40]
            except Exception:
                return part[:40]
    return (text or "")[:60]


def _age_seconds(start: datetime | None, end: datetime) -> int | None:
    if start is None:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    return max(0, int((end - start).total_seconds()))


def _preview(text: str | None, limit: int = 180) -> str | None:
    normalized = " ".join((text or "").split())
    if not normalized:
        return None
    return normalized[:limit] + ("…" if len(normalized) > limit else "")


def _feedback_item(row: MessageLog, content: str) -> dict[str, Any]:
    return {
        "chat_id": row.chat_id,
        "message_id": str(row.message_id or ""),
        "username": row.username,
        "first_name": row.first_name,
        "preview": _preview(content, 120),
        "created_at": row.created_at,
    }


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _onboarded_at(chat_ids: set[str]) -> dict[str, datetime]:
    """
    Map platform user id -> when the bot started serving the user.

    Asks the gate itself (auth_gate._identity_verified), so the watcher cannot
    drift from it again. Watching only verified phones left every Telegram
    user out of the report and alerts.
    """
    from apps.bots.common.auth_gate import _identity_verified
    from apps.bots.common.models import BotUser

    if not chat_ids:
        return {}
    ids = list(chat_ids)
    users = await BotUser.find({
        "$or": [
            {"platform_user_id": {"$in": ids}},
            {"telegram_user_id": {"$in": ids}},
        ],
    }).to_list()
    result: dict[str, datetime] = {}
    for user in users:
        if not _identity_verified(user, user.platform):
            continue
        for key in (user.platform_user_id, user.telegram_user_id):
            if not key or user.created_at is None:
                continue
            created = _as_utc(user.created_at)
            if key not in result or created < result[key]:
                result[key] = created
    return result


def _is_pre_onboarding(row: MessageLog, onboarded_at: dict[str, datetime]) -> bool:
    """Check whether a request arrived before the user could be served."""
    started = onboarded_at.get(str(row.chat_id))
    if started is None or row.created_at is None:
        return started is None
    return _as_utc(row.created_at) < started


async def is_pre_onboarding_request(row: MessageLog) -> bool:
    """Check if a message arrived before onboarding finished."""
    return _is_pre_onboarding(row, await _onboarded_at({str(row.chat_id)}))


async def _classify_window(since: datetime) -> dict[str, list[dict[str, Any]]]:
    """Return buckets: met, unmet_*, plus feedback (overlaps the others)."""
    inbound, onboarded_at = await _load_inbound_requests(since)
    pending_by_reply = await _pending_tasks_by_reply()
    buckets = _empty_needs_buckets()

    for row in inbound:
        await _classify_inbound_row(
            row,
            onboarded_at=onboarded_at,
            pending_by_reply=pending_by_reply,
            buckets=buckets,
        )
    _settle_resent_requests(buckets)
    return buckets


def _request_key(row: MessageLog, content: str) -> str | None:
    """Return what makes two sends the same request: the file name, else the text."""
    if row.file_name:
        return f"file:{row.file_name}"
    text = " ".join(content.split())
    return f"text:{text}" if text else None


def _settle_resent_requests(buckets: dict[str, list[dict[str, Any]]]) -> None:
    """
    Count an unmet request as met when the user sent it again and got an answer.

    After a failure users often send the same file again; the second send
    answers the need, so the first must not alert the admin for a day.
    """
    answered: dict[tuple[str, str], list[datetime]] = {}
    for item in buckets["met"]:
        if item.get("request_key") and item.get("created_at") is not None:
            key = (str(item["chat_id"]), item["request_key"])
            answered.setdefault(key, []).append(_as_utc(item["created_at"]))
    for name in ("unmet_stuck", "unmet_failed", "unmet_silence"):
        kept = []
        for item in buckets[name]:
            key = (str(item["chat_id"]), item.get("request_key") or "")
            sent = item.get("created_at")
            later = answered.get(key, [])
            if sent is not None and any(t > _as_utc(sent) for t in later):
                item["state"] = "met"
                item["answered_on_resend"] = True
                buckets["met"].append(item)
            else:
                kept.append(item)
        buckets[name] = kept


async def _load_inbound_requests(
    since: datetime,
) -> tuple[list[MessageLog], dict[str, datetime]]:
    """Load private inbound records and onboarding timestamps."""
    inbound = await MessageLog.find({
        "direction": "inbound",
        "created_at": {"$gte": since},
        "chat_type": {"$in": ["private", "Private", None]},
    }).to_list()
    onboarded_at = await _onboarded_at({
        str(row.chat_id) for row in inbound if row.sender_is_bot is False
    })
    return inbound, onboarded_at


async def _pending_tasks_by_reply() -> dict[str, dict]:
    """Index active tasks by the user message they answer."""
    from apps.ai import free_choice, pending_tasks

    pending_by_reply: dict[str, dict] = {}
    try:
        tasks = await pending_tasks.all_pending()
        # An open question waits on the user, not on us.
        asked = await free_choice.awaiting_uids() if tasks else set()
        for task in tasks:
            if task["task_uid"] in asked:
                continue
            meta = task.get("meta_data") or {}
            reply_id = meta.get("reply_to_message_id")
            if reply_id is not None:
                pending_by_reply[str(reply_id)] = task
    except Exception:
        logger.debug("needs: pending list failed", exc_info=True)
    return pending_by_reply


def _empty_needs_buckets() -> dict[str, list[dict[str, Any]]]:
    """Create empty buckets for each user-request outcome."""
    return {
        "met": [],
        "no_credit": [],
        "small_talk": [],
        "unmet_stuck": [],
        "unmet_failed": [],
        "unmet_silence": [],
        "feedback": [],
        "spam": [],
        "pre_onboarding": [],
        "inbound_chats": [],
    }


async def _classify_inbound_row(
    row: MessageLog,
    *,
    onboarded_at: dict[str, datetime],
    pending_by_reply: dict[str, dict],
    buckets: dict[str, list[dict[str, Any]]],
) -> None:
    """Add a human inbound message to its relevant buckets."""
    if row.sender_is_bot is not False:
        return
    content = row.content or ""
    buckets["inbound_chats"].append(row.chat_id)
    if row.content_type in (None, "text") and _is_spam_text(content):
        buckets["spam"].append(_feedback_item(row, content))
        return
    if row.content_type in (None, "text") and is_feedback_text(content):
        buckets["feedback"].append(_feedback_item(row, content))
    if not is_content_request(
        content=content,
        content_type=row.content_type,
        file_name=row.file_name,
        sender_is_bot=row.sender_is_bot,
    ):
        return
    message_id = str(row.message_id or "")
    if not message_id:
        return
    if _is_pre_onboarding(row, onboarded_at):
        buckets["pre_onboarding"].append(_feedback_item(row, content))
        return
    await _classify_request_outcome(
        row,
        message_id,
        content=content,
        pending_by_reply=pending_by_reply,
        buckets=buckets,
    )


async def _classify_request_outcome(
    row: MessageLog,
    message_id: str,
    *,
    content: str,
    pending_by_reply: dict[str, dict],
    buckets: dict[str, list[dict[str, Any]]],
) -> None:
    """Find outbound replies and assign a request outcome."""
    outs = await _outbound_replies(row, message_id)
    _append_outcome_bucket(
        row,
        message_id,
        content=content,
        outs=outs,
        pending=pending_by_reply.get(message_id),
        buckets=buckets,
    )


async def _outbound_replies(row: MessageLog, message_id: str) -> list[MessageLog]:
    """Fetch direct replies and replies chained to intermediate messages."""
    outs = await MessageLog.find({
        "direction": "outbound",
        "chat_id": row.chat_id,
        "reply_to_message_id": message_id,
    }).to_list()
    out_ids = [str(out.message_id) for out in outs if out.message_id]
    if out_ids:
        chained = await MessageLog.find({
            "direction": "outbound",
            "chat_id": row.chat_id,
            "reply_to_message_id": {"$in": out_ids},
        }).to_list()
        outs.extend(chained)
    outs.sort(key=lambda out: out.created_at or datetime.min.replace(tzinfo=UTC))
    return outs


def _append_outcome_bucket(
    row: MessageLog,
    message_id: str,
    *,
    content: str,
    outs: list[MessageLog],
    pending: dict | None,
    buckets: dict[str, list[dict[str, Any]]],
) -> None:
    """Summarize one request and append its terminal or pending state."""
    latest = outs[-1] if outs else None
    last_out_at = latest.created_at if latest else None
    if last_out_at is not None and last_out_at.tzinfo is None:
        last_out_at = last_out_at.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    pending_age = (
        max(0, int(time.time() - pending["submitted_at"])) if pending else None
    )
    item = {
        "chat_id": row.chat_id,
        "message_id": message_id,
        "username": row.username,
        "first_name": row.first_name,
        "bot_name": row.bot_name,
        "platform": row.platform or "telegram",
        "content_type": row.content_type,
        "file_name": row.file_name,
        "request_key": _request_key(row, content),
        "preview": _host_hint(content) or (row.file_name or row.content_type or ""),
        "created_at": row.created_at,
        "age_seconds": _age_seconds(row.created_at, now),
        "outbound_count": len(outs),
        "last_outbound_at": last_out_at,
        "last_outbound_type": latest.content_type if latest else None,
        "last_outbound_preview": _preview(latest.content) if latest else None,
        "pending_task": pending["task_uid"] if pending else None,
        "pending_type": pending["task_type"] if pending else None,
        "pending_age_seconds": pending_age,
    }
    failed = any(is_failure_reply(content=out.content or "") for out in outs)
    first_answer = next(
        (
            out
            for out in outs
            if is_satisfying_reply(
                content=out.content or "",
                content_type=out.content_type,
                file_name=out.file_name,
            )
        ),
        None,
    )
    satisfied = first_answer is not None
    # What the user lived through, not only how it ended: how long the first
    # real answer took, whether an error or a "taking longer" notice came
    # first. A request answered after 2 hours and four failures used to be
    # just one more «برطرف‌شده».
    item["answer_seconds"] = (
        _age_seconds(row.created_at, _as_utc(first_answer.created_at))
        if first_answer is not None and first_answer.created_at is not None
        else None
    )
    item["saw_error"] = failed
    item["delay_notice"] = any(
        (out.content or "").startswith(_DELAY_NOTICE_PREFIXES) for out in outs
    )
    if satisfied:
        state = "met"
    elif failed:
        state = "unmet_failed"
    elif not pending and latest and is_credit_refusal(content=latest.content or ""):
        # The last word only: a promise or an apology after it is still open.
        state = "no_credit"
    elif not pending and _is_acknowledged_talk(row, latest):
        state = "small_talk"
    elif pending or outs:
        state = "unmet_stuck"
    else:
        state = "unmet_silence"
    item["state"] = state
    buckets[state].append(item)


async def _cumulative_stats() -> dict[str, int | None]:
    """
    Count retained users and messages.

    Users are permanent; message logs expire after 30 days, so the message count
    represents retained history rather than a lifetime total.
    """
    from apps.bots.common.models import BotUser, MessageLog

    stats: dict[str, int | None] = {"users": None, "messages": None, "requests": None}
    try:
        stats["users"] = await BotUser.find({}).count()
    except Exception:
        logger.debug("needs: user count failed", exc_info=True)
    try:
        stats["messages"] = await MessageLog.find({
            "direction": "inbound",
            "sender_is_bot": False,
        }).count()
    except Exception:
        logger.debug("needs: message count failed", exc_info=True)
    return stats


async def _notify_unmet_item(item: dict[str, Any], *, reason: str) -> None:
    from apps.ai.routes import _admin_chat_id_for_platform
    from apps.bots.common.admin_notify import (
        notify_admin_with_user_message,
        was_told,
    )
    from apps.bots.common.renderer_registry import (
        get_renderer,
        get_renderer_for_platform,
    )

    age = item.get("age_seconds")
    if age is not None and age < _ALERT_MIN_AGE_SECONDS:
        return
    platform = str(item.get("platform") or "telegram")
    admin_id = _admin_chat_id_for_platform(platform)
    if not admin_id:
        return
    bot_name = item.get("bot_name")
    renderer = get_renderer(str(bot_name)) if bot_name else None
    if renderer is None:
        renderer = get_renderer_for_platform(platform)
    if renderer is None:
        return
    # The error and stuck alerts may have told the owner about it already.
    if await was_told(platform, item["chat_id"], item["message_id"]):
        return
    claim_key = f"fwd:{platform}:{item['chat_id']}:{item['message_id']}"
    if not await _claim(claim_key, _FORWARD_CLAIM_TTL):
        return

    await notify_admin_with_user_message(
        renderer,
        admin_id=admin_id,
        user_chat_id=item.get("chat_id"),
        user_message_id=item.get("message_id"),
        context_text=await _unmet_text(item, reason),
        platform=platform,
    )


async def _unmet_text(item: dict[str, Any], reason: str) -> str:
    """Say who has the problem, what they sent, and what the bot said last."""
    lines = [
        reason,
        owner_text.user_line(
            item.get("platform"),
            username=item.get("username"),
            name=item.get("first_name"),
            chat_id=item.get("chat_id"),
        ),
    ]
    sent = f"درخواست: {owner_text.request_kind(item.get('content_type'))}"
    if item.get("created_at"):
        sent += f"، ساعت {owner_text.clock(item['created_at'])}"
    lines.append(f"{sent} ({owner_text.duration(item.get('age_seconds'))} پیش)")
    if item.get("last_outbound_preview"):
        lines.append(f"آخرین پیام بات به او: {item['last_outbound_preview']}")
    lines.append("لازم است: گفت‌وگو را ببین و به کاربر جواب بده.")
    try:
        if code := await _trace_code(item):
            lines.append(f"جزئیات: /trace_{code}")
    except Exception:
        logger.debug("needs: trace code failed", exc_info=True)
    return "\n".join(lines)


def _admin_chats() -> set[str]:
    return {
        str(chat)
        for chat in (Settings.admin_chat_id, Settings.bale_admin_chat_id)
        if chat
    }


def _chat_variants(value: object) -> list[object]:
    """Return a chat or message id both ways it may be stored (str and int)."""
    text = str(value)
    return [text, int(text)] if text.lstrip("-").isdigit() else [text]


async def _trace_code(item: dict[str, Any]) -> str | None:
    """Return the request's 8-character code, as /trace and notices show it."""
    from apps.bots.common.models import TaskDelivery

    row = await TaskDelivery.get_pymongo_collection().find_one(
        {
            "meta_data.chat_id": {"$in": _chat_variants(item.get("chat_id"))},
            "meta_data.reply_to_message_id": {
                "$in": _chat_variants(item.get("message_id"))
            },
        },
        {"meta_data.trace_id": 1},
        sort=[("created_at", 1)],
    )
    trace = ((row or {}).get("meta_data") or {}).get("trace_id")
    return str(trace).replace("-", "")[-8:] if trace else None


async def _add_task_counts(facts: needs_report.Facts, since: datetime) -> None:
    from apps.bots.common.models import TaskDelivery

    tasks = TaskDelivery.get_pymongo_collection()
    window = {"created_at": {"$gte": since}}
    facts.tasks_total = await tasks.count_documents(window)
    failed = tasks.find({**window, "outcome": "failed"}, {"failure_reason": 1})
    async for row in failed:
        reason = str(row.get("failure_reason") or "processing_error")
        facts.tasks_failed[reason] += 1
    facts.tasks_undelivered = await tasks.count_documents({
        **window,
        "delivery_state": "escalated",
        "outcome": {"$ne": "failed"},
    })
    facts.tasks_resubmitted = await tasks.count_documents({
        **window,
        "processing_state": "replaced",
    })


async def _add_purchase_counts(facts: needs_report.Facts, since: datetime) -> None:
    from utils.i18n import text as i18n_text

    outbound = MessageLog.get_pymongo_collection()
    window = {"direction": "outbound", "created_at": {"$gte": since}}
    prompt = i18n_text("messages.purchase_prompt", locale="fa")
    error = i18n_text("messages.purchase_error", locale="fa")
    facts.purchase_links = await outbound.count_documents({**window, "content": prompt})
    facts.purchase_errors = await outbound.count_documents({**window, "content": error})


async def _add_waiting_cases(facts: needs_report.Facts) -> None:
    from apps.bots.common.models import FeedbackCase
    from apps.bots.common.support import waiting_cases

    now = time.time()
    async for case in FeedbackCase.get_pymongo_collection().find(waiting_cases()):
        facts.support_waiting.append({
            "number": case.get("number"),
            "waiting_seconds": now - float(case["waiting_since"]),
        })


async def _add_outcomes(facts: needs_report.Facts, since: datetime) -> None:
    from apps.ai.friction import signal_labels
    from apps.bots.common.models import FrictionFinding

    rows = await FrictionFinding.find({"ended_at": {"$gte": since}}).to_list()
    facts.outcomes.update(row.outcome for row in rows)
    rank = {"not_served": 0, "partly": 1}
    for row in sorted(
        (r for r in rows if r.outcome in rank),
        key=lambda r: rank[r.outcome],
    ):
        request = await MessageLog.find_one({
            "direction": "inbound",
            "platform": row.platform,
            "chat_id": row.chat_id,
            "message_id": row.message_id,
        })
        who = request and (
            f"@{request.username}" if request.username else request.first_name
        )
        why = row.reason or signal_labels(row) or "بی‌توضیح"
        facts.friction.append((who or row.chat_id, why))


async def _add_user_counts(facts: needs_report.Facts, since: datetime) -> None:
    from apps.bots.common.models import BotUser

    facts.new_users = await BotUser.find({"created_at": {"$gte": since}}).count()
    facts.total_users = (await _cumulative_stats())["users"]


async def _report_facts(
    since: datetime,
    hours: int,
    buckets: dict[str, list[dict[str, Any]]],
    active_users: int,
) -> needs_report.Facts:
    """Gather what the daily report says; a failing source only drops its lines."""
    requests = [item for name in _CONTENT_BUCKETS for item in buckets.get(name, ())]
    facts = needs_report.Facts(
        hours=hours,
        requests=requests,
        feedback=buckets["feedback"],
        active_users=active_users,
        admin_chats=_admin_chats(),
    )
    for name, gather in (
        ("users", _add_user_counts(facts, since)),
        ("tasks", _add_task_counts(facts, since)),
        ("purchases", _add_purchase_counts(facts, since)),
        ("support", _add_waiting_cases(facts)),
        ("outcomes", _add_outcomes(facts, since)),
    ):
        try:
            await gather
        except Exception:
            logger.warning("needs report: %s failed", name, exc_info=True)
    for item in requests:
        if needs_report.problem_of(item) is None:
            continue
        try:
            if code := await _trace_code(item):
                facts.trace_codes[needs_report.request_key(item)] = code
        except Exception:
            logger.debug("needs report: trace code failed", exc_info=True)
    return facts


REPORT_MAX_HOURS = 168


async def report_now(hours: int | None = None) -> str:
    """
    The daily report's text for the last ``hours`` (default: its own window).

    For the admin ``/report`` command: read-only, so unmet requests are not
    forwarded again (the periodic loop already does that).
    """
    lookback = max(1, min(int(hours or _lookback_hours()), REPORT_MAX_HOURS))
    since = datetime.now(UTC) - timedelta(hours=lookback)
    buckets = await _classify_window(since)
    active = len(set(buckets.get("inbound_chats", [])))
    facts = await _report_facts(since, lookback, buckets, active)
    return needs_report.compose(facts)


async def run_needs_digest_once(*, send_report: bool = True) -> dict[str, int]:
    """
    Classify the window, forward unmet items, and maybe send the report.

    The loop asks for the report once a day; unmet items are forwarded on
    every tick, so a stuck user never waits for the daily report.
    """
    from apps.ai.routes import _admin_chat_id_for_platform
    from apps.bots.common.renderer_registry import get_renderer_for_platform

    lookback = _lookback_hours()
    since = datetime.now(UTC) - timedelta(hours=lookback)
    buckets = await _classify_window(since)

    inbound_chats = buckets.get("inbound_chats", [])
    spam = buckets.get("spam", [])
    counts = {
        k: len(v) for k, v in buckets.items() if k not in ("spam", "inbound_chats")
    }
    counts["spam"] = len(spam)
    counts["active_users"] = len(set(inbound_chats))
    counts["inbound_total"] = len(inbound_chats)

    admin_id = _admin_chat_id_for_platform("telegram")
    renderer = get_renderer_for_platform("telegram")
    if send_report and admin_id and renderer:
        facts = await _report_facts(since, lookback, buckets, counts["active_users"])
        try:
            await asyncio.wait_for(
                renderer.send_text(admin_id, needs_report.compose(facts)),
                timeout=10,
            )
            counts["report_sent"] = 1
        except Exception:
            logger.exception("needs digest: summary send failed")

    reason_map = {
        "unmet_stuck": "🟡 یک کاربر هنوز منتظر جواب است",
        "unmet_failed": "🔴 یک کاربر فقط پیام خطا گرفت",
        "unmet_silence": "🔴 بات به یک کاربر هیچ جوابی نداد",
    }
    for bucket_name, reason in reason_map.items():
        for item in buckets[bucket_name]:
            try:
                await _notify_unmet_item(item, reason=reason)
            except Exception:
                logger.exception(
                    "needs digest: forward failed chat=%s mid=%s",
                    item.get("chat_id"),
                    item.get("message_id"),
                )

    logger.info("needs digest complete %s", counts)
    return counts


async def run_needs_assurance_loop() -> None:
    """Run the periodic assurance digest until cancelled."""
    interval = _digest_seconds()
    logger.info(
        "User-needs assurance started (digest every %ss, lookback %sh)",
        interval,
        _lookback_hours(),
    )
    # Wait for renderers to register. No report at boot: three deploys in a
    # morning used to mean three identical reports.
    await asyncio.sleep(45)
    last_forward = 0.0
    while True:
        with work_scope("job.needs_digest"):
            try:
                report = await _report_due()
                # Unmet forwards keep their own cadence; the report hour is
                # checked every REPORT_CHECK_SECONDS so it is not hours late.
                if report or time.monotonic() - last_forward >= interval:
                    await run_needs_digest_once(send_report=report)
                    last_forward = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("needs assurance tick failed")
        await asyncio.sleep(min(interval, REPORT_CHECK_SECONDS))


def _report_hour() -> int:
    """Tehran hour of the daily report (NEEDS_REPORT_HOUR, default 9)."""
    try:
        return min(23, max(0, int(os.getenv("NEEDS_REPORT_HOUR", "9"))))
    except ValueError:
        return 9


async def _report_due(now: datetime | None = None) -> bool:
    """Return True once per Tehran day, on the first tick after the report hour."""
    from apps.ai.needs_report import TEHRAN

    local = (now or datetime.now(UTC)).astimezone(TEHRAN)
    if local.hour < _report_hour():
        return False
    return await _claim(f"daily_report:{local.date().isoformat()}", 2 * 86400)


def start_needs_assurance() -> asyncio.Task[None]:
    """Start the periodic user-needs digest as a tracked background task."""
    return background.track(
        asyncio.create_task(run_needs_assurance_loop(), name="user-needs-assurance")
    )
