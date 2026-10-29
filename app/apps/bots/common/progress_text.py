"""
One status line for a long task: what is done, how long it has run, what is left.

The status message is edited every 30 seconds, so elapsed time is shown to
the half minute (not rounded to whole minutes, which made two edits in a row
look identical). The time left comes from the task's own speed so far.
"""

from __future__ import annotations

import math

from utils.i18n import text

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _digits(value: int, locale: str) -> str:
    return str(value).translate(_FA_DIGITS) if locale == "fa" else str(value)


def elapsed_text(seconds: float, locale: str = "fa") -> str:
    """"۷ دقیقه و ۳۰ ثانیه" / "45 s": half-minute steps after the first minute."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        rounded = max(10, int(round(seconds / 10.0)) * 10)
        return (
            f"{_digits(rounded, locale)} ثانیه" if locale == "fa" else f"{rounded} s"
        )
    half_minutes = int(seconds // 30)
    minutes, half = divmod(half_minutes, 2)
    if locale == "fa":
        return f"{_digits(minutes, locale)} دقیقه" + (" و ۳۰ ثانیه" if half else "")
    return f"{minutes} min" + (" 30 s" if half else "")


def remaining_text(seconds: float, locale: str = "fa") -> str:
    """Whole minutes, rounded up, never "0"."""
    minutes = max(1, math.ceil(seconds / 60))
    return f"{_digits(minutes, locale)} دقیقه" if locale == "fa" else f"{minutes} min"


def page_status_text(done: int, total: int, elapsed: float, locale: str = "fa") -> str:
    """Pages done of total, time so far, and time left at the speed so far."""
    remaining = ""
    if 0 < done < total and elapsed > 0:
        left = elapsed / done * (total - done)
        remaining = text(
            "messages.progress_remaining", locale=locale, time=remaining_text(left, locale)
        )
    return text(
        "messages.processing_pages",
        locale=locale,
        done=_digits(done, locale),
        total=_digits(total, locale),
        elapsed=elapsed_text(elapsed, locale),
        remaining=remaining,
    )
