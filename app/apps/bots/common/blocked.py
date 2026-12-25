"""
A user who blocked the bot: what happened to their request, and what is next.

Before (2026-11-06): a user blocked the bot while two PDFs were being read.
Every send failed, every retry opened a new support case (six for one user),
the admin got a notice for each, and the finished results stayed charged
although they never arrived.

Now (owner decision, 2026-11-07):
- The delivery row gets the state ``unreachable``: no more retries and no new
  case. The user's open cases close as ``unreachable``, never "resolved".
- The user record keeps ``blocked_at``: when the bot learned it.
- A finished result that did not arrive is refunded through ai-toolkit
  (``refund_state``: pending, then refunded; the recovery loop retries).
  ai-toolkit answers 200 only when the coins are back. 503 (pending) is
  retried; 409 ``needs_review`` stops the retries, is kept as
  ``refund_state="needs_review"`` and the admin is told it is NOT refunded.
- The admin gets one message per block: what did not arrive, and the refund.
- When the user writes to the bot again, their ready results are sent (free,
  they were refunded) and the admin is told.

Error notices of failed tasks are not resent: the task itself was already
refunded by ai-toolkit, and an old error message helps nobody.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from decimal import Decimal

from pymongo.asynchronous.collection import AsyncCollection

from apps.bots.common.models import BotUser
from server.config import Settings
from utils.clients.toolkit import toolkit_client

logger = logging.getLogger(__name__)

STATE = "unreachable"
REFUND_PENDING = "pending"
REFUNDED = "refunded"
NEEDS_REVIEW = "needs_review"
NOT_CHARGED = "not_charged"
# A returning user's results get this long to arrive before they escalate.
RESEND_WINDOW = 3600
# A review notice claimed this long ago and never finished is claimed again
# (the process died between the claim and the send).
REVIEW_CLAIM_LEASE = 300
# A send is cut before its claim can expire, so a live sender is always the owner.
REVIEW_SEND_TIMEOUT = 60.0
# Admin notices tried per recovery pass, and the wait after a failed one.
NOTICE_BATCH = 20
NOTICE_BACKOFF_BASE = 30.0
NOTICE_BACKOFF_MAX = 3600.0
_REVIEW_TEXT = "هزینه‌اش هنوز برنگشته و برگشتش به بررسی دستی نیاز دارد."


def _chat_values(chat_id: object) -> list[object]:
    """Chat ids are stored as text in some rows and as numbers in others."""
    chat = str(chat_id)
    values: list[object] = [chat]
    if chat.lstrip("-").isdecimal():
        values.append(int(chat))
    return values


def _user_filter(platform: str, user_id: object) -> dict:
    user = str(user_id)
    return {
        "platform": platform,
        "$or": [{"platform_user_id": user}, {"telegram_user_id": user}],
    }


def is_result(row: dict) -> bool:
    """Tell whether the row holds a finished result, not an error notice."""
    return row.get("processing_state") == "completed" and row.get("outcome") != (
        "failed"
    )


def _ledger() -> AsyncCollection:
    from apps.ai import delivery_ledger

    return delivery_ledger.collection()


async def mark_user_blocked(platform: str, user_id: object) -> bool:
    """Record when the user blocked the bot; True only the first time."""
    if not user_id:
        return False
    result = await BotUser.get_pymongo_collection().update_many(
        {**_user_filter(platform, user_id), "blocked_at": {"$exists": False}},
        {"$set": {"blocked_at": time.time()}},
    )
    return result.modified_count > 0


def _outcome(response: object) -> str | None:
    """Return the ``outcome`` field of an ai-toolkit refund answer, if any."""
    try:
        body = response.json()  # type: ignore[attr-defined]
    except ValueError:
        return None
    return body.get("outcome") if isinstance(body, dict) else None


def _amount(value: object) -> str | None:
    """Return a coin amount as plain text; None when it is not a positive number."""
    try:
        number = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    if not number.is_finite() or number <= 0:
        return None
    return format(number.normalize(), "f")


def _review_amounts(row: dict) -> dict[str, str]:
    """Return the non-zero coin parts a refund row knows (returned/manual/unusable)."""
    parts = {
        name: _amount(row.get(f"refund_{name}_amount"))
        for name in ("returned", "manual", "unusable")
    }
    return {name: value for name, value in parts.items() if value}


def _review_text(row: dict) -> str:
    """Say what is true: which coins came back, are owed, or cannot be spent."""
    amounts = _review_amounts(row)
    if not amounts:
        return _REVIEW_TEXT
    phrases = {
        "returned": "{} سکه برگشت داده شد",
        "manual": "{} سکه به بررسی دستی نیاز دارد",
        "unusable": "{} سکه فقط روی بستهٔ منقضی نوشته شد و قابل خرج نیست",
    }
    parts = [phrases[name].format(value) for name, value in amounts.items()]
    return "هزینه‌اش کامل برنگشته: " + "، ".join(parts) + "."


async def _refund_row(task_uid: str) -> dict:
    row = await _ledger().find_one(
        {"task_uid": task_uid},
        {
            "refund_state": 1,
            "refund_returned_amount": 1,
            "refund_manual_amount": 1,
            "refund_unusable_amount": 1,
        },
    )
    return row or {}


async def _refund_state(task_uid: str) -> str | None:
    row = await _ledger().find_one({"task_uid": task_uid}, {"refund_state": 1})
    return (row or {}).get("refund_state")


async def request_refund(task_uid: str) -> bool:
    """
    Ask ai-toolkit to refund an undelivered result. Never raises.

    True when the matter is settled (refunded, or there was no charge);
    False leaves ``refund_state`` pending for the recovery loop, or sets
    ``needs_review`` when ai-toolkit says a person must look (no more retries).
    """
    if not Settings.mirza_events_api_key:
        logger.warning("blocked_user_refund_skipped task=%s (no events key)", task_uid)
        return False
    try:
        async with toolkit_client(request_timeout=15.0) as client:
            response = await client.post(
                f"/billing/tasks/{task_uid}/refund",
                json={"reason": "undelivered"},
                headers={"X-Mirza-Events-Key": str(Settings.mirza_events_api_key)},
            )
        # A plain 404 (no such route) means ai-toolkit is older: try later.
        if response.status_code == 404 and "task not found" in response.text:
            state, refunded = NOT_CHARGED, 0
        elif response.status_code == 409 and _outcome(response) == NEEDS_REVIEW:
            body = response.json() if response.content else {}
            amounts = {
                f"refund_{kind}_amount": _amount(body.get(f"{kind}_amount"))
                for kind in ("returned", "manual", "unusable")
            }
            await _ledger().update_one(
                {"task_uid": task_uid},
                {
                    "$set": {
                        "refund_state": NEEDS_REVIEW,
                        **{k: v for k, v in amounts.items() if v},
                    }
                },
            )
            logger.warning("blocked_user_refund_needs_review task=%s", task_uid)
            return False
        else:
            response.raise_for_status()  # 503 pending: retried later
            if _outcome(response) != REFUNDED:
                # An older ai-toolkit answers 200 {"refunded": 0} for a refund that
                # is pending or in conflict: only an explicit "refunded" counts.
                return False
            state, refunded = REFUNDED, int(response.json().get("refunded") or 0)
    except Exception as exc:
        logger.warning(
            "blocked_user_refund_failed task=%s (%s); retried later",
            task_uid,
            type(exc).__name__,
        )
        return False
    await _ledger().update_one(
        {"task_uid": task_uid},
        {"$set": {"refund_state": state, "refunded_at": time.time()}},
    )
    logger.warning(
        "blocked_user_refunded task=%s charges=%d state=%s", task_uid, refunded, state
    )
    return True


async def on_unreachable(row: dict) -> None:
    """Settle a row whose user blocked the bot while it was being sent."""
    from apps.bots.common import feedback_cases

    meta = row.get("meta_data") or {}
    platform = str(meta.get("platform") or "telegram")
    chat = meta.get("chat_id")
    first_time = await mark_user_blocked(platform, meta.get("platform_user_id") or chat)
    if chat:
        await feedback_cases.mark_unreachable(chat)
    refunded = False
    if is_result(row):
        await _ledger().update_one(
            {"task_uid": row["task_uid"], "refund_state": None},
            {"$set": {"refund_state": REFUND_PENDING}},
        )
        refunded = await request_refund(row["task_uid"])
    refund_row = await _refund_row(row["task_uid"]) if is_result(row) else {}
    review = not refunded and refund_row.get("refund_state") == NEEDS_REVIEW
    if first_time or review:
        if is_result(row):
            outcome = "نتیجهٔ آماده‌اش به او نرسید و " + (
                "هزینه‌اش برگشت داده شد."
                if refunded
                else _review_text(refund_row)
                if review
                else "برگشت هزینه‌اش در صف است."
            )
        else:
            outcome = "پیام خطای درخواستش هم به او نرسید."
        body = (
            f"کاربر {chat} ربات را بلاک کرده است. {outcome}\n"
            "پرونده‌هایش با وضعیت «کاربر در دسترس نیست» بسته شد. "
            "اگر دوباره پیام بدهد، نتیجهٔ آماده خودکار برایش فرستاده می‌شود."
            f"\ntask: {row['task_uid']}"
        )
        if review:
            # Claimed and recorded, so a failed send or a restart is retried.
            await _notify_review(row["task_uid"], body)
        else:
            await _tell_admin(platform, meta.get("bot_name"), body)


async def on_return(platform: str, chat_id: object, user_id: object = None) -> int:
    """
    Send a returning user their ready results. Never raises.

    Returns how many results were queued again. Cheap when nothing waits:
    one indexed read of the ledger and one of blocked users.
    """
    try:
        return await _on_return(platform, chat_id, user_id or chat_id)
    except Exception:
        logger.exception("blocked_user_return_failed chat=%s", chat_id)
        return 0


async def _on_return(platform: str, chat_id: object, user_id: object) -> int:
    now = time.time()
    users = await BotUser.get_pymongo_collection().update_many(
        {**_user_filter(platform, user_id), "blocked_at": {"$gt": 0}},
        {"$unset": {"blocked_at": ""}, "$set": {"returned_at": now}},
    )
    rows = (
        await _ledger()
        .find({
            "delivery_state": STATE,
            "meta_data.chat_id": {"$in": _chat_values(chat_id)},
            "meta_data.platform": {"$in": [platform, None]},
            "user_returned_at": None,
        })
        .to_list(length=50)
    )
    if not rows and not users.modified_count:
        return 0
    resent = 0
    bot_name = None
    refund_rows: list[dict] = []
    for row in rows:
        bot_name = bot_name or (row.get("meta_data") or {}).get("bot_name")
        update: dict = {"user_returned_at": now}
        if is_result(row):
            update |= {
                "delivery_state": "retry",
                "retry_at": now,
                "retry_deadline": now + RESEND_WINDOW,
                "attempts": 0,
                "recipient_unreachable": False,
                "lease": None,
            }
        result = await _ledger().update_one(
            {"task_uid": row["task_uid"], "delivery_state": STATE}, {"$set": update}
        )
        if result.modified_count and is_result(row):
            resent += 1
            refund_rows.append(row)
    logger.warning("blocked_user_returned chat=%s resent=%d", chat_id, resent)
    if resent:
        await _tell_admin(
            platform,
            bot_name,
            f"کاربر {chat_id} که ربات را بلاک کرده بود برگشت. "
            f"{resent} نتیجهٔ آماده دوباره برایش فرستاده می‌شود. "
            + _return_refund_text(refund_rows),
        )
    return resent


def _return_refund_text(rows: list[dict]) -> str:
    """Say what is true about the cost of the results sent again."""
    settled = {REFUNDED, NOT_CHARGED}
    done = sum(row.get("refund_state") in settled for row in rows)
    reviews = [row for row in rows if row.get("refund_state") == NEEDS_REVIEW]
    waiting = len(rows) - done - len(reviews)
    parts = []
    if done:
        parts.append(f"هزینهٔ {done} مورد قبلاً برگشت داده شده بود (ارسال رایگان است)")
    if waiting:
        parts.append(f"برگشت هزینهٔ {waiting} مورد هنوز در حال انجام است")
    if reviews:
        parts.append(
            f"هزینهٔ {len(reviews)} مورد برنگشته و به بررسی دستی نیاز دارد"
            + "".join(
                f" ({_review_text(row)})" for row in reviews if _review_amounts(row)
            )
        )
    return "؛ ".join(parts) + "."


async def retry_refunds_once(limit: int = 50) -> int:
    """
    Retry refunds that are not settled, then tell the admin about stuck ones.

    Money first: pending refunds are asked in turn (the one asked longest ago
    first), whatever the delivery state is (a returning user changes it to
    "retry"). Admin notices have their own small budget and back off when they
    fail, so a messenger outage cannot hold back a refund.
    """
    now = time.time()
    rows = (
        await _ledger()
        .find({"refund_state": REFUND_PENDING}, {"task_uid": 1})
        .sort("last_refund_try_at", 1)
        .limit(limit)
        .to_list(None)
    )
    done = 0
    for row in rows:
        await _ledger().update_one(
            {"task_uid": row["task_uid"]}, {"$set": {"last_refund_try_at": now}}
        )
        if await request_refund(row["task_uid"]):
            done += 1
    notices = (
        await _ledger()
        .find(
            {
                "refund_state": NEEDS_REVIEW,
                "review_notified_at": None,
                "$and": [
                    {
                        "$or": [
                            {"next_notice_at": None},
                            {"next_notice_at": {"$lte": now}},
                        ]
                    },
                    {
                        "$or": [
                            {"review_claim_at": None},
                            {"review_claim_at": {"$lt": now - REVIEW_CLAIM_LEASE}},
                        ]
                    },
                ],
            },
            {"task_uid": 1},
        )
        .sort("next_notice_at", 1)
        .limit(NOTICE_BATCH)
        .to_list(None)
    )
    for row in notices:
        await _notify_review(row["task_uid"])
    return done


async def _notify_review(task_uid: str, body: str | None = None) -> None:
    """
    Tell the admin, once, that a refund is stuck and is NOT done.

    The notice is claimed atomically with an owner token before it is sent, so
    two overlapping passes send one message, and only the owner can finish or
    release the claim (a sender whose claim expired cannot clear a newer one).
    The send is cut after ``REVIEW_SEND_TIMEOUT``, shorter than the claim
    lease. It is recorded as told only after a successful send; a failure
    releases the claim and waits (exponential backoff) before the next try. A
    claim never finished expires after ``REVIEW_CLAIM_LEASE`` seconds. Admin
    notices are at-least-once: a crash after the messenger accepted the message
    and before the record is written sends it again.
    """
    now = time.time()
    owner = uuid.uuid4().hex
    claimed = await _ledger().find_one_and_update(
        {
            "task_uid": task_uid,
            "refund_state": NEEDS_REVIEW,
            "review_notified_at": None,
            "$and": [
                {
                    "$or": [
                        {"review_claim_at": None},
                        {"review_claim_at": {"$lt": now - REVIEW_CLAIM_LEASE}},
                    ]
                },
                # The backoff of a failed notice binds every caller, not only the sweep.
                {"$or": [{"next_notice_at": None}, {"next_notice_at": {"$lte": now}}]},
            ],
        },
        {"$set": {"review_claim_owner": owner, "review_claim_at": now}},
    )
    if claimed is None:
        return
    meta = claimed.get("meta_data") or {}
    sent = cancelled = False
    try:
        sent = bool(
            await asyncio.wait_for(
                _tell_admin(
                    str(meta.get("platform") or "telegram"),
                    meta.get("bot_name"),
                    body
                    or "برگشت هزینهٔ یک نتیجهٔ نرسیده انجام نشد. "
                    f"{_review_text(claimed)}\ntask: {task_uid}",
                ),
                REVIEW_SEND_TIMEOUT,
            )
        )
    except asyncio.CancelledError:
        cancelled = True  # a shutdown is not a failure: no backoff
        raise
    except Exception:
        logger.warning(
            "blocked_user_review_notice_failed task=%s", task_uid, exc_info=True
        )
    finally:
        failures = int(claimed.get("notice_failures") or 0) + (
            0 if sent or cancelled else 1
        )
        done = {"review_claim_owner": "", "review_claim_at": ""}
        update: dict = (
            {"$set": {"review_notified_at": time.time()}, "$unset": done}
            if sent
            else {"$unset": done}
            if cancelled
            else {
                "$set": {
                    "notice_failures": failures,
                    "next_notice_at": time.time()
                    + min(
                        NOTICE_BACKOFF_BASE * 2 ** min(failures, 10), NOTICE_BACKOFF_MAX
                    ),
                },
                "$unset": done,
            }
        )
        # Only the owner may finish or release; shielded so a cancelled task
        # still does it.
        await asyncio.shield(
            _ledger().update_one(
                {"task_uid": task_uid, "review_claim_owner": owner}, update
            )
        )


async def _tell_admin(platform: str, bot_name: object, body: str) -> bool:
    """
    Send one plain message to the admin chat of this platform. Never raises.

    Returns True when the message was sent, or when no admin chat is set up
    (nobody to retry for). Returns False when an admin chat is set up but the
    message was not sent: a failed send, or no messenger registered yet.
    """
    from apps.ai.routes import _admin_chat_id_for_platform
    from apps.bots.common.renderer_registry import (
        get_renderer,
        get_renderer_for_platform,
    )

    try:
        admin_id = _admin_chat_id_for_platform(platform)
        if not admin_id:
            logger.warning("blocked_user_admin_notice_skipped (no admin chat)")
            return True
        renderer = (get_renderer(str(bot_name)) if bot_name else None) or (
            get_renderer_for_platform(platform)
        )
        if renderer is None:
            logger.warning("blocked_user_admin_notice_failed (no messenger registered)")
            return False
        await renderer.send_text(admin_id, body)
    except Exception:
        logger.warning("blocked_user_admin_notice_failed", exc_info=True)
        return False
    return True
