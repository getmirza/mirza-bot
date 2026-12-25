"""
Task file (پرونده): one readable record of a user's task for the admin.

The pieces already live in separate stores: the durable delivery ledger
(``TaskDelivery``), the Redis task timeline, the outbound message audit
(``MessageLog``) and support cases (``FeedbackCase``). This module adds what
was missing — the task's category, its size and its failure reason — to the
ledger row, and joins the pieces into one Persian view that the admin opens
with ``/track <code>``. The code is the tracking code users see in error
messages (last 8 hex digits of the trace id), a full trace id, or a task uid.

Categories and reasons are fixed vocabularies so reports can count them;
only this module turns them into words.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from apps.bots.common.events import MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext

logger = logging.getLogger(__name__)

TEHRAN = ZoneInfo("Asia/Tehran")
MAX_ROWS = 10
QUOTE_CHARS = 200
PROVIDER_ERROR_CHARS = 300

CATEGORY_LABELS: dict[str, str] = {
    "voice_short": "ویس کوتاه",
    "voice_long": "ویس بلند",
    "voice_unknown": "ویس (مدت نامعلوم)",
    "video": "ویدیو",
    "youtube": "یوتیوب",
    "webpage": "صفحهٔ وب",
    "ocr_image": "OCR عکس",
    "ocr_pdf": "OCR پی‌دی‌اف",
    "ocr_other": "فایل دیگر که به OCR رفت",
    "booklet": "جزوهٔ ویس بلند",
    "text_action": "کار روی متن",
    "other": "سایر",
}

# Why a task failed, from the processing service's report.
REASON_LABELS: dict[str, str] = {
    "upstream_credit": "اعتبار سرویس هوش مصنوعی میرزا تمام شده بود",
    "insufficient_quota": "اعتبار کاربر برای این کار کافی نبود",
    "link_access_denied": "سایت اجازهٔ خواندن لینک را نداد",
    "link_login_required": "لینک صفحه‌ی ورود می‌خواست",
    "empty_result": "پردازش تمام شد ولی نتیجه‌ای نداشت",
    "processing_error": "پردازش در سرویس هوش مصنوعی خطا داد",
}

# Why delivering a finished result to the messenger went wrong.
DELIVERY_FAILURE_LABELS: dict[str, str] = {
    "worker_interrupted": "ربات وسط ارسال نتیجه ری‌استارت شد",
    "delivery_deadline": "نتیجه تا پایان مهلت به کاربر نرسید",
    "delivery_unconfirmed": "معلوم نیست نتیجه به کاربر رسید یا نه",
    "FloodWait": "پیام‌رسان ارسال را موقتاً محدود کرد",
    "RetryAfter": "پیام‌رسان ارسال را موقتاً محدود کرد",
}

DELIVERY_STATE_LABELS: dict[str, str] = {
    "pending": "در حال پردازش",
    "sending": "در حال ارسال نتیجه",
    "retry": "ارسال نتیجه نشد؛ دوباره تلاش می‌شود",
    "uncertain": "ارسال نتیجه نامطمئن است؛ در حال بررسی",
    "escalated": "گیر کرده؛ به پشتیبانی ارجاع شد",
    "delivered": "تحویل شد",
    "chained": "به مرحلهٔ بعد رفت",
}

PLATFORM_LABELS = {"telegram": "تلگرام", "bale": "بله"}

_IMAGE_EXTENSIONS = frozenset({
    "jpg", "jpeg", "png", "webp", "heic", "heif", "bmp", "gif", "tif", "tiff",
})  # fmt: skip
_HEX_CODE_RE = re.compile(r"[0-9a-f]{8,32}")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?]+)\?\S*")


# ------------------------------------------------------------ classification


def _duration(meta: dict) -> float:
    from apps.bots.common.auto_structure import numeric_seconds

    return numeric_seconds(meta.get("audio_duration_seconds"))


def task_category(task_type: str, meta: dict) -> str:
    """Return the fixed category code of a task from its type and routing meta."""
    from apps.bots.common.auto_structure import is_long

    content_type = str(meta.get("content_type") or "")
    if task_type == "promptic":
        return "booklet" if meta.get("auto_structured") else "text_action"
    if task_type == "transcribe":
        if content_type == "video":
            return "video"
        duration = _duration(meta)
        if not duration:
            return "voice_unknown"
        return "voice_long" if is_long("voice", duration) else "voice_short"
    if task_type == "ocr":
        source = str(meta.get("source_type") or "").lower()
        if source == "pdf" or source.endswith("/pdf"):
            return "ocr_pdf"
        if (
            source in _IMAGE_EXTENSIONS
            or source.startswith("image/")
            or content_type in {"photo", "image"}
        ):
            return "ocr_image"
        return "ocr_other"
    if task_type in {"youtube", "webpage"}:
        return task_type
    return "other"


def task_size(meta: dict) -> dict:
    """Return the measurable size of a task (duration, source kind)."""
    size: dict[str, object] = {}
    if duration := _duration(meta):
        size["duration_seconds"] = round(duration)
    if source := meta.get("source_type"):
        size["source_type"] = str(source)
    return size


def ledger_fields(task_type: str, meta: dict) -> dict:
    """
    Category and size for a new ledger row.

    The task file is observability: a bug here must never stop a task from
    being registered, so any error leaves the fields empty.
    """
    try:
        return {"category": task_category(task_type, meta), "size": task_size(meta)}
    except Exception:
        logger.warning("task case classification failed", exc_info=True)
        return {}


def completion_fields(task_type: str, meta: dict, provider_meta: dict | None) -> dict:
    """
    Ledger fields to set when the processing result arrives.

    The messenger often does not report the length of an audio file; the
    processing service does. When it does, the category is recomputed.
    Never raises, for the same reason as ``ledger_fields``.
    """
    from apps.bots.common.auto_structure import audio_duration_seconds

    try:
        duration = audio_duration_seconds(provider_meta=provider_meta, meta=meta)
        if not duration:
            return {}
        measured = {**meta, "audio_duration_seconds": duration}
        return {
            "size.duration_seconds": round(duration),
            "category": task_category(task_type, measured),
        }
    except Exception:
        logger.warning("task case completion fields failed", exc_info=True)
        return {}


async def note_failure(task_uid: str, reason: str, raw_error: str) -> None:
    """Record why a task failed; never raises."""
    from apps.ai import delivery_ledger

    empty = raw_error.strip() == "completed_without_result"
    # Provider reports can carry signed URLs; keep the address, drop the query.
    report = _URL_QUERY_RE.sub(r"\1?…", raw_error.strip())
    fields: dict[str, object] = {
        "failure_reason": "empty_result" if empty else reason,
        "provider_error": report[:PROVIDER_ERROR_CHARS] or None,
    }
    if empty:
        fields["result_empty"] = True
    try:
        await delivery_ledger.collection().update_one(
            {"task_uid": task_uid}, {"$set": fields}
        )
    except Exception:
        logger.warning("task case failure note failed for %s", task_uid, exc_info=True)


# ------------------------------------------------------------------ lookup


async def find_rows(code: str) -> list[dict]:
    """
    Find the ledger rows of a task by tracking code, trace id or task uid.

    A tracking code matches every task of that request, so a long voice and
    its follow-up notes task come back together, oldest first.
    """
    from apps.ai import delivery_ledger

    code = code.strip().lower()
    if not code:
        return []
    collection = delivery_ledger.collection()
    rows: dict[str, dict] = {}
    if row := await collection.find_one({"task_uid": code}):
        rows[row["task_uid"]] = row
        trace = str((row.get("meta_data") or {}).get("trace_id") or "")
    else:
        trace = code
    hex_code = trace.replace("-", "")
    if _HEX_CODE_RE.fullmatch(hex_code) and len(hex_code) >= 8:
        query = (
            {"meta_data.trace_id": trace}
            if len(hex_code) == 32
            else {"meta_data.trace_id": {"$regex": f"{re.escape(hex_code[-8:])}$"}}
        )
        async for row in collection.find(query).limit(MAX_ROWS):
            rows[row["task_uid"]] = row
    if rows:
        async for row in collection.find({
            "meta_data.task_uid": {"$in": list(rows)}
        }).limit(MAX_ROWS):
            rows.setdefault(row["task_uid"], row)
    return sorted(rows.values(), key=lambda row: float(row.get("submitted_at") or 0))[
        :MAX_ROWS
    ]


async def _outbound_messages(task_uids: list[str]) -> list[dict]:
    from apps.bots.common.models import MessageLog

    cursor = MessageLog.get_pymongo_collection().find({
        "task_uid": {"$in": task_uids},
        "direction": "outbound",
    })
    messages = await cursor.to_list(length=50)
    return sorted(messages, key=lambda message: _as_utc(message.get("created_at")))


async def _inbound_message(meta: dict) -> dict | None:
    from apps.bots.common.models import MessageLog

    message_id = meta.get("reply_to_message_id")
    if message_id in (None, "") or meta.get("chat_id") in (None, ""):
        return None
    return await MessageLog.get_pymongo_collection().find_one({
        "direction": "inbound",
        "chat_id": str(meta.get("chat_id")),
        "message_id": str(message_id),
        "platform": meta.get("platform", "telegram"),
    })


async def _support_cases(task_uids: list[str]) -> list[dict]:
    from apps.bots.common import feedback_cases

    cursor = feedback_cases.collection().find({"task_uid": {"$in": task_uids}})
    return await cursor.to_list(length=20)


async def build_case(code: str) -> dict | None:
    """Join every store's view of one request; None when nothing matches."""
    from apps.ai.task_lifecycle import read_timeline

    rows = await find_rows(code)
    if not rows:
        return None
    task_uids = [row["task_uid"] for row in rows]
    first_meta = rows[0].get("meta_data") or {}
    return {
        "code": code.strip(),
        "rows": rows,
        "timelines": {uid: await read_timeline(uid) for uid in task_uids},
        "inbound": await _inbound_message(first_meta),
        "outbound": await _outbound_messages(task_uids),
        "support": await _support_cases(task_uids),
    }


