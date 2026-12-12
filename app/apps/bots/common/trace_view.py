"""
``/trace`` in the admin chat: one request's file, step by step.

Thin over the event log in ai-toolkit (``GET /trace/resolve`` and
``GET /trace/{id}``): this module only finds the handle, asks the log and
prints the answer in Persian. Any handle works -- the 8-character code users
see (``کد پیگیری``), a trace id, a task uid, a purchase uid, a support case
number, ``chat:message`` -- or ``/trace`` as a reply to an alert, a forwarded
failure notice or a case header.
"""

from __future__ import annotations

import html
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from apps.ai import request_events
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext, EventRenderer
from server.config import Settings
from utils.clients.toolkit import toolkit_client

logger = logging.getLogger(__name__)

SHOW_CALLBACK = "trace:show:"
MAX_LINES = 45
_TEHRAN = timezone(timedelta(hours=3, minutes=30))
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CODE = re.compile(r"(?:کد پیگیری|Reference|trace|/trace)[\s_]*[:：]?\s*([0-9a-fA-F]{8})\b")
_TASK = re.compile(r"(?:task|uid)\s*[:=]\s*([0-9a-f-]{36})")
_STATUS = {"ok": "✅", "fail": "❌", "start": "▶️", "skip": "⏭", "info": "•"}
_SERVICE = {"bot": "ربات", "ai-toolkit": "هوش", "shop": "فروشگاه"}


def handle_from_text(value: str) -> str | None:
    """Pull a trace handle out of an alert, a failure notice or a forward."""
    for pattern in (_UUID, _CODE, _TASK):
        if match := pattern.search(value or ""):
            return match.group(1) if pattern.groups else match.group(0)
    return None


async def _get(path: str, **params: str) -> dict:
    async with toolkit_client(request_timeout=10.0) as client:
        response = await client.get(
            path,
            params=params or None,
            headers={"X-Mirza-Events-Key": str(Settings.mirza_events_api_key)},
        )
        response.raise_for_status()
        return response.json()


async def resolve(handle: str) -> list[str]:
    """
    Trace ids for any handle (newest request last).

    A UUID is first looked up as a task (task uids are UUIDs too), then
    taken as the trace id itself.
    """
    if _UUID.fullmatch(handle.lower()):
        data = await _get("/trace/resolve", handle=f"task:{handle.lower()}")
        if found := list(data.get("trace_ids") or []):
            return found
    data = await _get("/trace/resolve", handle=handle)
    return list(data.get("trace_ids") or [])


async def events(trace_id: str) -> list[dict]:
    """Events of the trace and the traces it started."""
    data = await _get(f"/trace/{trace_id}", format="json")
    return list(data.get("events") or [])


def _ts(value: str | datetime) -> datetime:
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _seconds(value: float) -> str:
    if value < 1:
        return f"{value * 1000:.0f}ms"
    if value < 90:
        return f"{value:.1f}s"
    return f"{value / 60:.1f}m"


def _outcome(rows: list[dict]) -> str:
    steps = [(r["step"], r["status"]) for r in rows]
    if any(s == "task.failed" for s, _ in steps):
        reason = next(
            (r.get("detail") for r in rows if r["step"] == "task.failed"), ""
        )
        return f"❌ ناموفق ({html.escape(str(reason or '-'))})"
    if any(s.startswith("delivery.") and st == "fail" for s, st in steps):
        return "❌ به کاربر نرسید"
    if any(s == "message.out" and st == "fail" for s, st in steps):
        return "❌ کاربر پیام خطا دید"
    if any(s == "delivery.done" and st == "ok" for s, st in steps):
        return "✅ نتیجه تحویل شد"
    if any(s.endswith(".done") and st == "fail" for s, st in steps):
        return "❌ پردازش شکست خورد"
    if any(s.startswith("task.submitted") for s, _ in steps):
        return "⏳ هنوز در جریان (تحویلی ثبت نشده)"
    if any(s == "message.out" for s, _ in steps):
        return "✅ جواب داده شد"
    return "⏳ بدون پاسخ ثبت‌شده"


