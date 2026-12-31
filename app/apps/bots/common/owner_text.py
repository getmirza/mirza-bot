"""
Plain words for the messages the bot sends its owner.

The owner is not a developer: every alert says who, what happened and what to
do, in Persian. Ids stay out; the ``/trace_`` code opens the full record.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

TEHRAN = timezone(timedelta(hours=3, minutes=30))
PLATFORM_FA = {"telegram": "تلگرام", "bale": "بله"}
_KIND_FA = {
    "text": "پیام",
    "voice": "ویس",
    "audio": "فایل صوتی",
    "video": "ویدئو",
    "document": "فایل",
    "photo": "عکس",
    "image": "عکس",
}
# First match wins; the raw text of an unknown failure is shown as it is.
_FAILURES_FA = (
    (("completed_without_result",), "پردازش تمام شد ولی نتیجه خالی بود."),
    (("timeout", "timed out", "took too long"), "پردازش بیش از حد طول کشید."),
    (("rate limit", "http 429"), "سرویس مدل شلوغ بود و درخواست را نپذیرفت."),
    (("connection", "http 502", "http 503"), "ارتباط با سرویس قطع بود."),
)
_MAX_RAW = 200


def duration(seconds: float | None) -> str:
    """Return a length of time in words."""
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


def clock(value: datetime) -> str:
    """Return the Tehran time of day."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(TEHRAN).strftime("%H:%M")


def who(
    *, username: object = None, name: object = None, chat_id: object = None
) -> str:
    """Name a user the way the owner can open or recognise them."""
    if username:
        return f"@{str(username).lstrip('@')}"
    return str(name or chat_id or "نامشخص")


def user_line(platform: object, **person: object) -> str:
    """Say who the user is and in which messenger."""
    place = PLATFORM_FA.get(str(platform or "telegram"), str(platform))
    return f"کاربر: {who(**person)} در {place}"


def request_kind(content_type: object) -> str:
    """Name what the user sent."""
    return _KIND_FA.get(str(content_type).lower(), "درخواست")


def failure(raw_error: str | None) -> str:
    """Explain a failure in one sentence, keeping an unknown one's own text."""
    raw = " ".join((raw_error or "").split())
    lowered = raw.lower()
    for needles, plain in _FAILURES_FA:
        if any(needle in lowered for needle in needles):
            return plain
    if not raw:
        return "علت ثبت نشده است."
    short = raw[:_MAX_RAW] + ("…" if len(raw) > _MAX_RAW else "")
    return f"علت ناشناخته است. متن خطا:\n{short}"
