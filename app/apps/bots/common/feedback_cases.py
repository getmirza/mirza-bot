"""Persistent support cases and evidence-gated automatic resolution."""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common import owner_text
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import BotRuntimeContext, EventRenderer
from apps.bots.common.models import FeedbackCase
from utils.tracing import get_trace_id, sanitize_trace_id

logger = logging.getLogger(__name__)
LABELS = {
    "registered": "ثبت‌شده",
    "investigating": "در بررسی",
    "needs_evidence": "نیازمند شواهد",
    "escalated": "ارجاع‌شده",
    "answered": "پاسخ داده‌شده",
    "resolved": "حل‌شده",
    "unreachable": "کاربر در دسترس نیست",
    "failed": "ناموفق (بسته‌شده)",
}


_CASE_FA = {
    "technical": (
        "🔴 نتیجه‌ی درخواست یک کاربر به دستش نرسید و بات دیگر تلاش نمی‌کند."
        "\nلازم است: به کاربر جواب بده یا درخواست را دوباره اجرا کن."
    ),
    "delivery_uncertain": (
        "🟡 معلوم نیست درخواست یک کاربر انجام شده و جوابش رسیده باشد."
        "\nلازم است: جزئیات را ببین؛ اگر جواب نگرفته، دوباره اجرا کن."
    ),
}


def collection() -> AsyncCollection:
    """Return the private support collection."""
    return FeedbackCase.get_pymongo_collection()


async def get(case_id: str) -> dict | None:
    """Read a case for trusted operational callers."""
    return await collection().find_one({"case_id": case_id})


async def register(
    *,
    platform: str,
    bot_name: str,
    chat_id: str,
    message_id: str,
    user_id: str,
    platform_user_id: str,
    task_uid: str | None = None,
    kind: str = "unclassified",
    trace_id: str | None = None,
) -> dict:
    """Persist one case per source message; never copy private content."""
    key = hashlib.sha256(
        f"{platform}:{bot_name}:{chat_id}:{message_id}:{task_uid or ''}".encode()
    ).hexdigest()
    with suppress(DuplicateKeyError):
        await FeedbackCase(
            case_id=uuid4().hex[:20],
            source_key=key,
            platform=platform,
            bot_name=bot_name,
            chat_id=chat_id,
            message_id=message_id,
            user_id=user_id,
            platform_user_id=platform_user_id,
            task_uid=task_uid,
            trace_id=sanitize_trace_id(trace_id) or get_trace_id(),
            kind=kind,
        ).insert()
    return await collection().find_one({"source_key": key})


async def owned(
    case_id: str, platform: str, platform_user_id: str, chat_id: str
) -> dict | None:
    """Authorize the original reporter and chat before showing case state."""
    return await collection().find_one({
        "case_id": case_id,
        "platform": platform,
        "platform_user_id": platform_user_id,
        "chat_id": chat_id,
    })


async def for_task(
    row: dict, *, kind: str = "technical", unless_told: bool = False
) -> dict:
    """
    Turn an operational failure into a traceable, deduplicated case.

    ``unless_told``: stay quiet when an alert about this request already
    reached the owner.
    """
    meta = row.get("meta_data") or {}
    case = await register(
        platform=str(meta.get("platform") or "telegram"),
        bot_name=str(meta.get("bot_name") or ""),
        chat_id=str(meta.get("chat_id") or ""),
        message_id=str(meta.get("reply_to_message_id") or meta.get("message_id") or ""),
        user_id=str(row.get("user_id") or meta.get("user_id") or ""),
        platform_user_id=str(meta.get("platform_user_id") or ""),
        task_uid=row["task_uid"],
        kind=kind,
        trace_id=meta.get("trace_id"),
    )
    await collection().update_one(
        {"case_id": case["case_id"], "status": "registered"},
        {"$set": {"status": "escalated"}},
    )
    from apps.bots.common.admin_notify import was_told

    told = unless_told and await was_told(
        case["platform"], case["chat_id"], case["message_id"]
    )
    if not case.get("admin_notified") and not told:
        from apps.ai.recovery import failure_ref
        from apps.ai.routes import _admin_chat_id_for_platform
        from apps.bots.common.admin_notify import notify_admin_with_user_message
        from apps.bots.common.renderer_registry import get_renderer

        renderer = get_renderer(case["bot_name"])
        admin_id = _admin_chat_id_for_platform(case["platform"])
        if renderer and admin_id:
            success = await notify_admin_with_user_message(
                renderer,
                admin_id=admin_id,
                user_chat_id=case["chat_id"],
                user_message_id=case["message_id"],
                platform=case["platform"],
                context_text=(
                    f"{_CASE_FA.get(kind, _CASE_FA['technical'])}\n"
                    + owner_text.user_line(
                        case["platform"],
                        username=meta.get("username"),
                        chat_id=case["chat_id"],
                    )
                    + f"\nکد پیگیری: {case['case_id']}"
                    + f"\nجزئیات: /trace_{failure_ref({**meta, 'task_uid': row['task_uid']})}"
                ),
            )
            await collection().update_one(
                {"case_id": case["case_id"]},
                {"$set": {"admin_notified": bool(success)}},
            )
    return case


