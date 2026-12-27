"""
The admin's daily report: what users lived through, not only how it ended.

``gather`` reads the facts (requests and their timing, tasks, purchases,
support cases); ``compose`` turns them into a short Persian message. Each
line is something to act on or a number that says whether users are served.
Nothing is shown just because it exists: zero lines are left out.
"""

from __future__ import annotations

import logging
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

TEHRAN = timezone(timedelta(hours=3, minutes=30))
# A first real answer slower than this is "slow" (files take real work).
SLOW_FILE_SECONDS = 10 * 60
SLOW_TEXT_SECONDS = 2 * 60
MAX_PROBLEMS = 8
_FILE_TYPES = {"voice", "audio", "video", "document", "photo", "image"}
_PLATFORM_FA = {"telegram": "تلگرام", "bale": "بله"}
_REASON_FA = {
    "processing_error": "خطای پردازش",
    "processing_error:completed_without_result": "نتیجه‌ی خالی",
    "processing_error:no_speech": "فایل صدایی نداشت",
    "insufficient_quota": "اعتبار کافی نبود",
    "upstream_credit": "اعتبار سرویس مدل تمام شد",
    "link_access_denied": "لینک باز نشد",
    "link_login_required": "لینک ورود می‌خواست",
}
# Reminders to quiet users (bots/common/outreach.py): where they had stopped,
# and what they answered with one tap.
_STAGE_FA = {
    "silent": "چیزی نفرستاده بود",
    "served": "نتیجه گرفته بود",
    "wall": "اعتبارش تمام شده بود",
    "quiet": "سابقه‌اش معلوم نیست",
}
_WHY_FA = {
    "quality": "نتیجه خوب نبود",
    "price": "گران بود",
    "confused": "نفهمید چطور کار می‌کند",
    "no_need": "فعلاً لازم ندارد",
    "other_tool": "ابزار دیگری دارد",
    "mute": "پیام نده",
}


@dataclass
class Facts:
    """Everything the report says, gathered once."""

    hours: int
    requests: list[dict[str, Any]]
    feedback: list[dict[str, Any]]
    active_users: int
    new_users: int = 0
    admin_chats: set[str] = field(default_factory=set)
    tasks_total: int = 0
    tasks_failed: Counter = field(default_factory=Counter)
    tasks_undelivered: int = 0
    tasks_resubmitted: int = 0
    purchase_links: int = 0
    purchase_errors: int = 0
    support_waiting: list[dict[str, Any]] = field(default_factory=list)
    trace_codes: dict[str, str] = field(default_factory=dict)
    total_users: int | None = None
    outcomes: Counter = field(default_factory=Counter)
    friction: list[tuple[str, str]] = field(default_factory=list)  # user, reason
    reminders: dict[str, Any] = field(default_factory=dict)  # outreach.summary
    now: datetime = field(default_factory=lambda: datetime.now(UTC))


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = int(seconds)
    if seconds < 1:
        return "کمتر از ۱ ثانیه"
    if seconds < 60:
        return f"{seconds} ثانیه"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} دقیقه"
    return f"{minutes // 60} ساعت و {minutes % 60} دقیقه"


def _is_file(item: dict[str, Any]) -> bool:
    return str(item.get("content_type") or "text") in _FILE_TYPES


def is_slow(item: dict[str, Any]) -> bool:
    """Tell whether the first real answer was slower than its kind allows."""
    seconds = item.get("answer_seconds")
    limit = SLOW_FILE_SECONDS if _is_file(item) else SLOW_TEXT_SECONDS
    return seconds is not None and seconds > limit


def request_key(item: dict[str, Any]) -> str:
    """Stable key of one user request (platform, chat, message)."""
    return f"{item.get('platform')}:{item.get('chat_id')}:{item.get('message_id')}"


def _who(item: dict[str, Any], facts: Facts) -> str:
    if str(item.get("chat_id")) in facts.admin_chats:
        return "ادمین"
    if item.get("username"):
        return f"@{item['username']}"
    return str(item.get("first_name") or item.get("chat_id") or "?")


def _what(item: dict[str, Any]) -> str:
    kind = str(item.get("content_type") or "text")
    hint = str(item.get("file_name") or item.get("preview") or "")
    if "." in hint and kind in _FILE_TYPES:
        return f"{kind} .{hint.rsplit('.', 1)[-1][:6].lower()}"
    return kind if kind != "text" else (hint[:30] or "متن")


