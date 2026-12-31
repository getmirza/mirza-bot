"""
Two-way support channel between users and the owner's admin chat.

User side (Telegram and Bale, private chats):

* «💬 پشتیبانی» (main menu) or ``/support`` asks for one message; the next
  message (text, voice, photo, file) is the support message. The waiting
  state is a ``SupportPending`` row (15 minutes), so it survives restarts.
* A message with feedback keywords (``feedback.is_feedback_text``) and a
  reply to a support answer take the same path.
* Each message joins the user's open ``FeedbackCase`` (kind
  ``user_support``) or opens one with a short sequential number, is
  forwarded to the admin chat with a header, and the user gets a
  confirmation with the case number.

Admin side (``ADMIN_CHAT_ID`` on Telegram; ``BALE_ADMIN_CHAT_ID`` only when
``SUPPORT_ADMIN_PLATFORM=same`` for Bale users, or when no Telegram bot runs):

* A reply to a forwarded message or its header is relayed to the user on
  their platform, prefixed with the case number, and the case becomes
  ``answered``. The admin chat gets a delivery receipt.
* ``/cases``, bare ``/close`` and bare ``/trace`` show the open cases with
  inline buttons (reply, close, trace; see ``support_panel``);
  ``/close <number>`` (or ``/close`` as a reply) resolves a case and tells
  the user.

Every relayed message has a ``SupportMessage`` row keyed by its source
message, so a replayed update never forwards or answers twice. Sends go
through the normal renderers, so the durable inbox marks the update as
having reached someone before the first send. Nothing here raises into the
message handler.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from collections.abc import Awaitable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pymongo import ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from apps.bots.common import feedback_cases, outreach
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext, EventRenderer
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.models import (
    MessageLog,
    SupportCounter,
    SupportMessage,
    SupportPending,
)
from server.config import Settings
from utils.i18n import button, text
from utils.prom import REGISTRY, Counter, Gauge
from utils.tracing import get_trace_id

logger = logging.getLogger(__name__)

SUPPORT_KIND = "user_support"
PENDING_TTL = timedelta(minutes=15)
# A reply to an answer reopens a closed case only this long after the answer.
REPLY_WINDOW_SECONDS = 24 * 3600
RATE_LIMIT_PER_HOUR = 5
MAX_RELAY_BYTES = 20 * 1024 * 1024
SEND_SECONDS = 20.0
DOWNLOAD_SECONDS = 90.0
CANCEL_CALLBACK = "support:cancel"
# Words after "/close N" that mean "close it without answering, on purpose".
UNANSWERED_CLOSE_FLAGS = frozenset({"بیجواب", "بدونجواب", "!", "noanswer"})

SUPPORT_LABELS = frozenset({
    button("support", "fa"),
    button("support", "en"),
    "پشتیبانی",
})
CANCEL_LABELS = frozenset({
    button("support_cancel", "fa"),
    "لغو",
    "cancel",
    "Cancel",
})

_PLATFORMS = ("telegram", "bale")
_PLATFORM_FA = {"telegram": "تلگرام", "bale": "بله"}
_CONTENT_FA = {
    "text": "متن",
    "voice": "ویس",
    "audio": "صوت",
    "video": "ویدیو",
    "photo": "عکس",
    "document": "فایل",
    "sticker": "استیکر",
    "animation": "گیف",
    "url": "لینک",
}

CASES_OPENED = REGISTRY.register(
    Counter(
        "mirza_bot_support_cases_opened_total",
        "Support cases opened by users.",
        {"platform": _PLATFORMS},
    )
)
USER_MESSAGES = REGISTRY.register(
    Counter(
        "mirza_bot_support_user_messages_total",
        "User support messages by outcome.",
        {
            "platform": _PLATFORMS,
            "outcome": ("forwarded", "failed", "rate_limited", "duplicate"),
        },
    )
)
ANSWERS = REGISTRY.register(
    Counter(
        "mirza_bot_support_answers_total",
        "Admin answers relayed to users, by outcome.",
        {"platform": _PLATFORMS, "outcome": ("delivered", "failed", "duplicate")},
    )
)
OPEN_CASES = REGISTRY.register(
    Gauge(
        "mirza_bot_support_open_cases",
        "Open support cases: waiting for an answer, or answered and still open.",
        {"state": ("waiting", "answered")},
    )
)
OLDEST_UNANSWERED = REGISTRY.register(
    Gauge(
        "mirza_bot_support_oldest_unanswered_age_seconds",
        "Age of the oldest user support message that has no answer yet.",
        {},
    )
)


# --- storage -------------------------------------------------------------


def _cases() -> AsyncCollection:
    return feedback_cases.collection()


def _messages() -> AsyncCollection:
    return SupportMessage.get_pymongo_collection()


def _pending() -> AsyncCollection:
    return SupportPending.get_pymongo_collection()


def _source_key(
    platform: str, bot_name: str, chat_id: int | str, message_id: int | str
) -> str:
    return f"{platform}:{bot_name}:{chat_id}:{message_id}"


def _pending_filter(event: MessageEvent | CallbackEvent, bot_name: str) -> dict:
    return {
        "platform": event.platform,
        "bot_name": bot_name,
        "chat_id": str(event.chat_id),
    }


async def set_pending(event: MessageEvent | CallbackEvent, bot_name: str) -> None:
    """Remember that this chat's next message is a support message."""
    expires = datetime.now(UTC) + PENDING_TTL
    # Inserted through the model (unique ``uid``), not a raw upsert.
    try:
        await SupportPending(
            **_pending_filter(event, bot_name), expires_at=expires
        ).insert()
    except DuplicateKeyError:
        await _pending().update_one(
            _pending_filter(event, bot_name), {"$set": {"expires_at": expires}}
        )