# ------------------------------------------------------------------ render


def _as_utc(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return datetime.fromtimestamp(float(value), UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return datetime.min.replace(tzinfo=UTC)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return datetime.min.replace(tzinfo=UTC)


def _clock(value: object) -> str:
    moment = _as_utc(value)
    if moment.year < 2000:
        return "—"
    return moment.astimezone(TEHRAN).strftime("%m-%d %H:%M:%S")


def _span(seconds: float) -> str:
    seconds = max(0, round(seconds))
    minutes, rest = divmod(seconds, 60)
    if not minutes:
        return f"{rest} ثانیه"
    if not rest:
        return f"{minutes} دقیقه"
    return f"{minutes} دقیقه و {rest} ثانیه"


def _quote(value: object) -> str:
    content = " ".join(str(value or "").split())
    if len(content) > QUOTE_CHARS:
        content = content[:QUOTE_CHARS] + "…"
    return f"«{html.escape(content)}»"


def status_line(row: dict) -> str:
    """One-line Persian status of a ledger row, failure reason first."""
    if row.get("result_empty"):
        return "⚠️ تمام شد ولی نتیجه خالی بود؛ به کاربر خبر داده شد"
    if reason := row.get("failure_reason"):
        label = REASON_LABELS.get(str(reason), str(reason))
        notified = "؛ به کاربر خبر داده شد" if row.get("message_ids") else ""
        return f"⛔️ ناموفق: {label}{notified}"
    if row.get("processing_state") == "timeout":
        return "⏳ گیر کرده: پردازش از مهلت گذشت"
    state = str(row.get("delivery_state") or "")
    label = DELIVERY_STATE_LABELS.get(state, state or "نامعلوم")
    icon = {"delivered": "✅", "escalated": "⏳", "chained": "➡️"}.get(state, "🔄")
    failure = row.get("failure_type")
    if failure and state != "delivered":
        detail = DELIVERY_FAILURE_LABELS.get(str(failure), f"خطای ارسال ({failure})")
        return f"{icon} {label}: {detail}"
    return f"{icon} {label}"


def _kind_line(row: dict) -> str:
    category = str(row.get("category") or "")
    parts = [CATEGORY_LABELS.get(category, category or "نامعلوم")]
    size = row.get("size") or {}
    if seconds := size.get("duration_seconds"):
        parts.append(_span(float(seconds)))
    if source := size.get("source_type"):
        parts.append(html.escape(str(source)))
    return " · ".join(parts)


def _caption_line(meta: dict) -> str:
    if prompt := meta.get("user_prompt"):
        return f"کپشن: {_quote(prompt)} (دستور؛ به هوش مصنوعی رفت)"
    if caption := meta.get("caption_metadata"):
        return f"کپشن: {_quote(caption)} (فقط توضیح؛ کار پایه انجام شد)"
    return "کپشن: ندارد"


def _times_lines(row: dict, timeline: dict[str, str]) -> list[str]:
    meta = row.get("meta_data") or {}
    received = timeline.get("ingress_utc") or meta.get("ingress_at")
    submitted = timeline.get("submitted_utc") or row.get("submitted_at")
    finished = timeline.get("terminal_utc")
    lines = [
        f"• دریافت: {_clock(received)}",
        f"• ارسال برای پردازش: {_clock(submitted)}",
    ]
    if finished:
        start = _as_utc(received or submitted)
        took = (_as_utc(finished) - start).total_seconds()
        span = f" ({_span(took)} از دریافت)" if start.year >= 2000 else ""
        lines.append(f"• پایان: {_clock(finished)}{span}")
    return lines


def render_case(case: dict) -> str:
    """Render a joined task file as Persian text for the admin chat (HTML-safe)."""
    rows: list[dict] = case["rows"]
    first = rows[0]
    meta = first.get("meta_data") or {}
    trace = str(meta.get("trace_id") or "")
    platform = str(meta.get("platform") or "telegram")
    channel = PLATFORM_LABELS.get(platform, html.escape(platform))
    user = html.escape(str(first.get("user_id") or "—"))
    lines = [
        "📁 پروندهٔ کار",
        f"کد پیگیری: {html.escape(trace.replace('-', '')[-8:] or case['code'])}",
        f"کانال: {channel} · کاربر: {user}",
        _caption_line(meta),
    ]
    if inbound := case.get("inbound"):
        lines.append(f"پیام کاربر: {_quote(inbound.get('content'))}")
    for index, row in enumerate(rows, start=1):
        timeline = case["timelines"].get(row["task_uid"], {})
        header = f"— کار {index} از {len(rows)}" if len(rows) > 1 else "—"
        lines += [
            "",
            f"{header}: {_kind_line(row)}",
            f"وضعیت: {status_line(row)}",
            *_times_lines(row, timeline),
        ]
        if error := row.get("provider_error"):
            lines.append(f"گزارش فنی سرویس: {html.escape(str(error))}")
    outbound = case.get("outbound") or []
    lines += ["", "پیام‌هایی که کاربر دید:"]
    if outbound:
        lines += [
            f"• {_clock(message.get('created_at'))} {_quote(message.get('content'))}"
            for message in outbound
        ]
    else:
        lines.append("• هیچ پیامی برای این کار ثبت نشده است")
    if support := case.get("support"):
        lines += ["", "پرونده‌های پشتیبانی:"]
        for item in support:
            kind = html.escape(str(item.get("kind")))
            status = html.escape(str(item.get("status")))
            lines.append(f"• {kind}: {status}")
    lines += [
        "",
        "شناسهٔ فنی:",
        *(f"• {html.escape(row['task_uid'])}" for row in rows),
    ]
    if trace:
        lines.append(f"• trace {html.escape(trace)}")
    return "\n".join(lines)


# ----------------------------------------------------------------- command


async def handle_track_command(
    event: MessageEvent, ctx: BotRuntimeContext, text_value: str
) -> bool:
    """Admin ``/track <code>``; non-admin chats fall through."""
    from apps.bots.common.support import is_admin_chat
    from apps.bots.common.text_limits import split_for_limit

    if not is_admin_chat(event.platform, event.chat_id):
        return False
    parts = text_value.split()
    if len(parts) < 2:
        reply = (
            "استفاده: /track کد_پیگیری\n"
            "کد پیگیری همان ۸ حرفی است که در پیام خطای کاربر آمده؛ "
            "شناسهٔ کار یا trace کامل هم پذیرفته می‌شود."
        )
    else:
        try:
            case = await build_case(parts[1])
        except Exception:
            logger.exception("task case lookup failed for %s", parts[1])
            reply = "⛔️ خواندن پرونده خطا داد. جزئیات در لاگ ربات است."
        else:
            reply = (
                render_case(case)
                if case
                else f"پرونده‌ای با کد {html.escape(parts[1])} پیدا نشد."
            )
    for chunk in split_for_limit(reply):
        await ctx.renderer.send_text(event.chat_id, chunk, reply_to=event.message_id)
    return True
