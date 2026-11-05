"""
Owner's buttons for support cases (Telegram and Bale admin chat).

A bare ``/cases``, ``/close``, ``/trace`` or ``/report`` shows one message and
inline buttons, so the owner never types a case number:

* no open case: a short "nothing to do" line;
* one open case: its card, with «پاسخ به کاربر», «بستن پرونده» and «ردیابی»;
* several: the list, one button per case, then the card of the chosen one.

Callback data is ``support:case:<action>:<number>``. The old argument forms
(``/close 5``, ``/trace 5ae3419a``, reply + ``/close``) are untouched; this
module only handles the bare forms and the buttons.

«پاسخ به کاربر» stores a short-lived ``SupportPending`` row (chat id prefixed
``admin-reply:``); the owner's next message in the admin chat is relayed to the
case's user through the normal answer path, so delivery, de-duplication and
the receipt are the same as for a Reply on the forwarded message.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import UTC, datetime
from types import ModuleType

from pymongo.errors import DuplicateKeyError

from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext, EventRenderer
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.models import SupportPending

logger = logging.getLogger(__name__)

CALLBACK = "support:case:"
MAX_BUTTONS = 20
REPORT_BUTTONS = 5
REPORT_INLINE_MAX = 3800

VIEW, REPLY, CLOSE, CLOSE_UNANSWERED = "v", "r", "c", "u"
TRACE, LIST, CANCEL, MESSAGE = "t", "l", "x", "m"


def _data(action: str, number: str | int = 0) -> str:
    return f"{CALLBACK}{action}:{number}"


def _support() -> ModuleType:
    from apps.bots.common import support

    return support


# --- reply-in-progress state ----------------------------------------------


def _pending_filter(platform: str, bot_name: str, chat_id: int | str) -> dict:
    return {
        "platform": platform,
        "bot_name": bot_name,
        "chat_id": f"admin-reply:{chat_id}",
    }


async def _set_reply_pending(event: CallbackEvent, ctx: BotRuntimeContext, case: dict) -> None:
    support = _support()
    key = _pending_filter(event.platform, ctx.bot_name, event.chat_id)
    expires = datetime.now(UTC) + support.PENDING_TTL
    try:
        await SupportPending(**key, expires_at=expires, case_id=case["case_id"]).insert()
    except DuplicateKeyError:
        await support._pending().update_one(
            key, {"$set": {"expires_at": expires, "case_id": case["case_id"]}}
        )


async def clear_reply_pending(
    platform: str, bot_name: str, chat_id: int | str
) -> None:
    """Forget that the owner was about to answer a case."""
    await _support()._pending().delete_one(_pending_filter(platform, bot_name, chat_id))


async def pending_reply_case(event: MessageEvent, ctx: BotRuntimeContext) -> dict | None:
    """The case the owner chose to answer, while the prompt is still fresh."""
    support = _support()
    row = await support._pending().find_one(
        _pending_filter(event.platform, ctx.bot_name, event.chat_id)
    )
    if not row or not row.get("case_id"):
        return None
    expires = row.get("expires_at")
    if isinstance(expires, datetime) and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if not isinstance(expires, datetime) or expires <= datetime.now(UTC):
        return None
    return await support.feedback_cases.get(row["case_id"])


# --- texts and keyboards ---------------------------------------------------


async def open_cases() -> list[dict]:
    support = _support()
    return (
        await support._cases()
        .find({"kind": support.SUPPORT_KIND, "status": {"$ne": "resolved"}})
        .sort("opened_at", 1)
        .to_list(length=50)
    )


def _state(case: dict, now: float) -> str:
    support = _support()
    if case.get("status") == "resolved":
        return "🔒 بسته شده"
    if case.get("waiting_since"):
        return f"⏳ منتظر پاسخ، {support._age(now - float(case['waiting_since']))}"
    answered = float(case.get("answered_at") or now)
    return f"✅ پاسخ داده شد، {support._age(now - answered)} پیش"


def _who(case: dict) -> str:
    return html.escape(str(case.get("user_label") or case.get("chat_id")))


def _platform(case: dict) -> str:
    support = _support()
    return support._PLATFORM_FA.get(case.get("platform", ""), str(case.get("platform")))


def _user_message_line(case: dict) -> str:
    support = _support()
    body = str(case.get("last_user_text") or "").strip()
    if body:
        return f"پیام کاربر:\n{html.escape(body)}"
    kind = case.get("last_user_type")
    if kind and kind != "text":
        label = support._CONTENT_FA.get(str(kind), "پیام")
        return f"پیام کاربر: [{label}] — با «پیام کاربر» ببین"
    return "متن پیام کاربر اینجا ذخیره نشده؛ با «پیام کاربر» ببینش."


def case_card(case: dict, now: float | None = None) -> str:
    """Everything the owner needs to decide, in a few lines."""
    support = _support()
    now = now or time.time()
    lines = [
        f"🆘 پرونده #{support._number(case)}",
        f"کاربر: {_who(case)} ({_platform(case)})",
        f"وضعیت: {_state(case, now)}",
    ]
    if case.get("opened_at"):
        lines.append(f"باز شده: {support._age(now - float(case['opened_at']))} پیش")
    lines.append(_user_message_line(case))
    lines.append("")
    if case.get("status") == "resolved":
        lines.append("این پرونده بسته شده است.")
    elif case.get("waiting_since"):
        lines.append("کاربر منتظر جواب توست. یکی را انتخاب کن:")
    else:
        lines.append("یکی را انتخاب کن:")
    return "\n".join(lines)


def case_keyboard(
    case: dict, *, with_list: bool = True, with_message: bool = True
) -> InlineKeyboard:
    """
    Buttons of one case.

    «پیام کاربر» is left out right under the forwarded message itself;
    «ردیابی» only when the case belongs to a task (else the trace has nothing).
    """
    number = _support()._number(case)
    extra = []
    if with_message:
        extra.append(InlineButton("👁 پیام کاربر", _data(MESSAGE, number)))
    if case.get("task_uid"):
        extra.append(InlineButton("🧾 ردیابی", _data(TRACE, number)))
    rows: list[list[InlineButton]] = []
    if case.get("status") != "resolved":
        close = (
            InlineButton("🔒 بستن بدون جواب", _data(CLOSE_UNANSWERED, number))
            if case.get("waiting_since")
            else InlineButton("🔒 بستن پرونده", _data(CLOSE, number))
        )
        rows += [[InlineButton("✍️ پاسخ به کاربر", _data(REPLY, number))], [close]]
    if extra:
        rows.append(extra)
    if with_list:
        rows.append([InlineButton("📋 همه‌ی پرونده‌ها", _data(LIST))])
    return InlineKeyboard(rows=rows)


def _case_button(case: dict, now: float) -> InlineButton:
    support = _support()
    mark = "⏳" if case.get("waiting_since") else "✅"
    who = str(case.get("user_label") or case.get("chat_id"))[:24]
    return InlineButton(
        f"{mark} #{support._number(case)} · {who}",
        _data(VIEW, support._number(case)),
    )


def list_text(cases: list[dict], now: float | None = None) -> str:
    now = now or time.time()
    support = _support()
    lines = [f"📋 پرونده‌های باز پشتیبانی ({len(cases)}):"]
    lines.extend(
        f"#{support._number(case)} · {_platform(case)} · {_who(case)}"
        f" · {_state(case, now)}"
        for case in cases
    )
    lines.append("")
    lines.append("برای هر پرونده روی دکمه‌اش بزن.")
    return "\n".join(lines)


def list_keyboard(cases: list[dict], now: float | None = None) -> InlineKeyboard:
    now = now or time.time()
    return InlineKeyboard(
        rows=[[_case_button(case, now)] for case in cases[:MAX_BUTTONS]]
    )


def report_keyboard(cases: list[dict]) -> InlineKeyboard | None:
    """Under the daily report: the cases waiting for an answer, then the list."""
    if not cases:
        return None
    now = time.time()
    waiting = [c for c in cases if c.get("waiting_since")][:REPORT_BUTTONS]
    rows = [[_case_button(case, now)] for case in waiting]
    rows.append([InlineButton("📋 همه‌ی پرونده‌ها", _data(LIST))])
    return InlineKeyboard(rows=rows)


# --- bare commands ---------------------------------------------------------


async def _send_picker(
    renderer: EventRenderer,
    chat_id: int | str,
    cases: list[dict],
    reply_to: int | str | None = None,
) -> None:
    if not cases:
        await renderer.send_text(
            chat_id, "هیچ پرونده‌ی باز پشتیبانی‌ای نیست ✅", reply_to=reply_to
        )
    elif len(cases) == 1:
        await renderer.send_inline_text(
            chat_id, case_card(cases[0]), case_keyboard(cases[0], with_list=False),
            reply_to=reply_to,
        )
    else:
        await renderer.send_inline_text(
            chat_id, list_text(cases), list_keyboard(cases), reply_to=reply_to
        )


async def handle_bare_command(event: MessageEvent, ctx: BotRuntimeContext) -> None:
    """``/cases``, bare ``/close`` and bare ``/trace``: pick a case with buttons."""
    await _send_picker(
        ctx.renderer, event.chat_id, await open_cases(), reply_to=event.message_id
    )


async def send_report(event: MessageEvent, ctx: BotRuntimeContext, body: str) -> None:
    """The daily report as ONE message with the case buttons under it."""
    keyboard = report_keyboard(await open_cases())
    if keyboard is None:
        await ctx.renderer.send_text(event.chat_id, body, reply_to=event.message_id)
    elif len(body) <= REPORT_INLINE_MAX:
        await ctx.renderer.send_inline_text(
            event.chat_id, body, keyboard, reply_to=event.message_id
        )
    else:  # too long for one message: report first, buttons right after
        await ctx.renderer.send_text(event.chat_id, body, reply_to=event.message_id)
        await ctx.renderer.send_inline_text(
            event.chat_id, "پرونده‌های پشتیبانی:", keyboard
        )


# --- buttons ---------------------------------------------------------------


async def _show(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    body: str,
    keyboard: InlineKeyboard | None,
) -> None:
    """Replace the message the button was on; send a new one if that fails."""
    try:
        await ctx.renderer.edit_message(
            event.chat_id, event.message_id, body, keyboard or InlineKeyboard()
        )
    except Exception:
        logger.debug("support panel: edit failed, sending instead", exc_info=True)
        if keyboard is None:
            await ctx.renderer.send_text(event.chat_id, body)
        else:
            await ctx.renderer.send_inline_text(event.chat_id, body, keyboard)


async def _case_by_number(raw: str) -> dict | None:
    support = _support()
    if not raw.isdecimal():
        return None
    return await support._cases().find_one(
        {"kind": support.SUPPORT_KIND, "number": int(raw)}
    )


async def handle_callback(event: CallbackEvent, ctx: BotRuntimeContext) -> bool:
    """Handle the case buttons; True when the callback was one of ours."""
    data = event.data or ""
    if not data.startswith(CALLBACK):
        return False
    support = _support()
    if not support.is_admin_chat(event.platform, event.chat_id):
        return True  # only the admin chat may act on cases
    action, _, number = data.removeprefix(CALLBACK).partition(":")
    try:
        await _dispatch(event, ctx, action, number)
    except Exception:
        logger.exception("support panel: %s failed", action)
        await support._safe_send(
            ctx.renderer, event.chat_id, "⛔️ این دکمه کار نکرد؛ چند لحظه بعد دوباره امتحان کن."
        )
    return True


async def _dispatch(
    event: CallbackEvent, ctx: BotRuntimeContext, action: str, number: str
) -> None:
    support = _support()
    if action == LIST:
        cases = await open_cases()
        if not cases:
            await _show(event, ctx, "هیچ پرونده‌ی باز پشتیبانی‌ای نیست ✅", None)
        else:
            await _show(event, ctx, list_text(cases), list_keyboard(cases))
        return
    if action == CANCEL:
        await clear_reply_pending(event.platform, ctx.bot_name, event.chat_id)
        await _show(event, ctx, "پاسخ لغو شد.", _back())
        return
    case = await _case_by_number(number)
    if case is None:
        await _show(event, ctx, "این پرونده پیدا نشد.", _back())
        return
    num = support._number(case)
    if action == VIEW:
        await _show(event, ctx, case_card(case), case_keyboard(case))
    elif action == MESSAGE:
        await _show_user_message(event, ctx, case)
    elif action == TRACE:
        from apps.bots.common import trace_view

        handle = str(case.get("task_uid") or f"case:{num}")
        await trace_view.show_trace(
            ctx.renderer, event.chat_id, handle, label=f"پرونده #{num}"
        )
    elif action == REPLY:
        await _start_reply(event, ctx, case)
    elif action in (CLOSE, CLOSE_UNANSWERED):
        if action == CLOSE and case.get("waiting_since"):
            # A stale card: the user wrote again after it was shown.
            await _show(
                event,
                ctx,
                f"⏳ کاربر پرونده #{num} هنوز جواب نگرفته، پس بسته نشد.\n"
                "اول جواب بده، یا «بستن بدون جواب» را بزن.",
                case_keyboard(case),
            )
            return
        result = await support.close_case(event, ctx, case)
        await _show(event, ctx, result, _back())
    else:
        await _show(event, ctx, "این دکمه دیگر معتبر نیست.", _back())


async def _show_user_message(
    event: CallbackEvent, ctx: BotRuntimeContext, case: dict
) -> None:
    """Bring the user's own message (text, voice or file) back into the admin chat."""
    support = _support()
    forward = await support._last_forward(case)
    ids = (forward or {}).get("admin_message_ids") or []
    source = (forward or {}).get("admin_chat_id")
    copy = getattr(ctx.renderer, "copy_message", None)
    if ids and source and copy is not None and str(source) == str(event.chat_id):
        try:
            await copy(event.chat_id, ids[0], event.chat_id, reply_to=event.message_id)
            return
        except Exception:
            logger.info("support panel: copy failed", exc_info=True)
    body = str(case.get("last_user_text") or "").strip()
    await ctx.renderer.send_text(
        event.chat_id,
        f"پیام کاربر:\n{html.escape(body)}" if body else "پیام کاربر دیگر در دسترس نیست.",
        reply_to=event.message_id,
    )


async def _start_reply(
    event: CallbackEvent, ctx: BotRuntimeContext, case: dict
) -> None:
    num = _support()._number(case)
    if case.get("status") == "resolved":
        await _show(
            event, ctx, f"پرونده #{num} بسته شده است؛ پاسخی ارسال نمی‌شود.", _back()
        )
        return
    await _set_reply_pending(event, ctx, case)
    cancel = InlineKeyboard(rows=[[InlineButton("انصراف", _data(CANCEL, num))]])
    await ctx.renderer.send_inline_text(
        event.chat_id,
        f"✍️ پیامت را برای کاربر پرونده #{num} بنویس (متن، ویس، عکس یا فایل).\n"
        "همین که بفرستی، به کاربر می‌رسد.",
        cancel,
    )


def _back() -> InlineKeyboard:
    return InlineKeyboard(rows=[[InlineButton("📋 همه‌ی پرونده‌ها", _data(LIST))]])