async def has_pending(event: MessageEvent, bot_name: str) -> bool:
    """Tell whether the chat was asked for a support message (not expired)."""
    row = await _pending().find_one(_pending_filter(event, bot_name))
    if not row:
        return False
    expires = row.get("expires_at")
    if isinstance(expires, datetime) and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return isinstance(expires, datetime) and expires > datetime.now(UTC)


async def clear_pending(event: MessageEvent | CallbackEvent, bot_name: str) -> None:
    """Forget the waiting state of a chat."""
    await _pending().delete_one(_pending_filter(event, bot_name))


async def _next_number() -> int:
    with suppress(DuplicateKeyError):
        await SupportCounter(name="support_case").insert()
    row = await SupportCounter.get_pymongo_collection().find_one_and_update(
        {"name": "support_case"},
        {"$inc": {"value": 1}},
        return_document=ReturnDocument.AFTER,
    )
    return int(row["value"])


def _user_label(event: MessageEvent) -> str:
    sender = event.sender
    if sender is None:
        return str(event.chat_id)
    name = " ".join(p for p in (sender.first_name, sender.last_name) if p)
    handle = f"@{sender.username}" if sender.username else ""
    if name and handle:
        return f"{name} ({handle})"
    return name or handle or str(sender.id)


async def _open_case(
    event: MessageEvent, bot_name: str, *, user_id: str, task_uid: str | None
) -> tuple[dict, bool]:
    """Return the chat's open support case, or open one with a new number."""
    existing = await _cases().find_one(
        {
            "kind": SUPPORT_KIND,
            "platform": event.platform,
            "bot_name": bot_name,
            "chat_id": str(event.chat_id),
            "status": {"$ne": "resolved"},
        },
        sort=[("opened_at", -1)],
    )
    if existing:
        return existing, False
    case = await feedback_cases.register(
        platform=event.platform,
        bot_name=bot_name,
        chat_id=str(event.chat_id),
        message_id=str(event.message_id),
        user_id=user_id,
        platform_user_id=str(event.sender.id) if event.sender else "",
        task_uid=task_uid,
        kind=SUPPORT_KIND,
    )
    if case.get("number") is None:
        number = await _next_number()
        await _cases().update_one(
            {"case_id": case["case_id"], "number": None},
            {
                "$set": {
                    "number": number,
                    "opened_at": time.time(),
                    "user_label": _user_label(event),
                }
            },
        )
        case = await feedback_cases.get(case["case_id"]) or case
        CASES_OPENED.inc(platform=event.platform)
    return case, True


async def _claim(key: str, **fields: object) -> bool:
    """
    Claim one source message for relaying; False when it was relayed already.

    A row still ``sending`` belongs to an attempt that was cut before
    anything was sent (the inbox only re-runs such updates), so it is taken
    over.
    """
    now = time.time()
    try:
        await SupportMessage(
            source_key=key, started_at=now, trace_id=get_trace_id(), **fields
        ).insert()
    except DuplicateKeyError:
        taken = await _messages().find_one_and_update(
            {"source_key": key, "state": "sending"},
            {"$set": {"started_at": now, **fields}},
        )
        return taken is not None
    return True


async def _finish(key: str, **fields: object) -> None:
    await _messages().update_one({"source_key": key}, {"$set": fields})


def _message_id(sent: object | None) -> str | None:
    if sent is None:
        return None
    if isinstance(sent, (list, tuple)):
        return _message_id(sent[0]) if sent else None
    mid = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    return str(mid) if mid is not None else None


async def _timed[T](awaitable: Awaitable[T], seconds: float = SEND_SECONDS) -> T:
    return await asyncio.wait_for(awaitable, seconds)


def _number(case: dict) -> str:
    return str(case.get("number") or case.get("case_id", "")[:6])


# --- admin chat ----------------------------------------------------------


def _chat_id(value: str | int | None) -> int | str | None:
    if value is None or value == "":
        return None
    raw = str(value).strip()
    return int(raw) if raw.lstrip("-").isdecimal() else raw


def admin_chat_for(platform: str) -> int | str | None:
    """Return the admin chat on *platform* (strict: no cross-platform fallback)."""
    if platform == "telegram":
        return _chat_id(Settings.admin_chat_id)
    if platform == "bale":
        return _chat_id(Settings.bale_admin_chat_id)
    return None


def is_admin_chat(platform: str, chat_id: int | str) -> bool:
    """Tell whether *chat_id* is the configured admin chat of this platform."""
    admin = admin_chat_for(platform)
    return admin is not None and str(admin) == str(chat_id)


@dataclass(frozen=True)
class AdminTarget:
    """Where a support message is forwarded."""

    platform: str
    bot_name: str
    chat_id: int | str
    renderer: EventRenderer


def _renderer_on(
    platform: str, ctx: BotRuntimeContext
) -> tuple[str, EventRenderer] | None:
    if getattr(ctx, "platform", None) == platform:
        return ctx.bot_name, ctx.renderer
    from apps.bots.common.renderer_registry import find_platform_renderer

    found = find_platform_renderer(platform)
    return (found[0], found[1]) if found else None  # type: ignore[return-value]


def admin_target(user_platform: str, ctx: BotRuntimeContext) -> AdminTarget | None:
    """Pick the owner's Telegram admin chat; Bale only if chosen or needed."""
    order = ["telegram", "bale"]
    if user_platform == "bale" and Settings.support_admin_platform == "same":
        order.reverse()
    for platform in order:
        chat = admin_chat_for(platform)
        found = _renderer_on(platform, ctx) if chat is not None else None
        if found is not None and chat is not None:
            return AdminTarget(platform, found[0], chat, found[1])
    return None


