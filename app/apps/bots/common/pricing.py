"""
Coin-rate estimates shown to users before a file is processed.

Rates mirror the public /pricing page and ``messages.pricing`` copy.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re

from apps.bots.common.events import FileRef, MessageEvent
from utils.i18n import text

logger = logging.getLogger(__name__)

COINS_PER_MINUTE = 1.2
COINS_PER_PAGE = 1.2

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _localize_digits(value: str, locale: str) -> str:
    return value.translate(_FA_DIGITS) if locale == "fa" else value


def estimate_coins(*, minutes: float = 0, pages: int = 0) -> int:
    """Round the estimated cost up to whole coins; 0 when nothing is billable."""
    cost = minutes * COINS_PER_MINUTE + pages * COINS_PER_PAGE
    return math.ceil(round(cost, 6)) if cost > 0 else 0


def format_duration(seconds: float, locale: str) -> str:
    """Render a duration as minutes (rounded up), e.g. ``18 min``."""
    minutes = max(1, math.ceil(seconds / 60))
    unit = "دقیقه" if locale == "fa" else "min"
    return _localize_digits(f"{minutes} {unit}", locale)


async def processing_eta_line(file_ref: FileRef | None, locale: str) -> str | None:
    """Return "about N minutes until it is ready" from AI Toolkit, or None."""
    from apps.ai.clients import TranscribeClient

    seconds = _known_audio_seconds(file_ref)
    if seconds is None:
        return None
    eta = await TranscribeClient.estimate_seconds(seconds)
    if eta is None:
        return None
    return text(
        "messages.processing_eta",
        locale=locale,
        duration=format_duration(eta, locale),
    )


# The economy speech model costs one tenth of the standard one.
_ENGINE_PRICE = {"standard": 1.0, "economy": 0.1}
CREDIT_CHECK_SECONDS = 3


async def credit_short_text(
    event: MessageEvent, *, user_id: str, workspace_id: str | None, locale: str
) -> str | None:
    """
    Tell a user at once that the credit does not cover this audio or video.

    None when it does, or when the length or the balance is not known: AI
    Toolkit makes the real check, this only keeps the first message honest.
    """
    from apps.bots.common.billing import format_quota
    from apps.bots.common.settings import get_stt_engine
    from utils.clients.finance import SaasClient

    seconds = _known_audio_seconds(event.file)
    if seconds is None or event.sender is None:
        return None
    try:
        async with asyncio.timeout(CREDIT_CHECK_SECONDS):
            engine = await get_stt_engine(str(event.sender.id))
            quota = await SaasClient.get_quota(
                "coin", user_id, workspace_id=workspace_id
            )
        balance = float(quota.get("available", quota.get("quota")))
    except Exception:
        logger.warning("credit check before the first message failed", exc_info=True)
        return None
    required = seconds / 60 * COINS_PER_MINUTE * _ENGINE_PRICE[engine]
    if balance >= required:
        return None
    return text(
        "messages.credit_short_first",
        locale=locale,
        coins=_localize_digits(str(math.ceil(required)), locale),
        balance=_localize_digits(format_quota(max(balance, 0)), locale),
        unit=text("labels.coin_unit", locale=locale),
    )


def _known_audio_seconds(file_ref: FileRef | None) -> float | None:
    if file_ref is None:
        return None
    seconds = file_ref.metadata.get("audio_duration_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        return None
    return float(seconds) if seconds > 0 else None


# Measured 2026-10-29 on a 117-page Persian PDF (document_intelligence OCR):
# about 9 s a page with 4 pages at a time, plus a fixed start.
OCR_SECONDS_PER_PAGE = 9
OCR_START_SECONDS = 30
_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")


def pdf_page_count(data: bytes) -> int | None:
    """Count pages of a PDF without a PDF library; None if it is not a PDF."""
    if not data.startswith(b"%PDF"):
        return None
    count = len(_PDF_PAGE_RE.findall(data))
    return count or None


def document_estimate_line(data: bytes, locale: str) -> str | None:
    """"📄 117 pages | ⏳ about 18 minutes" for a PDF, None otherwise."""
    pages = pdf_page_count(data)
    if not pages:
        return None
    seconds = OCR_START_SECONDS + pages * OCR_SECONDS_PER_PAGE
    return text(
        "messages.document_estimate",
        locale=locale,
        pages=_localize_digits(str(pages), locale),
        duration=format_duration(seconds, locale),
    )


def with_estimate(
    status_text: str, estimate_line: object, eta_line: object = None
) -> str:
    """
    Keep original duration/cost and approximate ETA under changing status.

    The first message shows these lines; every later status edit keeps them
    instead of replacing them or recalculating the original approximate ETA.
    """
    details = [
        line
        for line in (estimate_line, eta_line)
        if isinstance(line, str) and line.strip()
    ]
    return "\n".join([status_text, *details]) if details else status_text


def processing_estimate_line(file_ref: FileRef | None, locale: str) -> str | None:
    """
    Return the upfront duration/cost line, or None when it is unknown.

    Only audio/video carries a duration at receive time; page counts for PDFs
    are not known until extraction, so those get no estimate here.
    """
    if file_ref is None:
        return None
    seconds = file_ref.metadata.get("audio_duration_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        return None
    if seconds <= 0:
        return None
    coins = estimate_coins(minutes=math.ceil(seconds / 60))
    return text(
        "messages.processing_estimate",
        locale=locale,
        duration=format_duration(seconds, locale),
        coins=_localize_digits(str(coins), locale),
        unit=text("labels.coin_unit", locale=locale),
    )
