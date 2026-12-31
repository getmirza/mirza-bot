"""
Admin watchdog: alert when a user request stays unanswered too long.

Primary signal is Redis pending AI tasks older than the threshold (a
"processing…" ack is logged as outbound, so MessageLog silence alone
misses the Hamidi failure mode). MessageLog silence is a secondary
signal for handler crashes with no pending record.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unicodedata
from datetime import UTC
from typing import TYPE_CHECKING, Any

from apps.ai import pending_tasks, recovery
from apps.bots.common import owner_text
from apps.bots.common.text_limits import is_drawn_line
from server.config import Settings
from utils import background
from utils.i18n import text
from utils.texttools import is_phone
from utils.work_scope import work_scope

if TYPE_CHECKING:
    from apps.bots.common.models import MessageLog

from apps.bots.common.unreachable import note_send_failure  # noqa: E402

logger = logging.getLogger(__name__)
_watchdog_task: asyncio.Task[None] | None = None

WATCHDOG_INTERVAL_SECONDS = 60
# Default: 10 minutes. Override with UNANSWERED_WATCHDOG_SECONDS.
DEFAULT_THRESHOLD_SECONDS = 600
_ALERT_CLAIM_PREFIX = "admin_watchdog_alerted:"
_ALERT_CLAIM_TTL = 86400  # one alert per stuck item per day
_IMMEDIATE_COMMANDS = frozenset({
    "/start",
    "/help",
    "/account",
    "/settings",
    "/info",
    "/version",
    "/models",
})


def _threshold_seconds() -> int:
    raw = getattr(Settings, "unanswered_watchdog_seconds", None)
    if raw is None:
        import os

        return int(
            os.getenv("UNANSWERED_WATCHDOG_SECONDS", str(DEFAULT_THRESHOLD_SECONDS))
        )
    return int(raw)


def _task_state(status: object) -> str:
    """Say what the processing service answered about the task."""
    value = str(status or "").lower()
    if value in {"completed", "done"}:
        return "وضعیت: نتیجه آماده است ولی هنوز به کاربر نرسیده."
    if value in {"error", "failed"}:
        return "وضعیت: پردازش شکست خورده است."
    if not value or value == "?":
        return "وضعیت: معلوم نیست پردازش در چه مرحله‌ای است."
    return "وضعیت: پردازش هنوز تمام نشده است."


def format_stuck_admin_alert(ctx: dict[str, Any]) -> str:
    """Say who is waiting, for how long and what the owner can do."""
    waited = owner_text.duration(max(60.0, float(ctx.get("age_seconds") or 0)))
    lines = [
        f"🟡 یک کاربر {waited} است که منتظر جواب است",
        owner_text.user_line(
            ctx.get("platform"),
            username=ctx.get("username"),
            chat_id=ctx.get("chat_id"),
        ),
    ]
    preview = (ctx.get("request_preview") or "").strip()
    if preview:
        lines.append(f"درخواست: {preview[:200]}")
    if ctx.get("task_uid"):
        lines += [
            _task_state(ctx.get("toolkit_status"))
            + (" به کاربر گفته شد که طول کشیده است." if ctx.get("user_told") else ""),
            "اگر باز هم جواب نیامد، این دستور کار را از نو اجرا می‌کند:",
            f"/replay {ctx['task_uid']} force",
        ]
    elif ctx.get("reason") == "processing_without_pending_task":
        lines.append(
            "وضعیت: پردازش قطع شده و ادامه پیدا نمی‌کند"
            + (" و از کاربر عذرخواهی شد." if ctx.get("user_told") else ".")
            + " لازم است: علت پیدا شود."
        )
    else:
        lines.append("وضعیت: بات هیچ جوابی نداده است. لازم است: به کاربر جواب بده.")
    return "\n".join(lines)


async def _claim_alert(key: str) -> bool:
    """Claim an alert once for each stuck item."""
    from server.db import get_redis

    redis = get_redis()
    if redis is None:
        return True
    claimed = await redis.set(
        f"{_ALERT_CLAIM_PREFIX}{key}", "1", nx=True, ex=_ALERT_CLAIM_TTL
    )
    return bool(claimed)


async def _fetch_toolkit_status(task_type: str, task_uid: str) -> str | None:
    """Best-effort status string from toolkit; never raises."""
    try:
        from apps.ai.clients import (
            OCRClient,
            PrompticClient,
            TranscribeClient,
            WebpageClient,
            YoutubeClient,
        )

        client_map = {
            "ocr": OCRClient,
            "transcribe": TranscribeClient,
            "youtube": YoutubeClient,
            "webpage": WebpageClient,
            "promptic": PrompticClient,
        }
        client = client_map.get(task_type)
        if client is None:
            return None
        # Clients expose get_task / status helpers differently; poller uses
        # get_result only on completed. Prefer a light status if available.
        get_status = getattr(client, "get_status", None) or getattr(
            client, "get_task", None
        )
        if get_status is None:
            return None
        data = await get_status(task_uid)
        if isinstance(data, dict):
            return str(
                data.get("task_status")
                or data.get("status")
                or data.get("state")
                or "?"
            )
        return str(getattr(data, "task_status", None) or data)
    except Exception:
        logger.debug(
            "Watchdog: toolkit status fetch failed for %s", task_uid, exc_info=True
        )
        return None


async def _notify_admin(ctx: dict[str, Any]) -> None:
    from apps.ai.routes import _admin_chat_id_for_platform
    from apps.bots.common.admin_notify import notify_admin_with_user_message
    from apps.bots.common.renderer_registry import get_renderer

    platform = str(ctx.get("platform") or "telegram")
    admin_id = _admin_chat_id_for_platform(platform)
    if not admin_id:
        return
    if str(admin_id) == str(ctx.get("chat_id")):
        return

    bot_name = ctx.get("bot_name")
    renderer = get_renderer(str(bot_name)) if bot_name else None
    if renderer is None:
        from apps.bots.common.renderer_registry import get_renderer_for_platform

        renderer = get_renderer_for_platform(platform)
    if renderer is None:
        logger.warning("Watchdog: no renderer to notify admin")
        return

    await notify_admin_with_user_message(
        renderer,
        admin_id=admin_id,
        user_chat_id=ctx.get("chat_id"),
        user_message_id=ctx.get("reply_to_message_id"),
        context_text=format_stuck_admin_alert(ctx),
        platform=platform,
    )


async def _scan_pending(now: float, threshold: float) -> None:
    try:
        tasks = await pending_tasks.all_pending()
    except Exception:
        logger.exception("Watchdog: failed to list pending tasks")
        return

    from apps.ai import free_choice

    for task in tasks:
        # A question waiting for the user's tap is not a stuck request; the
        # poller closes it as a decline when it expires.
        if await free_choice.is_awaiting(task["task_uid"]):
            continue
        submitted = float(task.get("submitted_at") or 0)
        age = now - submitted
        # A task is late when it passes its own expected time with no real
        # progress, or the global ceiling, whichever comes first.
        if age < threshold and not recovery.is_overdue(task, now):
            continue
        task_uid = task["task_uid"]
        if not await _claim_alert(f"pending:{task_uid}"):
            continue

        meta = task.get("meta_data") or {}
        user_told = await recovery.apologize_for_delay(meta)
        toolkit_status = await _fetch_toolkit_status(task["task_type"], task_uid)
        preview_bits = [
            meta.get("file_name_hint"),
            meta.get("url"),
        ]
        request_preview = next((str(b) for b in preview_bits if b), "")

        reason = "pending_over_threshold"
        if toolkit_status:
            reason = f"toolkit_status={toolkit_status}"

        ctx = {
            "source": "pending",
            "age_seconds": age,
            "bot_name": meta.get("bot_name"),
            "platform": meta.get("platform") or "telegram",
            "chat_id": meta.get("chat_id"),
            "user_id": meta.get("user_id") or task.get("user_id"),
            "username": meta.get("username"),
            "request_preview": request_preview,
            "content_type": meta.get("content_type"),
            "task_uid": task_uid,
            "task_type": task.get("task_type"),
            "action_name": meta.get("action_name") or meta.get("prompt_name"),
            "toolkit_status": toolkit_status,
            "user_told": user_told,
            "reason": reason,
            "reply_to_message_id": meta.get("reply_to_message_id"),
        }
        await _notify_admin(ctx)


async def _notify_orphaned_processing(
    row: MessageLog,
    outbounds: list[MessageLog],
    now: float,
) -> None:
    """Close a processing request whose task record is gone."""
    from apps.bots.common.renderer_registry import (
        get_renderer,
        get_renderer_for_platform,
    )

    renderer = (
        get_renderer(row.bot_name)
        if row.bot_name
        else get_renderer_for_platform(row.platform)
    )
    if renderer is None:
        renderer = get_renderer_for_platform(row.platform)
    user_told = False
    if renderer is not None:
        locale = (
            "en"
            if (outbounds[-1].content or "").startswith(("Processing", "Sorry"))
            else "fa"
        )
        try:
            # The task record is gone, so the bot cannot finish it alone;
            # apologise and let the admin alert below drive the fix.
            await renderer.send_text(
                row.chat_id,
                text(
                    "messages.task_failed_apology",
                    locale=locale,
                    # No task record is left; the message id finds the request.
                    ref=f"{row.chat_id}:{row.message_id}",
                ),
                reply_to=str(row.message_id),
            )
            user_told = True
        except Exception as exc:
            await note_send_failure(
                logger,
                "Watchdog: failed to close orphaned processing request",
                exc,
                row.chat_id,
            )

    age = now - row.created_at.replace(tzinfo=UTC).timestamp()
    preview = (row.content or row.file_name or row.content_type or "")[:300]
    await _notify_admin(
        {
            "source": "message_log",
            "age_seconds": age,
            "bot_name": row.bot_name,
            "platform": row.platform or "telegram",
            "chat_id": row.chat_id,
            "user_id": row.platform_user_id,
            "username": row.username,
            "request_preview": preview,
            "content_type": row.content_type,
            "reason": "processing_without_pending_task",
            "user_told": user_told,
            "reply_to_message_id": row.message_id,
        }
    )


async def _scan_message_log_silence(
    now: float,
    threshold: float,
    lookback_seconds: float = WATCHDOG_INTERVAL_SECONDS * 3,
) -> None:
    """Recover private requests with no final reply and no matching pending."""
    try:
        from datetime import datetime

        from apps.bots.common.models import MessageLog
    except Exception:
        logger.debug("Watchdog: MessageLog unavailable", exc_info=True)
        return

    # The normal loop checks a narrow window. Startup passes a wider window to
    # recover requests that aged past the narrow window while the bot was down.
    older_than = datetime.fromtimestamp(now - threshold, tz=UTC)
    newer_than = datetime.fromtimestamp(
        now - threshold - lookback_seconds, tz=UTC
    )

    try:
        inbound = await MessageLog.find(
            {
                "direction": "inbound",
                "chat_type": {"$in": ["private", "Private", None]},
                "created_at": {"$lte": older_than, "$gte": newer_than},
            }
        ).to_list()
    except Exception:
        logger.exception("Watchdog: MessageLog query failed")
        return

    # Build set of reply targets covered by still-pending tasks
    pending_reply_ids: set[str] = set()
    try:
        for task in await pending_tasks.all_pending():
            meta = task.get("meta_data") or {}
            rid = meta.get("reply_to_message_id") or meta.get("message_id")
            if rid is not None:
                pending_reply_ids.add(str(rid))
    except Exception:
        logger.exception("Watchdog: pending task query failed; skipping recovery")
        return

    for row in inbound:
        await _handle_unanswered_row(row, now, pending_reply_ids)


async def _handle_unanswered_row(
    row: MessageLog,
    now: float,
    pending_reply_ids: set[str],
) -> None:
    """Notify about an inbound request with neither a pending task nor answer."""
    if _is_exempt_silence_row(row) or not row.message_id:
        return

    mid = str(row.message_id)
    if mid in pending_reply_ids:
        return

    # Before onboarding the bot can only ask for the phone number; a link or file
    # sent then is expected to go unanswered and is not an alert-worthy failure.
    try:
        from apps.ai.user_needs_assurance import is_pre_onboarding_request

        if await is_pre_onboarding_request(row):
            return
    except Exception:
        logger.exception("Watchdog: onboarding check failed; treating as a normal request")

    try:
        from apps.bots.common.models import MessageLog

        outbounds = await MessageLog.find(
            {
                "direction": "outbound",
                "chat_id": row.chat_id,
                "reply_to_message_id": mid,
            }
        ).to_list()
    except Exception:
        logger.exception("Watchdog: MessageLog reply query failed")
        return

    # Processing heartbeats and apologies are not the answer the user wants.
    processing_only = bool(outbounds) and all(
        (outbound.content or "").startswith(recovery.NON_FINAL_PREFIXES)
        for outbound in outbounds
    )
    has_final_reply = any(
        not (outbound.content or "").startswith(recovery.NON_FINAL_PREFIXES)
        for outbound in outbounds
    )
    if has_final_reply:
        return

    claim_kind = "orphaned_processing" if processing_only else "msg"
    claim_key = f"{claim_kind}:{row.platform}:{row.chat_id}:{mid}"
    if not await _claim_alert(claim_key):
        return

    if processing_only:
        await _notify_orphaned_processing(row, outbounds, now)
        return

    age = now - row.created_at.replace(tzinfo=UTC).timestamp()
    preview = (row.content or row.file_name or row.content_type or "")[:300]
    ctx = {
        "source": "message_log",
        "age_seconds": age,
        "bot_name": row.bot_name,
        "platform": row.platform or "telegram",
        "chat_id": row.chat_id,
        "user_id": row.platform_user_id,
        "username": row.username,
        "request_preview": preview,
        "content_type": row.content_type,
        "task_uid": None,
        "task_type": None,
        "action_name": None,
        "toolkit_status": None,
        "reason": "no_outbound_no_pending",
        "reply_to_message_id": mid,
    }
    await _notify_admin(ctx)


def _is_exempt_silence_row(row: MessageLog) -> bool:
    if row.sender_is_bot is not False:
        return True
    if (row.content_type or "").lower() == "contact":
        return True
    content = (row.content or "").strip()
    # A file captioned with a line is still a request.
    if (row.content_type or "text").lower() == "text" and is_drawn_line(content):
        return True
    ascii_digits = "".join(
        str(unicodedata.digit(char)) if char.isdigit() else char
        for char in content
    )
    if is_phone(ascii_digits):
        return True
    first_word = content.split(maxsplit=1)
    command = (
        first_word[0].split("@", maxsplit=1)[0].lower() if first_word else ""
    )
    return command in _IMMEDIATE_COMMANDS


async def run_unanswered_watchdog() -> None:
    """Forever loop: scan pending + MessageLog silence and alert admin."""
    logger.info(
        "Unanswered-request watchdog started (threshold=%ss, interval=%ss)",
        _threshold_seconds(),
        WATCHDOG_INTERVAL_SECONDS,
    )
    try:
        await _scan_message_log_silence(
            time.time(),
            float(_threshold_seconds()),
            lookback_seconds=24 * 60 * 60,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Watchdog startup recovery failed")
    while True:
        with work_scope("job.unanswered_watchdog"):
            try:
                now = time.time()
                threshold = float(_threshold_seconds())
                await _scan_pending(now, threshold)
                await _scan_message_log_silence(now, threshold)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Watchdog tick failed")
        await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)


async def start_unanswered_watchdog() -> None:
    """Register with FastAPI init_functions (same pattern as task_poller)."""
    global _watchdog_task
    _watchdog_task = background.track(
        asyncio.create_task(run_unanswered_watchdog(), name="unanswered-watchdog")
    )
    await asyncio.sleep(0)