async def _recent_activity(event: MessageEvent, limit: int = 4) -> list[str]:
    """List the user's last few bot interactions (best effort, short previews)."""
    try:
        rows = (
            await MessageLog
            .get_pymongo_collection()
            .find({"platform": event.platform, "chat_id": str(event.chat_id)})
            .sort("created_at", -1)
            .limit(limit + 2)
            .to_list(length=limit + 2)
        )
    except Exception:
        logger.debug("support: recent activity lookup failed", exc_info=True)
        return []
    lines: list[str] = []
    for row in rows:
        inbound = row.get("direction") == "inbound"
        if inbound and str(row.get("message_id")) == str(event.message_id):
            continue
        who = "کاربر" if inbound else "ربات"
        body = " ".join(str(row.get("content") or row.get("file_name") or "").split())
        body = body or f"[{_CONTENT_FA.get(str(row.get('content_type')), 'پیام')}]"
        lines.append(f"• {who}: {body[:80]}{'…' if len(body) > 80 else ''}")
        if len(lines) >= limit:
            break
    return list(reversed(lines))


async def _recent_failures(event: MessageEvent) -> list[str]:
    """Why this chat's latest requests stopped, so the alert names the cause."""
    from apps.ai import delivery_ledger

    return await delivery_ledger.recent_failures(event.platform, event.chat_id)


def _header(
    event: MessageEvent,
    case: dict,
    *,
    created: bool,
    text_value: str,
    include_text: bool,
    note: str | None,
    recent: list[str],
    failures: list[str],
) -> str:
    esc = html.escape
    state = "پرونده‌ی جدید" if created else "پیام تازه"
    platform = _PLATFORM_FA.get(event.platform, event.platform)
    lines = [
        f"🆘 پشتیبانی — پرونده #{_number(case)} ({state})",
        f"کاربر: {esc(_user_label(event))}",
        f"پلتفرم: {platform} · chat: <code>{esc(str(event.chat_id))}</code>",
        f"نوع پیام: {_CONTENT_FA.get(str(event.content_type), 'پیام')}",
    ]
    if case.get("task_uid"):
        lines.append(f"task: <code>{esc(str(case['task_uid']))}</code>")
    if include_text and text_value:
        body = text_value if len(text_value) <= 1500 else text_value[:1500] + "…"
        lines.append(f"متن کاربر:\n{esc(body)}")
    if note:
        lines.append(note)
    from apps.bots.common.trace_view import handle_from_text

    # A forwarded failure notice carries the request's code.
    if code := handle_from_text(text_value or ""):
        lines.append(f"🧾 پرونده‌ی درخواست: /trace_{esc(code)}")
    if failures:
        lines.append(
            "❗ علت توقف درخواست‌های ۲۴ ساعت اخیر:\n"
            + "\n".join(esc(f"• {f}") for f in failures)
        )
    if recent:
        lines.append("سابقه‌ی اخیر:\n" + "\n".join(esc(r) for r in recent))
    lines.append("👇 با دکمه‌های زیر جواب بده یا پرونده را ببند.")
    return "\n".join(lines)


async def _copy_file_across(
    event: MessageEvent,
    source: EventRenderer,
    target: EventRenderer,
    chat_id: int | str,
    *,
    reply_to: str | None = None,
) -> tuple[str | None, str | None]:
    """Download the event's file and upload it elsewhere: (sent id, note)."""
    downloaded = await _timed(source.download_attached_file(event), DOWNLOAD_SECONDS)
    if not downloaded:
        return None, "(دریافت فایل ناموفق بود)"
    data, name = downloaded
    if len(data) > MAX_RELAY_BYTES:
        return None, "(فایل بزرگ‌تر از 20 مگابایت است و ارسال نشد)"
    sent = await _timed(
        target.send_document(chat_id, data, name or "file.bin", reply_to=reply_to),
        DOWNLOAD_SECONDS,
    )
    return _message_id(sent), None


async def _forward_content(
    event: MessageEvent, ctx: BotRuntimeContext, target: AdminTarget
) -> tuple[str | None, str | None]:
    """Put the user's own message in the admin chat: (message id, note)."""
    if target.platform == event.platform and target.bot_name == ctx.bot_name:
        try:
            sent = await _timed(
                target.renderer.forward_message(  # type: ignore[attr-defined]
                    event.chat_id, event.message_id, target.chat_id
                )
            )
            if _message_id(sent):
                return _message_id(sent), None
        except Exception:
            logger.warning(
                "support: forward failed chat=%s", event.chat_id, exc_info=True
            )
    if event.file is None:
        return None, None
    try:
        return await _copy_file_across(
            event, ctx.renderer, target.renderer, target.chat_id
        )
    except Exception:
        logger.warning(
            "support: file copy failed chat=%s", event.chat_id, exc_info=True
        )
        return None, "(انتقال فایل کاربر ناموفق بود)"


async def _forward_to_admin(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    case: dict,
    target: AdminTarget,
    *,
    created: bool,
    text_value: str,
) -> list[str]:
    """Forward the user's message and a header; return admin-side message ids."""
    content_id, note = await _forward_content(event, ctx, target)
    ids = [content_id] if content_id else []
    header = _header(
        event,
        case,
        created=created,
        text_value=text_value,
        include_text=not (content_id and target.platform == event.platform),
        note=note,
        recent=await _recent_activity(event),
        failures=await _recent_failures(event),
    )
    try:
        if header_id := await _send_header(target, case, header, content_id):
            ids.append(header_id)
    except Exception:
        logger.warning(
            "support: header to admin failed case=%s", case["case_id"], exc_info=True
        )
    return ids


