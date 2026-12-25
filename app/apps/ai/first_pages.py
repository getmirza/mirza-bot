"""
Ask a user whose credit covers only part of a PDF what they want.

Under the «not enough coins» message they may have the first pages now; the
whole file still runs by itself after a purchase (replay.py).
"""

from __future__ import annotations

import logging
import re

from apps.ai import delivery_ledger, request_events, task_lifecycle
from apps.bots.common import keyboards as kb
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    require_verified_callback,
    sent_message_id,
)
from apps.bots.common.pricing import COINS_PER_PAGE
from server.db import get_redis
from utils.i18n import text

logger = logging.getLogger(__name__)

PREFIX = "part:"
# Fewer pages than this are not worth a run.
MIN_PAGES = 5
_QUOTA = re.compile(r"insufficient_quota:([\d.]+):([\d.]+)")
_KEY = "task_first_pages:"
_KEY_TTL = 7 * 24 * 3600


def _pages_covered(raw_error: str, meta: dict) -> int | None:
    match = _QUOTA.search(raw_error)
    name = str(meta.get("file_name_hint") or "").lower()
    if not match or not name.endswith(".pdf") or meta.get("first_pages_of"):
        return None
    # The report holds the coins held and the coins needed; a page costs more
    # than a coin, so the coins cover fewer pages than their number.
    pages = int(float(match.group(1)) / COINS_PER_PAGE)
    needed = float(match.group(2))
    return pages if pages >= MIN_PAGES and float(match.group(1)) < needed else None


def note(raw_error: str, meta: dict, locale: str) -> str:
    """Say what the offer costs, under the «not enough coins» message."""
    pages = _pages_covered(raw_error, meta)
    if pages is None:
        return ""
    return "\n\n" + text("messages.first_pages_note", locale=locale, pages=pages)


def keyboard(
    raw_error: str, task_uid: str, meta: dict, locale: str
) -> kb.InlineKeyboard | None:
    """Return «first N pages» above the buy button, or None when it cannot help."""
    pages = _pages_covered(raw_error, meta)
    if pages is None:
        return None
    rows = [
        [
            kb.InlineButton(
                text("messages.first_pages_button", locale=locale, pages=pages),
                callback_data=f"{PREFIX}{task_uid}:{pages}",
            )
        ],
        *kb.buy_credits_keyboard().rows,
    ]
    request_events.emit(
        "first_pages.offered",
        status="ok",
        refs=[f"task:{task_uid}"],
        trace_id=meta.get("trace_id"),
    )
    return kb.InlineKeyboard(rows=rows)


async def handle_callback(
    event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> bool:
    """Start the first pages of a stopped file, once, for its owner."""
    data = event.data or ""
    if not data.startswith(PREFIX):
        return False
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, _bot_user = verified
    task_uid, _, count = data[len(PREFIX) :].partition(":")
    row = await delivery_ledger.get(task_uid)
    if not count.isdigit() or row is None or str(row.get("user_id")) != str(usso_uid):
        logger.warning("first_pages.not_owner task=%s", task_uid)
        return True

    redis = get_redis()
    key = f"{_KEY}{task_uid}"
    if redis is not None and not await redis.set(key, "1", nx=True, ex=_KEY_TTL):
        await ctx.renderer.send_text(
            event.chat_id, text("messages.first_pages_already", locale=locale)
        )
        return True
    try:
        await _submit(event, ctx, task_uid, int(count), locale)
    except Exception:
        logger.exception("first_pages.failed task=%s", task_uid)
        if redis is not None:
            await redis.delete(key)
        await ctx.renderer.send_text(
            event.chat_id, text("messages.first_pages_failed", locale=locale)
        )
    return True


async def _submit(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    task_uid: str,
    pages: int,
    locale: str,
) -> None:
    from apps.ai import pending_tasks, replay
    from apps.bots.common import media_flow

    _kind, task = await replay.fetch_task(task_uid, "ocr")
    meta = dict(task.get("meta_data") or {})
    meta.pop("task_uid", None)
    meta["first_pages_of"] = task_uid
    # A part of a file must not become the file's entry in the user's library.
    meta.pop("client_ref", None)
    status = await ctx.renderer.send_text(
        event.chat_id,
        text("messages.first_pages_started", locale=locale, pages=pages),
    )
    meta["message_id"] = sent_message_id(status, "")
    if not meta["message_id"]:
        msg = "status message has no id"
        raise RuntimeError(msg)
    task_lifecycle.stamp_submission(meta, replay=True)
    user_id = str(task.get("user_id") or meta.get("user_id"))
    new_uid = await media_flow.submit_ocr_url(
        task["file_url"],
        user_id,
        meta,
        task.get("workspace_id") or meta.get("workspace_id"),
        max_pages=pages,
    )
    if not new_uid:
        msg = "toolkit returned no task uid"
        raise RuntimeError(msg)
    await pending_tasks.add(
        task_uid=new_uid, task_type="ocr", user_id=user_id, meta_data=meta
    )
    request_events.emit(
        "first_pages.started",
        status="ok",
        refs=[f"task:{task_uid}", f"task:{new_uid}"],
        trace_id=meta.get("trace_id"),
    )