def problem_of(item: dict[str, Any]) -> tuple[int, str] | None:
    """Return (severity, why) for a request the user had trouble with, else None."""
    state = item.get("state")
    if state == "unmet_silence":
        return 0, "هیچ جوابی نگرفت"
    if state == "unmet_failed":
        return 0, "فقط پیام خطا گرفت"
    if state == "unmet_stuck":
        return 0, "هنوز منتظر است"
    if item.get("saw_error"):
        return 1, "اول خطا دید، بعد جواب گرفت"
    if is_slow(item):
        return 2, "دیر جواب گرفت"
    if item.get("delay_notice"):
        return 3, "پیام «بیشتر از معمول طول کشیده» گرفت"
    return None


def verdict(facts: Facts) -> str:
    """Return one line that says whether today was fine."""
    problems = [p for p in (problem_of(i) for i in facts.requests) if p]
    open_needs = sum(1 for sev, _ in problems if sev == 0)
    if open_needs or facts.tasks_undelivered:
        return "🔴 کاربر بی‌جواب داریم"
    if (
        problems
        or sum(facts.tasks_failed.values())
        or facts.purchase_errors
        or facts.outcomes["not_served"]
    ):
        return "🟡 همه جواب گرفتند، ولی بعضی‌ها اذیت شدند"
    if not facts.requests:
        return "⚪️ درخواستی نبود"
    return "🟢 همه به‌موقع جواب گرفتند"


def _activity_lines(facts: Facts) -> list[str]:
    users = f"👥 {facts.active_users} کاربر فعال"
    if facts.new_users:
        users += f" ({facts.new_users} تازه‌وارد)"
    users += f" · {len(facts.requests)} درخواست"
    admin = sum(1 for i in facts.requests if str(i.get("chat_id")) in facts.admin_chats)
    if admin:
        users += f" (شامل {admin} تست ادمین)"
    lines = [users]
    timed = [
        i["answer_seconds"]
        for i in facts.requests
        if i.get("answer_seconds") is not None
    ]
    if timed:
        on_time = sum(
            1
            for i in facts.requests
            if i.get("answer_seconds") is not None and not is_slow(i)
        )
        lines.append(
            f"⏱ زمان رسیدن جواب: معمولاً {_duration(statistics.median(timed))}"
            f" · کندترین {_duration(max(timed))}"
        )
        lines.append(f"✅ به‌موقع: {on_time} از {len(facts.requests)}")
    return lines


def _problem_line(why: str, item: dict[str, Any], facts: Facts) -> str:
    took = item.get("answer_seconds") or item.get("age_seconds")
    code = facts.trace_codes.get(request_key(item))
    platform = str(item.get("platform"))
    return (
        f"• {why} — {_duration(took)} — {_PLATFORM_FA.get(platform, platform)}"
        f" {_who(item, facts)} — {_what(item)}" + (f" — /trace_{code}" if code else "")
    )


def _problem_lines(facts: Facts) -> list[str]:
    found = []
    for item in facts.requests:
        if problem := problem_of(item):
            took = item.get("answer_seconds") or item.get("age_seconds") or 0
            found.append((problem[0], -took, problem[1], item))
    if not found:
        return []
    found.sort(key=lambda entry: (entry[0], entry[1]))
    lines = ["", f"⚠️ جاهایی که کاربر اذیت شد ({len(found)}):"]
    lines += [
        _problem_line(why, item, facts) for _s, _t, why, item in found[:MAX_PROBLEMS]
    ]
    if len(found) > MAX_PROBLEMS:
        lines.append(f"  … و {len(found) - MAX_PROBLEMS} مورد دیگر")
    return lines


def _outcome_lines(facts: Facts) -> list[str]:
    """Did users get what they came for, as judged by apps.ai.friction."""
    judged = sum(facts.outcomes.values()) - facts.outcomes["unclear"]
    if not judged:
        # Said aloud on purpose: with requests but no verdict, the judge is down.
        return ["", "🧭 هیچ گفت‌وگویی سنجیده نشد"] if facts.requests else []
    lines = [
        "",
        (
            f"🧭 از {judged} گفت‌وگو: {facts.outcomes['served']} به نتیجه رسید"
            f" · {facts.outcomes['partly']} با دردسر"
            f" · {facts.outcomes['not_served']} نرسید"
        ),
    ]
    lines += [f"• {who}: {why}" for who, why in facts.friction[:MAX_PROBLEMS]]
    if len(facts.friction) > MAX_PROBLEMS:
        lines.append(f"  … و {len(facts.friction) - MAX_PROBLEMS} مورد دیگر")
    return lines


