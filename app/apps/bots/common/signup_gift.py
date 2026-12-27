"""
The signup gift of an account the bot created.

The shop gives the gift when USSO announces a new account, and USSO announces
it only after a login it verified itself. The bot makes accounts from a
messenger id, with no such login, so until 2026-12-27 a bot user was told of a
gift that never arrived (1 of 321 bot accounts had one). The bot now asks the
shop for the gift itself, and the welcome names only what the shop gave.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from apps.ai import request_events
from apps.bots.common.billing import format_quota
from utils.clients.finance import ShopClient
from utils.i18n import text

logger = logging.getLogger(__name__)

# One minute of voice costs about this many coins; the welcome texts say so too.
COINS_PER_VOICE_MINUTE = Decimal("1.2")
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


@dataclass(frozen=True)
class SignupGift:
    """What the shop gave: coins, and the days they stay usable."""

    coins: Decimal
    days: int


async def grant(usso_user_id: str, *, refs: list[str]) -> SignupGift | None:
    """
    Ask the shop for the account's signup gift; None when none was given.

    The shop gives it once per account, so asking again is safe. A failure
    does not stop the signup: the welcome then promises no gift.
    """
    try:
        result = await ShopClient.grant_signup_gift(usso_user_id)
        gift = (
            SignupGift(Decimal(str(result["coins"])), int(result["days"]))
            if result.get("granted")
            else None
        )
    except (InvalidOperation, KeyError, TypeError, ValueError):
        logger.exception("Signup gift answer not understood for %s", usso_user_id)
        request_events.emit("signup_gift", status="fail", detail="answer", refs=refs)
        return None
    except Exception as exc:
        logger.exception("Signup gift not given to %s", usso_user_id)
        request_events.emit(
            "signup_gift", status="fail", detail=type(exc).__name__, refs=refs
        )
        return None
    request_events.emit(
        "signup_gift",
        status="ok" if gift else "skip",
        detail=f"{format_quota(gift.coins)} coins" if gift else "none given",
        refs=refs,
    )
    return gift


def _voice_minutes(coins: Decimal) -> int:
    """Minutes of voice the coins buy, rounded down to a ten once past ten."""
    minutes = int(coins / COINS_PER_VOICE_MINUTE)
    return minutes // 10 * 10 if minutes >= 10 else minutes


def welcome_values(locale: str, gift: SignupGift | None) -> dict[str, str]:
    """Return what fills ``{gift_line}`` and ``{gift_summary}`` in a welcome."""
    if gift is None:
        return {
            "gift_line": "",
            "gift_summary": text("messages.welcome_prices", locale=locale),
        }
    coins = format_quota(gift.coins)
    minutes, days = str(_voice_minutes(gift.coins)), str(gift.days)
    if locale == "fa":
        coins, minutes, days = (
            value.translate(_PERSIAN_DIGITS) for value in (coins, minutes, days)
        )
    line = text(
        "messages.welcome_gift", locale=locale, coins=coins, minutes=minutes, days=days
    )
    return {"gift_line": f"{line}.\n", "gift_summary": line}