async def _send_header(
    target: AdminTarget, case: dict, header: str, reply_to: str | None
) -> str | None:
    """Send the case header with its buttons (plain text if buttons fail)."""
    from apps.bots.common import support_panel

    # The user has just written, so the case is waiting even before it is saved.
    waiting = {**case, "status": "registered"}
    waiting["waiting_since"] = case.get("waiting_since") or time.time()
    with suppress(Exception):
        sent = await _timed(
            target.renderer.send_inline_text(
                target.chat_id,
                header,
                support_panel.case_keyboard(
                    waiting, with_list=False, with_message=False
                ),
                reply_to=reply_to,
            )
        )
        if _message_id(sent):
            return _message_id(sent)
    return _message_id(
        await _timed(target.renderer.send_text(target.chat_id, header, reply_to=reply_to))
    )


async def _locale_of(case: dict) -> str:
    try:
        from apps.bots.common.settings import get_user_locale

        return await get_user_locale(str(case.get("platform_user_id") or ""))
    except Exception:
        return "fa"


# --- user side -----------------------------------------------------------


def _command(text_value: str) -> str | None:
    """Normalize ``/support@mirzabot extra`` to ``/support``; None for text."""
    first = text_value.split(maxsplit=1)[0] if text_value else ""
    return first.split("@", 1)[0].lower() if first.startswith("/") else None


async def _rate_limited(event: MessageEvent, key: str) -> bool:
    recent = await _messages().count_documents({
        "direction": "user",
        "platform": event.platform,
        "chat_id": str(event.chat_id),
        "started_at": {"$gt": time.time() - 3600},
        "source_key": {"$ne": key},
    })
    return recent >= RATE_LIMIT_PER_HOUR


async def _safe_send(
    renderer: EventRenderer,
    chat_id: int | str,
    body: str,
    reply_to: int | str | None = None,
) -> None:
    try:
        await _timed(renderer.send_text(chat_id, body, reply_to=reply_to))
    except Exception:
        logger.warning("support: send failed chat=%s", chat_id, exc_info=True)


async def submit(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    *,
    text_value: str,
    user_id: str = "",
    task_uid: str | None = None,
) -> None:
    """Relay one user message into their support case. Never raises."""
    try:
        await _submit(
            event,
            ctx,
            locale,
            text_value=text_value,
            user_id=user_id,
            task_uid=task_uid,
        )
    except Exception:
        logger.exception("support: submit failed chat=%s", event.chat_id)


async def _submit(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    locale: str,
    *,
    text_value: str,
    user_id: str,
    task_uid: str | None,
) -> None:
    key = _source_key(event.platform, ctx.bot_name, event.chat_id, event.message_id)
    if await _rate_limited(event, key):
        USER_MESSAGES.inc(platform=event.platform, outcome="rate_limited")
        await clear_pending(event, ctx.bot_name)
        await _safe_send(
            ctx.renderer,
            event.chat_id,
            text("messages.support_rate_limited", locale=locale),
            reply_to=event.message_id,
        )
        return
    claimed = await _claim(
        key,
        case_id="",
        direction="user",
        platform=event.platform,
        chat_id=str(event.chat_id),
    )
    if not claimed:
        USER_MESSAGES.inc(platform=event.platform, outcome="duplicate")
        return
    case, created = await _open_case(
        event, ctx.bot_name, user_id=user_id, task_uid=task_uid
    )
    target = admin_target(event.platform, ctx)
    ids = (
        await _forward_to_admin(
            event, ctx, case, target, created=created, text_value=text_value
        )
        if target is not None
        else []
    )
    now = time.time()
    await _cases().update_one(
        {"case_id": case["case_id"]},
        {
            "$set": {
                "status": "registered",
                "closed_at": None,
                "admin_notified": bool(ids),
                "waiting_since": case.get("waiting_since") or now,
                "last_user_text": (text_value or "")[:500],
                "last_user_type": str(event.content_type),
                "last_user_at": now,
            }
        },
    )
    await clear_pending(event, ctx.bot_name)
    _case_event(
        case,
        "support.message",
        "ok" if ids else "fail",
        f"{'new' if created else 'follow-up'} case #{_number(case)}"
        + ("" if ids else " (not delivered to admin)"),
    )
    if target is None or not ids:
        await _finish(
            key,
            case_id=case["case_id"],
            state="failed",
            error="no_admin_chat" if target is None else "send_failed",
        )
        USER_MESSAGES.inc(platform=event.platform, outcome="failed")
        logger.error(
            "Support message did not reach the admin chat",
            extra={"support_case": case["case_id"], "support_platform": event.platform},
        )
        message_key = "messages.support_send_failed"
    else:
        await _finish(
            key,
            case_id=case["case_id"],
            state="sent",
            sent_at=now,
            admin_platform=target.platform,
            admin_bot_name=target.bot_name,
            admin_chat_id=str(target.chat_id),
            admin_message_ids=ids,
        )
        USER_MESSAGES.inc(platform=event.platform, outcome="forwarded")
        message_key = (
            "messages.support_received" if created else "messages.support_appended"
        )
    await _safe_send(
        ctx.renderer,
        event.chat_id,
        text(message_key, locale=locale, number=_number(case)),
        reply_to=event.message_id,
    )


async def _start(event: MessageEvent, ctx: BotRuntimeContext, locale: str) -> None:
    await set_pending(event, ctx.bot_name)
    cancel = InlineButton(
        button("support_cancel", locale), callback_data=CANCEL_CALLBACK
    )
    await _timed(
        ctx.renderer.send_inline_text(
            event.chat_id,
            text("messages.support_prompt", locale=locale),
            InlineKeyboard(rows=[[cancel]]),
            reply_to=event.message_id,
        )
    )