def _task_lines(facts: Facts) -> list[str]:
    failed = sum(facts.tasks_failed.values())
    if not (failed or facts.tasks_undelivered or facts.tasks_resubmitted):
        return []
    bits = [f"{facts.tasks_total} کار"] if facts.tasks_total else []
    if failed:
        reasons = "، ".join(
            f"{_REASON_FA.get(reason, reason)} ×{count}"
            for reason, count in facts.tasks_failed.most_common(3)
        )
        bits.append(f"{failed} ناموفق ({reasons})")
    if facts.tasks_undelivered:
        bits.append(f"{facts.tasks_undelivered} به کاربر نرسید")
    if facts.tasks_resubmitted:
        bits.append(f"{facts.tasks_resubmitted} گم شد و دوباره فرستاده شد")
    return ["", "🧾 کارها: " + " · ".join(bits)]


def _money_and_people_lines(facts: Facts) -> list[str]:
    lines = []
    if facts.purchase_links or facts.purchase_errors:
        bits = [f"{facts.purchase_links} لینک پرداخت ساخته شد"]
        if facts.purchase_errors:
            bits.append(f"{facts.purchase_errors} بار خرید خطا داد")
        lines.append("💳 خرید: " + " · ".join(bits))
    if facts.support_waiting:
        oldest = max(c.get("waiting_seconds") or 0 for c in facts.support_waiting)
        lines.append(
            f"💬 پشتیبانی: {len(facts.support_waiting)} پرونده منتظر جواب تو"
            f" (قدیمی‌ترین {_duration(oldest)}) — /cases"
        )
    said = [f for f in facts.feedback if str(f.get("chat_id")) not in facts.admin_chats]
    if said:
        lines.append(f"🗣 حرف کاربرها ({len(said)}):")
        for item in said[:5]:
            who = (
                f"@{item['username']}"
                if item.get("username")
                else item.get("first_name") or item.get("chat_id")
            )
            lines.append(f"  • {who}: {item.get('preview') or ''}")
    return lines


def _reminder_lines(facts: Facts) -> list[str]:
    """Reminders to quiet users: how many went, who came back, what they said."""
    told = facts.reminders
    sent, reasons = Counter(told.get("sent")), Counter(told.get("reasons"))
    returned = told.get("returned") or 0
    if not (sent or reasons or returned):
        return []
    bits = []
    if sent:
        stages = "، ".join(
            f"{_STAGE_FA.get(stage, stage)} ×{count}"
            for stage, count in sent.most_common()
        )
        bits.append(f"{sum(sent.values())} فرستاده شد ({stages})")
    if returned:
        bits.append(f"{returned} نفر دوباره کار فرستادند")
    lines = [
        "",
        "📣 یادآوری به کاربران ساکت: " + " · ".join(bits or ["در این بازه نرفت"]),
    ]
    if reasons:
        said = "، ".join(
            f"{_WHY_FA.get(reason, reason)} ×{count}"
            for reason, count in reasons.most_common()
        )
        lines.append(f"  جواب‌های یک‌لمسی: {said}")
    lines.append(
        f"  از ابتدا: {told.get('sent_total') or 0} یادآوری،"
        f" {told.get('returned_total') or 0} نفر برگشتند"
    )
    return lines


def compose(facts: Facts) -> str:
    """Build the report text."""
    stamp = facts.now.astimezone(TEHRAN).strftime("%H:%M")
    lines = [
        f"📋 گزارش {facts.hours} ساعت اخیر (تا {stamp} تهران)",
        verdict(facts),
        "",
        *_activity_lines(facts),
        *_problem_lines(facts),
        *_outcome_lines(facts),
        *_task_lines(facts),
        *_money_and_people_lines(facts),
        *_reminder_lines(facts),
    ]
    if facts.total_users is not None:
        lines += ["", f"👤 کل کاربران: {facts.total_users:,}"]
    return "\n".join(lines)