def origin_message(rows: list[dict]) -> tuple[str, str, str, str] | None:
    """The user's first message of the request (platform, bot, chat, id)."""
    for row in rows:
        if row["step"] == "message.in" or row["step"].startswith("button."):
            for ref in row.get("refs") or []:
                if parsed := request_events.parse_msg_ref(ref):
                    return parsed
    return None


def render(trace_id: str, rows: list[dict]) -> str:
    """Persian file of one request: header, then one line per step."""
    code = trace_id.replace("-", "")[-8:]
    if not rows:
        return f"برای <code>{code}</code> هنوز رویدادی ثبت نشده (یا بیشتر از ۱۴ روز گذشته)."
    start, end = _ts(rows[0]["ts"]), _ts(rows[-1]["ts"])
    first = next((r for r in rows if r["step"] == "message.in"), None)
    kind = (first or {}).get("detail") or next(
        (r["step"].removeprefix("task.submitted.") for r in rows
         if r["step"].startswith("task.submitted")), "-"
    )  # fmt: skip
    chat = next(
        (ref for r in rows for ref in r.get("refs") or [] if ref.startswith("chat:")),
        "-",
    )
    models = Counter(
        r["model"] for r in rows if r["step"] == "llm.call" and r.get("model")
    )
    llm_cost = sum(r.get("cost") or 0 for r in rows if r["step"] == "llm.call")
    coins = sum(r.get("cost") or 0 for r in rows if r["step"] == "billing.meter")
    fallbacks = [
        r.get("detail") or ""
        for r in rows
        if r["step"] == "llm.chain" and "skipped=-" not in (r.get("detail") or "")
    ]
    clients = {r.get("client") for r in rows if r.get("client")} - {"bot"}
    header = [
        f"🧾 <b>پرونده‌ی درخواست</b> <code>{code}</code>",
        f"نوع: {html.escape(str(kind))}"
        + (f" · از: {', '.join(sorted(clients))}" if clients else ""),
        f"کاربر: <code>{html.escape(chat.removeprefix('chat:'))}</code>",
        f"زمان: {start.astimezone(_TEHRAN):%m-%d %H:%M:%S} تهران · "
        f"مدت کل: {_seconds((end - start).total_seconds())}",
        f"نتیجه: {_outcome(rows)}",
        f"بستن به‌عنوان ناموفق: /fail_{code}",
    ]
    if coins or llm_cost:
        header.append(
            f"هزینه: {coins:g} سکه" + (f" · مدل‌ها ${llm_cost:.4f}" if llm_cost else "")
        )
    if models:
        header.append(
            "مدل: " + ", ".join(f"{html.escape(m)}×{n}" for m, n in models.items())
        )
    if fallbacks:
        header.append(f"جایگزینی مدل: {len(fallbacks)} بار")
    lines = []
    for row in rows:
        at = _ts(row["ts"])
        child = "↳ " if row["trace_id"] != trace_id else ""
        took = f" {_seconds(row['duration_ms'] / 1000)}" if row.get("duration_ms") else ""
        note = f" — {html.escape(str(row['detail'])[:80])}" if row.get("detail") else ""
        model = f" [{html.escape(row['model'])}]" if row.get("model") else ""
        lines.append(
            f"{_STATUS.get(row['status'], '•')} +{_seconds((at - start).total_seconds())} "
            f"{child}{_SERVICE.get(row['service'], row['service'])} "
            f"<code>{html.escape(row['step'])}</code>{took}{model}{note}"
        )
    if len(lines) > MAX_LINES:
        hidden = len(lines) - MAX_LINES
        lines = lines[: MAX_LINES // 2] + [f"… {hidden} مرحله‌ی دیگر …"] + lines[-MAX_LINES // 2 :]
    return "\n".join(header) + "\n\n" + "\n".join(lines)


async def _handle_from_reply(event: MessageEvent) -> str | None:
    """Find the handle in the message the admin replied to."""
    from apps.bots.common.models import MessageLog
    from apps.bots.common import support

    if event.reply_to is None:
        return None
    case = await support._case_for_admin_reply(event, event.reply_to.message_id)
    if case and case.get("trace_id"):
        return str(case["trace_id"])
    row = await MessageLog.get_pymongo_collection().find_one(
        {"chat_id": str(event.chat_id), "message_id": str(event.reply_to.message_id)}
    )
    return handle_from_text(str((row or {}).get("content") or ""))


async def handle_command(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str
) -> None:
    """Answer ``/trace <handle>`` (or ``/trace`` as a reply) in the admin chat."""
    parts = text_value.split(maxsplit=1)
    handle = parts[1].strip() if len(parts) > 1 else await _handle_from_reply(event)
    if not handle:
        await ctx.renderer.send_text(
            event.chat_id,
            "استفاده: /trace کد پیگیری، شماره‌ی تسک، شماره‌ی پرونده یا شماره‌ی خرید\n"
            "یا /trace را روی گزارش خطا، پیام فورواردشده‌ی کاربر یا سربرگ پرونده ریپلای کن.",
            reply_to=event.message_id,
        )
        return
    await show_trace(ctx.renderer, event.chat_id, handle, reply_to=event.message_id)


async def show_trace(
    renderer: EventRenderer,
    chat_id: int | str,
    handle: str,
    *,
    reply_to: int | str | None = None,
    label: str | None = None,
) -> None:
    """Look *handle* up in the event log and send its file to *chat_id*."""
    from apps.bots.common import keyboards as kb

    try:
        traces = await resolve(handle)
        rows = await events(traces[-1]) if traces else []
    except Exception as exc:
        logger.warning("trace lookup failed for %s", handle, exc_info=True)
        await renderer.send_text(
            chat_id,
            f"دفتر رویدادها جواب نداد ({type(exc).__name__}). "
            "چند لحظه بعد دوباره امتحان کن.",
            reply_to=reply_to,
        )
        return
    if not traces:
        await renderer.send_text(
            chat_id,
            f"برای «{html.escape(label or handle)}» درخواستی در ۱۴ روز اخیر پیدا نشد.",
            reply_to=reply_to,
        )
        return
    body = render(traces[-1], rows)
    if len(traces) > 1:
        body += f"\n\n({len(traces)} درخواست با این شناسه؛ آخرینش نشان داده شد)"
    origin = origin_message(rows)
    if origin is None:
        await renderer.send_text(chat_id, body[:4000], reply_to=reply_to)
        return
    platform, _bot, chat, message = origin
    button = kb.InlineButton(
        "نمایش پیام اصلی",
        callback_data=f"{SHOW_CALLBACK}{platform[:1]}:{chat}:{message}",
    )
    await renderer.send_inline_text(
        chat_id,
        body[:4000],
        kb.InlineKeyboard(rows=[[button]]),
        reply_to=reply_to,
    )


async def handle_callback(event: CallbackEvent, ctx: BotRuntimeContext) -> bool:
    """«نمایش پیام اصلی»: copy the user's message into the admin chat, on demand."""
    from apps.bots.common import support

    data = event.data or ""
    if not data.startswith(SHOW_CALLBACK):
        return False
    if not support.is_admin_chat(event.platform, event.chat_id):
        return True  # only the admin chat may open a user's message
    try:
        short, chat, message = data.removeprefix(SHOW_CALLBACK).split(":", 2)
    except ValueError:
        return True
    platform = {"t": "telegram", "b": "bale"}.get(short, short)
    copy = getattr(ctx.renderer, "copy_message", None)
    if platform != event.platform or copy is None:
        await ctx.renderer.send_text(
            event.chat_id,
            f"پیام اصلی در {platform} است: <code>{chat}/{message}</code>",
        )
        return True
    try:
        await copy(chat, message, event.chat_id, reply_to=event.message_id)
    except Exception as exc:
        await ctx.renderer.send_text(
            event.chat_id,
            f"پیام اصلی در دسترس نیست ({type(exc).__name__}); "
            "شاید کاربر پاکش کرده یا ربات دیگر به آن چت دسترسی ندارد.",
            reply_to=event.message_id,
        )
    return True