async def _cancel(
    event: MessageEvent | CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> None:
    from apps.bots.common.keyboards import main_menu_keyboard

    await clear_pending(event, ctx.bot_name)
    await _timed(
        ctx.renderer.send_text(
            event.chat_id,
            text("messages.support_cancelled", locale=locale),
            reply_keyboard=main_menu_keyboard(),
        )
    )


async def _case_for_user_reply(
    event: MessageEvent, ctx: BotRuntimeContext
) -> dict | None:
    """Find the case of a support answer the user replied to, if still open."""
    if event.reply_to is None:
        return None
    row = await _messages().find_one({
        "direction": "admin",
        "platform": event.platform,
        "chat_id": str(event.chat_id),
        "user_message_ids": str(event.reply_to.message_id),
    })
    if not row:
        return None
    case = await feedback_cases.get(row["case_id"])
    if not case or case.get("bot_name") != ctx.bot_name:
        return None
    if (
        case.get("status") == "resolved"
        and time.time() - float(row.get("sent_at") or 0) > REPLY_WINDOW_SECONDS
    ):
        return None
    return case


def _is_menu_text(text_value: str) -> bool:
    from apps.bots.common.menu import resolve_menu_action

    return resolve_menu_action(text_value) is not None


_GLUED_COMMAND = re.compile(r"^/(trace|close|report|fail)_([0-9A-Za-z-]+)(@\w+)?(?=\s|$)", re.IGNORECASE)


def _unglue(text_value: str) -> str:
    """
    Turn ``/trace_5ae3419a`` into ``/trace 5ae3419a``.

    A command with a space is not one tappable link in Telegram or Bale, so
    admin messages print the glued form; the handlers keep the spaced one.
    """
    return _GLUED_COMMAND.sub(
        lambda m: f"/{m[1]}{m[3] or ''} {m[2]}", text_value, count=1
    )


async def handle_message(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str, locale: str
) -> bool:
    """Route support-channel messages; True when consumed. Never raises."""
    try:
        if _command(text_value) == "/reminders" and await outreach.preview(
            event, ctx, locale
        ):
            return True
        if is_admin_chat(event.platform, event.chat_id):
            text_value = _unglue(text_value)
        if is_admin_chat(event.platform, event.chat_id) and await _handle_admin(
            event, ctx, text_value
        ):
            return True
        if event.chat_type != "private":
            return False
        return await _handle_user(event, ctx, text_value, locale)
    except Exception:
        logger.exception("support: routing failed chat=%s", event.chat_id)
        return False


async def _handle_user(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str, locale: str
) -> bool:
    command = _command(text_value)
    if command == "/support" or text_value in SUPPORT_LABELS:
        await _guarded(_start(event, ctx, locale), "start")
        return True
    if await has_pending(event, ctx.bot_name):
        if command == "/cancel" or text_value in CANCEL_LABELS:
            await _guarded(_cancel(event, ctx, locale), "cancel")
            return True
        if command is not None or _is_menu_text(text_value):
            await clear_pending(event, ctx.bot_name)  # changed their mind
            return False
        await submit(event, ctx, locale, text_value=text_value)
        return True
    if event.reply_to is not None and (
        await _case_for_user_reply(event, ctx)
        or await outreach.is_reply(event, ctx.bot_name)
    ):
        await submit(event, ctx, locale, text_value=text_value)
        return True
    if (
        command is None
        and not _is_menu_text(text_value)
        and await outreach.is_typed_answer(event, ctx.bot_name, text_value)
    ):
        await submit(event, ctx, locale, text_value=text_value)
        return True
    return False


async def handle_callback(
    event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> bool:
    """Handle the «انصراف» button under the support prompt and the owner's case buttons."""
    from apps.bots.common import support_panel

    if await support_panel.handle_callback(event, ctx):
        return True
    if await outreach.handle_callback(event, ctx, locale):
        return True
    if (event.data or "") == outreach.CALLBACK:
        outreach.note_button(event)
        await _guarded(_start(event, ctx, locale), "start")
        return True
    if (event.data or "") != CANCEL_CALLBACK:
        return False
    await _guarded(_cancel(event, ctx, locale), "cancel")
    return True


async def _guarded(awaitable: Awaitable[object], what: str) -> None:
    try:
        await awaitable
    except Exception:
        logger.exception("support: %s failed", what)


# --- admin side ----------------------------------------------------------


async def _answer_chosen_case(
    event: MessageEvent, ctx: BotRuntimeContext, command: str | None, text_value: str
) -> bool:
    """
    Relay the owner's message to the case chosen with «پاسخ به کاربر».

    True when the message was that answer. A command or a Reply means the
    owner changed their mind: the choice is forgotten and routing goes on.
    """
    from apps.bots.common import support_panel

    chosen = await support_panel.pending_reply_case(event, ctx)
    if chosen is None:
        return False
    await support_panel.clear_reply_pending(event.platform, ctx.bot_name, event.chat_id)
    if command is not None or event.reply_to is not None:
        return False
    if chosen.get("status") == "resolved":
        await _admin_reply(
            event, ctx, f"پرونده #{_number(chosen)} بسته شده است؛ پاسخی ارسال نشد."
        )
    else:
        await _guarded(_answer(event, ctx, chosen, text_value), "answer")
    return True


async def _handle_admin(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str
) -> bool:
    from apps.bots.common import support_panel

    command = _command(text_value)
    if await _answer_chosen_case(event, ctx, command, text_value):
        return True
    has_args = len(text_value.split()) > 1
    if command in ("/cases", "/failures", "/fail"):
        jobs = {
            "/failures": lambda: _failures(event, ctx),
            "/fail": lambda: _fail(event, ctx, text_value),
            "/cases": lambda: support_panel.handle_bare_command(event, ctx),
        }
        await _guarded(jobs[command](), command[1:])
        return True
    if command == "/close":
        if has_args or event.reply_to is not None:
            await _guarded(_close(event, ctx, text_value), "close")
        else:
            await _guarded(support_panel.handle_bare_command(event, ctx), "close")
        return True
    if command == "/report":
        await _guarded(_report(event, ctx, text_value), "report")
        return True
    if command == "/trace":
        from apps.bots.common import trace_view

        if has_args or event.reply_to is not None:
            await _guarded(trace_view.handle_command(event, ctx, text_value), "trace")
        else:
            await _guarded(support_panel.handle_bare_command(event, ctx), "trace")
        return True
    if event.reply_to is None:
        return False
    case = await _case_for_admin_reply(event, event.reply_to.message_id)
    if case is None:
        return False
    await _guarded(_answer(event, ctx, case, text_value), "answer")
    return True


async def _case_for_admin_reply(
    event: MessageEvent, message_id: int | str
) -> dict | None:
    row = await _messages().find_one({
        "admin_platform": event.platform,
        "admin_chat_id": str(event.chat_id),
        "admin_message_ids": str(message_id),
    })
    return await feedback_cases.get(row["case_id"]) if row else None


async def _admin_reply(event: MessageEvent, ctx: BotRuntimeContext, body: str) -> None:
    await _safe_send(ctx.renderer, event.chat_id, body, reply_to=event.message_id)


async def _failures(event: MessageEvent, ctx: BotRuntimeContext) -> None:
    """``/failures``: the requests behind the "user without result" alert."""
    from apps.ai.recovery import failure_ref

    rows = await feedback_cases.open_automatic()
    if not rows:
        await _admin_reply(event, ctx, "درخواست بی‌نتیجه‌ای باز نیست.")
        return
    more = " (فقط قدیمی‌ترین‌ها)" if len(rows) >= 20 else ""
    lines = [f"درخواست‌هایی که کاربرشان هنوز نتیجه نگرفته: {len(rows)}{more}"]
    for r in rows:
        ref = failure_ref({"trace_id": r.get("trace_id"), "task_uid": r.get("task_uid")})
        status = feedback_cases.LABELS.get(r.get("status"), r.get("status"))
        lines.append(f"• {status} — مسیر خطا: /trace_{ref} — بستن به‌عنوان ناموفق: /fail_{ref}")
    await _admin_reply(event, ctx, "\n".join(lines))


async def _fail(event: MessageEvent, ctx: BotRuntimeContext, text_value: str) -> None:
    """``/fail_CODE``: stop counting a request as pending; the user is not told."""
    parts = text_value.split()
    if len(parts) < 2:
        await _admin_reply(event, ctx, "استفاده: /fail_کد (کد را از /failures بردار)")
        return
    closed = await feedback_cases.mark_failed(parts[1])
    await _admin_reply(
        event,
        ctx,
        f"پرونده به‌عنوان ناموفق بسته شد؛ به کاربر چیزی گفته نشد. ({closed})"
        if closed
        else "پرونده‌ی بازی با این کد پیدا نشد.",
    )


async def _report(event: MessageEvent, ctx: BotRuntimeContext, text_value: str) -> None:
    """``/report`` (or ``/report 6`` for the last 6 hours): the daily report, now."""
    from apps.ai.user_needs_assurance import REPORT_MAX_HOURS, report_now

    parts = text_value.split()
    hours = None
    if len(parts) > 1:
        raw = parts[1].translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
        if not raw.isdecimal():
            await _admin_reply(
                event, ctx, f"استفاده: /report یا /report تعداد ساعت (۱ تا {REPORT_MAX_HOURS})"
            )
            return
        hours = int(raw)
    try:
        body = await asyncio.wait_for(report_now(hours), timeout=60)
    except Exception as exc:
        logger.warning("admin /report failed", exc_info=True)
        await _admin_reply(
            event, ctx, f"گزارش آماده نشد ({type(exc).__name__}). چند لحظه بعد دوباره /report بزن."
        )
        return
    from apps.bots.common import support_panel

    await support_panel.send_report(event, ctx, body)


def _user_renderer(
    event: MessageEvent | CallbackEvent, ctx: BotRuntimeContext, case: dict
) -> tuple[EventRenderer | None, bool]:
    """Return the renderer of the case's bot and whether it is this bot."""
    if case["platform"] == event.platform and case["bot_name"] == ctx.bot_name:
        return ctx.renderer, True
    from apps.bots.common.renderer_registry import get_renderer

    return get_renderer(case["bot_name"]), False  # type: ignore[return-value]


async def _relay_answer(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    case: dict,
    text_value: str,
) -> tuple[list[str], str | None]:
    """Send the owner's reply to the user: (user-side message ids, error)."""
    renderer, same_bot = _user_renderer(event, ctx, case)
    if renderer is None:
        return [], "ربات کاربر الان در دسترس نیست"
    if event.file is None and not text_value:
        return [], "فقط متن، ویس، عکس یا فایل قابل ارسال است"
    locale = await _locale_of(case)
    body = text("messages.support_answer_prefix", locale=locale, number=_number(case))
    if text_value:
        body = f"{body}\n\n{html.escape(text_value)}"
    ids: list[str] = []
    try:
        head = _message_id(await _timed(renderer.send_text(case["chat_id"], body)))
        ids += [head] if head else []
        if event.file is None:
            return ids, None
        copy = getattr(renderer, "copy_message", None) if same_bot else None
        if copy is not None:
            media = _message_id(
                await _timed(
                    copy(
                        event.chat_id,
                        event.message_id,
                        case["chat_id"],
                        reply_to=head,
                        caption="",
                    )
                )
            )
            note = None
        else:
            media, note = await _copy_file_across(
                event, ctx.renderer, renderer, case["chat_id"], reply_to=head
            )
    except Exception as exc:
        logger.warning(
            "support: answer relay failed case=%s", case["case_id"], exc_info=True
        )
        return ids, f"{type(exc).__name__}: {str(exc)[:200]}"
    if media:
        ids.append(media)
        return ids, None
    return ids, note or "فایل ارسال نشد"


async def _answer(
    event: MessageEvent, ctx: BotRuntimeContext, case: dict, text_value: str
) -> None:
    """Relay the owner's reply to the user and report delivery in the admin chat."""
    key = _source_key(event.platform, ctx.bot_name, event.chat_id, event.message_id)
    claimed = await _claim(
        key,
        case_id=case["case_id"],
        direction="admin",
        platform=case["platform"],
        chat_id=case["chat_id"],
        admin_platform=event.platform,
        admin_bot_name=ctx.bot_name,
        admin_chat_id=str(event.chat_id),
    )
    if not claimed:
        ANSWERS.inc(platform=case["platform"], outcome="duplicate")
        return
    number = _number(case)
    user_ids, error = await _relay_answer(event, ctx, case, text_value)
    now = time.time()
    if user_ids:
        await _finish(
            key, state="sent", sent_at=now, user_message_ids=user_ids, error=error
        )
        await _cases().update_one(
            {"case_id": case["case_id"]},
            {"$set": {"status": "answered", "answered_at": now, "waiting_since": None}},
        )
        ANSWERS.inc(platform=case["platform"], outcome="delivered")
        _case_event(case, "support.answered", "ok", f"case #{number}")
        receipt = f"✅ به کاربر رسید — پرونده #{number}"
        if error:
            receipt = (
                f"⚠️ متن به کاربر رسید، ولی فایل نرسید — پرونده #{number}\n"
                f"{html.escape(error)}"
            )
    else:
        await _finish(key, state="failed", error=error or "send_failed")
        ANSWERS.inc(platform=case["platform"], outcome="failed")
        receipt = (
            f"⛔️ به کاربر نرسید — پرونده #{number}\n"
            f"{html.escape(error or 'خطای نامشخص')}"
        )
    await _admin_reply(event, ctx, receipt)


def _age(seconds: float) -> str:
    minutes = int(max(seconds, 0) // 60)
    if minutes < 1:
        return "کمتر از 1 دقیقه"
    if minutes < 60:
        return f"{minutes} دقیقه"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} ساعت"
    return f"{hours // 24} روز"


async def _case_to_close(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str
) -> dict | None:
    parts = text_value.split()
    if len(parts) > 1:
        raw = parts[1].lstrip("#")
        case = (
            await _cases().find_one({"kind": SUPPORT_KIND, "number": int(raw)})
            if raw.isdecimal()
            else None
        )
    elif event.reply_to is not None:
        case = await _case_for_admin_reply(event, event.reply_to.message_id)
    else:
        await _admin_reply(
            event,
            ctx,
            "استفاده: /close شماره‌ی پرونده (یا /close در پاسخ به پیام پرونده)",
        )
        return None
    if case is None:
        await _admin_reply(event, ctx, "این پرونده پیدا نشد.")
    return case


def _case_event(case: dict, step: str, status: str, detail: str) -> None:
    """Record a support step on the case's request trace (never raises)."""
    from apps.ai import request_events

    request_events.emit(
        step,
        status=status,
        refs=[
            f"case:{_number(case)}",
            f"chat:{case.get('platform')}:{case.get('chat_id')}",
            *([f"task:{case['task_uid']}"] if case.get("task_uid") else []),
        ],
        trace_id=case.get("trace_id"),
        detail=detail,
    )


def _unanswered_flag(text_value: str) -> bool:
    """``/close 2 بی‌جواب`` (or ``!``): close on purpose without an answer."""
    words = {w.replace("‌", "").lower() for w in text_value.split()[1:]}
    return bool(words & UNANSWERED_CLOSE_FLAGS)


async def _close(event: MessageEvent, ctx: BotRuntimeContext, text_value: str) -> None:
    case = await _case_to_close(event, ctx, text_value)
    if case is None:
        return
    number = _number(case)
    unanswered = bool(case.get("waiting_since"))
    if unanswered and not _unanswered_flag(text_value):
        # Closing would tell a waiting user "thanks" with no answer at all.
        await _admin_reply(
            event,
            ctx,
            f"⏳ پرونده #{number} هنوز جواب نگرفته و کاربر منتظر است، پس بسته نشد.\n"
            "اول روی پیام پرونده ریپلای کن و جواب بده؛ بعد /close.\n"
            f"اگر عمداً بی‌جواب می‌بندی: /close {number} بی‌جواب "
            "(به کاربر پیامی نمی‌رود).",
        )
        return
    await _admin_reply(event, ctx, await close_case(event, ctx, case))


async def close_case(
    event: MessageEvent | CallbackEvent, ctx: BotRuntimeContext, case: dict
) -> str:
    """
    Resolve *case* (the caller already decided an unanswered close is wanted).

    Returns the owner-facing result line; the user is told unless the case
    was still waiting for an answer.
    """
    number = _number(case)
    unanswered = bool(case.get("waiting_since"))
    closed = await _cases().find_one_and_update(
        {"case_id": case["case_id"], "status": {"$ne": "resolved"}},
        {
            "$set": {
                "status": "resolved",
                "closed_at": time.time(),
                "waiting_since": None,
                "closed_unanswered": unanswered,
            }
        },
    )
    if closed is None:
        return f"پرونده #{number} قبلاً بسته شده است."
    _case_event(
        case,
        "support.closed",
        "skip" if unanswered else "ok",
        f"case #{number}" + (" without an answer" if unanswered else ""),
    )
    if unanswered:
        return f"🔒 پرونده #{number} بی‌جواب بسته شد؛ به کاربر پیامی نرفت."
    renderer, _same = _user_renderer(event, ctx, case)
    told = False
    if renderer is not None:
        with suppress(Exception):
            locale = await _locale_of(case)
            await _timed(
                renderer.send_text(
                    case["chat_id"],
                    text("messages.support_closed", locale=locale, number=number),
                )
            )
            told = True
    return (
        f"🔒 پرونده #{number} بسته شد و به کاربر اطلاع داده شد."
        if told
        else f"🔒 پرونده #{number} بسته شد، ولی پیام بستن به کاربر نرسید."
    )


# --- metrics -------------------------------------------------------------


def waiting_cases() -> dict:
    """
    Filter for open cases still waiting for an answer.

    The owner's own test cases count too (he tests the real path on purpose);
    the reminder only labels them as tests.
    """
    return {
        "kind": SUPPORT_KIND,
        "status": {"$ne": "resolved"},
        "waiting_since": {"$ne": None},
    }


async def refresh_metrics(now: float | None = None) -> None:
    """Export open support cases and the oldest unanswered message's age."""
    now = time.time() if now is None else now
    base = {"kind": SUPPORT_KIND, "status": {"$ne": "resolved"}}
    waiting = waiting_cases()
    OPEN_CASES.set(await _cases().count_documents(waiting), state="waiting")
    OPEN_CASES.set(
        await _cases().count_documents({**base, "waiting_since": None}),
        state="answered",
    )
    oldest = await _cases().find_one(waiting, sort=[("waiting_since", 1)])
    OLDEST_UNANSWERED.set(
        max(now - float(oldest["waiting_since"]), 0.0) if oldest else 0.0
    )


# --- reminders -----------------------------------------------------------

REMIND_AFTER_SECONDS = 12 * 3600
REMIND_EVERY_SECONDS = 24 * 3600


def reminder_text(case: dict, now: float) -> str:
    """Say which case, who, how long, and the three ways to act on it."""
    number = _number(case)
    platform = _PLATFORM_FA.get(str(case.get("platform")), str(case.get("platform")))
    who = html.escape(str(case.get("user_label") or case.get("chat_id")))
    waited = _age(now - float(case["waiting_since"]))
    test = is_admin_chat(str(case.get("platform")), str(case.get("chat_id")))
    return "\n".join([
        f"⏳ یادآوری پشتیبانی — پرونده #{number}"
        + (" (تست از حساب ادمین)" if test else ""),
        f"{who} ({platform}) {waited} است منتظر جواب توست.",
        "پیامش همان پیامی است که این یادآوری زیرش آمده.",
        "",
        "👇 با دکمه‌های زیر جواب بده، یا اگر جواب لازم ندارد ببند.",
    ])


async def _last_forward(case: dict) -> dict | None:
    return await _messages().find_one(
        {"case_id": case["case_id"], "direction": "user", "state": "sent"},
        sort=[("started_at", -1)],
    )


async def _remind_with_buttons(
    renderer: EventRenderer,
    chat_id: int | str,
    body: str,
    case: dict,
    reply_to: int | str | None,
) -> bool:
    """Send a reminder with the case buttons; plain text if buttons fail."""
    from apps.bots.common import support_panel

    with suppress(Exception):
        sent = await renderer.send_inline_text(
            chat_id,
            body,
            support_panel.case_keyboard(case, with_list=False, with_message=True),
            reply_to=reply_to,
        )
        if sent:
            return True
    return bool(await renderer.send_text(chat_id, body, reply_to=reply_to))


async def _send_reminder(case: dict, now: float) -> bool:
    body = reminder_text(case, now)
    forward = await _last_forward(case)
    if forward and forward.get("admin_chat_id"):
        from apps.bots.common.renderer_registry import find_platform_renderer

        found = find_platform_renderer(str(forward.get("admin_platform")))
        if found is not None:
            renderer = found[1]
            chat = _chat_id(forward["admin_chat_id"])
            ids = forward.get("admin_message_ids") or []
            # Under the case header (itself a reply to the user's message).
            with suppress(Exception):
                if ids and await _remind_with_buttons(
                    renderer, chat, body, case, ids[-1]
                ):
                    return True
            with suppress(Exception):
                return await _remind_with_buttons(renderer, chat, body, case, None)
    target = admin_target(str(case.get("platform")), None)  # type: ignore[arg-type]
    if target is None:
        return False
    with suppress(Exception):
        return await _remind_with_buttons(
            target.renderer, target.chat_id, body, case, None
        )
    return False


async def remind_waiting(now: float | None = None) -> int:
    """
    Remind the owner of each user case unanswered for 12 hours, once a day.

    The claim on ``reminded_at`` keeps restarts and parallel loops from
    sending twice; a failed send gives the claim back for the next round.
    """
    now = time.time() if now is None else now
    query = waiting_cases()
    query["waiting_since"] = {"$ne": None, "$lte": now - REMIND_AFTER_SECONDS}
    sent = 0
    for case in await _cases().find(query).to_list(length=50):
        previous = case.get("reminded_at")
        if previous and now - float(previous) < REMIND_EVERY_SECONDS:
            continue
        claim = await _cases().update_one(
            {"case_id": case["case_id"], "reminded_at": previous},
            {"$set": {"reminded_at": now}},
        )
        if not claim.modified_count:
            continue
        if await _send_reminder(case, now):
            sent += 1
            _case_event(case, "support.reminder", "ok", f"case #{_number(case)}")
        else:
            await _cases().update_one(
                {"case_id": case["case_id"], "reminded_at": now},
                {"$set": {"reminded_at": previous}},
            )
            logger.warning(
                "Support reminder not delivered",
                extra={"support_case": case["case_id"]},
            )
    return sent