def valid_evidence(case: dict, evidence: dict) -> bool:
    """Require a failed-before/passed-after replay of the exact same scenario."""
    return bool(
        case.get("kind") == "technical"
        and evidence.get("before_failed") is True
        and evidence.get("after_passed") is True
        and evidence.get("deployed") is True
        and evidence.get("release")
        and evidence.get("before_ref")
        and evidence.get("after_ref")
        and evidence.get("before_scenario")
        and evidence.get("before_scenario") == evidence.get("after_scenario")
    )


async def resolve(
    case_id: str, evidence: dict, notify: Callable[[], Awaitable[object]]
) -> bool:
    """
    Resolve a verified technical case only after its user notice is accepted.

    Trusted replay tooling supplies evidence, never user callbacks. The worker
    additionally matches the release against the running service.
    """
    case = await get(case_id)
    if not case or not valid_evidence(case, evidence):
        return False
    claimed = await collection().find_one_and_update(
        {
            "case_id": case_id,
            "status": {"$ne": "resolved"},
            "resolution_claimed": False,
        },
        {
            "$set": {
                "resolution_claimed": True,
                "status": "investigating",
                "evidence": evidence,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        return False
    try:
        message_id = await notify()
    except Exception:
        # Could have reached the messenger: do not send a duplicate on retry.
        await collection().update_one(
            {"case_id": case_id}, {"$set": {"status": "escalated"}}
        )
        logger.exception("feedback_resolution_notice_uncertain case=%s", case_id)
        return False
    if message_id is None:
        await collection().update_one(
            {"case_id": case_id},
            {"$set": {"resolution_claimed": False, "status": "needs_evidence"}},
        )
        return False
    await collection().update_one(
        {"case_id": case_id},
        {
            "$set": {"status": "resolved", "notice_message_id": str(message_id)},
        },
    )
    return True


async def resolve_ready_once() -> None:
    """Consume operator-verified replay evidence for the running release only."""
    from apps.bots.common.renderer_registry import get_renderer
    from utils.version import app_version

    rows = (
        await collection()
        .find({
            "status": {"$ne": "resolved"},
            "evidence.release": app_version(),
            "resolution_claimed": False,
        })
        .to_list(length=100)
    )
    for case in rows:
        renderer = get_renderer(case["bot_name"])
        if not renderer:
            continue

        async def notify(row: dict = case, target: EventRenderer = renderer) -> object:
            sent = await target.send_text(
                row["chat_id"],
                f"گزارش {row['case_id']} بررسی شد. "
                "بازآزمایی همان مشکل روی نسخهٔ جدید موفق بود.",
                reply_to=row["message_id"],
            )
            return getattr(sent, "id", None) or getattr(sent, "message_id", None)

        await resolve(case["case_id"], case["evidence"], notify)


# Kinds the bot opens by itself for a failed or unconfirmed task. Cases a user
# opens by writing to support ("user_support", "unclassified") are never
# closed automatically.
AUTO_KINDS = ("technical", "delivery_uncertain")
# Statuses that need no more work from the owner.
CLOSED = ("resolved", "unreachable", "failed")
# A task in one of these states may still reach the user; its case waits for
# the task's own outcome instead of closing on an unrelated newer result.
_TASK_IN_RECOVERY = ("pending", "sending", "retry", "uncertain")


async def unresolved_failure_count() -> int:
    """
    Distinct requests whose user still has no result.

    Unlike a "new escalation" rate, this stays above zero until the user got
    the result (or an admin closed the case), so a failure that was never
    fixed cannot disappear from monitoring on its own. One request is counted
    once however many retries and re-runs opened cases for it, and a user who
    blocked the bot (``unreachable``) is no longer counted: nothing can be
    delivered, and the case keeps that honest status instead of "resolved".
    """
    rows = await collection().find(
        {"kind": {"$in": list(AUTO_KINDS)}, "status": {"$nin": list(CLOSED)}},
        {"platform": 1, "bot_name": 1, "chat_id": 1, "message_id": 1, "case_id": 1},
    ).to_list(length=None)
    return len({
        (r.get("platform"), r.get("bot_name"), r.get("chat_id"), r.get("message_id"))
        if r.get("message_id")
        else r["case_id"]
        for r in rows
    })


async def open_automatic(limit: int = 20) -> list[dict]:
    """
    Open automatic cases, one per request: exactly what the alert counts.

    ``/cases`` lists only user support threads, so this is the admin's view of
    ``MirzaUserWithoutResult``. Oldest first, at most ``limit`` rows.
    """
    rows = await collection().find(
        {"kind": {"$in": list(AUTO_KINDS)}, "status": {"$nin": list(CLOSED)}}
    ).sort("_id", 1).to_list(length=None)
    seen: set = set()
    unique: list[dict] = []
    for r in rows:
        key = (
            (r.get("platform"), r.get("bot_name"), r.get("chat_id"), r.get("message_id"))
            if r.get("message_id")
            else r["case_id"]
        )
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return unique[:limit]


async def mark_failed(ref: str) -> int:
    """
    An admin gives up on a request: close its open automatic cases as ``failed``.

    *ref* is the code ``/failures`` prints. The user is not told anything; the
    alert stops counting the request, and the case keeps the honest status
    "failed" instead of "resolved". Returns how many cases were closed.
    """
    from apps.ai.recovery import failure_ref

    wanted = ref.strip().lower()
    rows = await collection().find(
        {"kind": {"$in": list(AUTO_KINDS)}, "status": {"$nin": list(CLOSED)}}
    ).to_list(length=None)
    matched = [
        r for r in rows
        if failure_ref({"trace_id": r.get("trace_id"), "task_uid": r.get("task_uid")}).lower()
        == wanted
    ]
    if not matched:
        return 0
    ids = [r["case_id"] for r in matched]
    result = await collection().update_many(
        {"case_id": {"$in": ids}, "status": {"$nin": list(CLOSED)}},
        {"$set": {"status": "failed", "failed_at": time.time(), "closed_at": time.time()}},
    )
    logger.warning("feedback_cases_failed ref=%s cases=%d", wanted, result.modified_count)
    return result.modified_count


async def mark_unreachable(chat_id: object) -> int:
    """
    The user blocked the bot: close their open automatic cases honestly.

    The status is ``unreachable``, never ``resolved`` -- the user did not get
    the result. If they get one later, the usual evidence rules still apply.
    """
    chat = str(chat_id)
    result = await collection().update_many(
        {
            "kind": {"$in": list(AUTO_KINDS)},
            "status": {"$nin": list(CLOSED)},
            "chat_id": {"$in": [chat, _as_int(chat)]},
        },
        {"$set": {"status": "unreachable", "unreachable_at": time.time()}},
    )
    if result.modified_count:
        logger.warning(
            "feedback_cases_unreachable chat=%s cases=%d", chat, result.modified_count
        )
    return result.modified_count


def _result_reached_user(task: dict) -> bool:
    """
    True only when the user received the actual result.

    An error notice that reached the user is also ``delivered``, but it is not
    a result. Two independent marks tell them apart (``outcome == "failed"``
    and ``processing_state == "error"``); either one rules the task out.
    """
    return (
        task.get("delivery_state") == "delivered"
        and task.get("outcome") != "failed"
        and task.get("processing_state") != "error"
    )


async def _recovery_evidence(case: dict) -> tuple[str, str] | None:
    """Return (reason, task_uid) when the user has since received a result."""
    from apps.bots.common.models import TaskDelivery

    tasks = TaskDelivery.get_pymongo_collection()
    task_uid = case.get("task_uid") or ""
    task = await tasks.find_one({"task_uid": task_uid}) if task_uid else None
    if task and _result_reached_user(task):
        return "task_delivered", task_uid
    if task and task.get("delivery_state") in _TASK_IN_RECOVERY:
        return None
    since = float(task.get("submitted_at") or 0) if task else 0.0
    if not since:
        created = case.get("created_at")
        if hasattr(created, "timestamp"):
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            since = created.timestamp()
    if not since:
        return None
    user_id = str(case.get("user_id") or "")
    if user_id:
        owner: dict = {"user_id": user_id}
    elif case.get("chat_id") and case.get("bot_name"):
        owner = {
            "meta_data.chat_id": {"$in": [case["chat_id"], _as_int(case["chat_id"])]},
            "meta_data.bot_name": case["bot_name"],
        }
    else:
        return None
    later = await tasks.find_one(
        {
            **owner,
            "task_uid": {"$ne": task_uid},
            "delivery_state": "delivered",
            "outcome": {"$ne": "failed"},
            "processing_state": {"$ne": "error"},
            "submitted_at": {"$gt": since},
        },
        sort=[("submitted_at", 1)],
    )
    if later:
        return "later_result_delivered", str(later["task_uid"])
    return None


def _as_int(value: str) -> int | str:
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


async def resolve_recovered_once(limit: int = 200) -> int:
    """
    Close bot-opened technical cases once the user actually got a result.

    Either the same task was delivered later, or the same user received a
    successful result for a newer request after the failure. No message is
    sent to the user; the case records why it closed. Cases a user wrote to
    support about are left for the owner.
    """
    rows = (
        await collection()
        .find({
            "kind": {"$in": list(AUTO_KINDS)},
            "status": {"$nin": list(CLOSED)},
            "task_uid": {"$ne": None},
            "resolution_claimed": {"$ne": True},
        })
        .to_list(length=limit)
    )
    closed = 0
    for case in rows:
        evidence = await _recovery_evidence(case)
        if not evidence:
            continue
        reason, by_task = evidence
        result = await collection().update_one(
            {
                "case_id": case["case_id"],
                "kind": {"$in": list(AUTO_KINDS)},
                "status": {"$nin": list(CLOSED)},
                "resolution_claimed": {"$ne": True},
            },
            {
                "$set": {
                    "status": "resolved",
                    "resolved_reason": reason,
                    "resolved_by_task_uid": by_task,
                    "closed_at": time.time(),
                }
            },
        )
        if result.modified_count:
            closed += 1
            logger.info(
                "feedback_case_auto_resolved case=%s reason=%s task=%s",
                case["case_id"],
                reason,
                by_task,
            )
    return closed


async def handle_status_callback(event: CallbackEvent, ctx: BotRuntimeContext) -> bool:
    """Show a report only to its original reporter; no public mutation API."""
    if not event.data.startswith("feedback:"):
        return False
    sender = str(event.sender.id) if event.sender else ""
    case = await owned(
        event.data.split(":", 1)[1], event.platform, sender, str(event.chat_id)
    )
    body = (
        f"وضعیت گزارش {case['case_id']}: {LABELS[case['status']]}"
        if case
        else "گزارش در دسترس نیست یا متعلق به این حساب نیست."
    )
    await ctx.renderer.send_text(event.chat_id, body, reply_to=event.message_id)
    return True
