"""
The signup gift of an account the bot created.

The shop gives the gift when USSO announces a new account, and USSO announces
it only after a login it verified itself. The bot makes accounts from a
messenger id, with no such login, so until 2026-12-27 a bot user was promised
a gift that never arrived (1 of 321 bot accounts had one).

Now the bot asks the shop for the gift after each new signup. The shop gives
it once per account and tells the user through the bot's gift notice, so the
welcome texts name no amount of their own. When the shop does not answer, the
account keeps ``signup_gift_pending`` and a loop asks again until it does.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from apps.ai import request_events
from apps.bots.common.models import BotUser
from utils import background
from utils.clients.finance import ShopClient
from utils.work_scope import work_scope

logger = logging.getLogger(__name__)

RETRY_INTERVAL_SECONDS = 10 * 60
# One pass asks for this many accounts; a longer outage is worked off in turns.
RETRY_BATCH = 50
_retry_task: asyncio.Task | None = None


def _failure(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"http {exc.response.status_code}"
    return type(exc).__name__


async def _set_pending(bot_user: BotUser, pending: bool) -> None:
    if bot_user.signup_gift_pending != pending:
        bot_user.signup_gift_pending = pending
        await bot_user.save()


async def ask(bot_user: BotUser) -> bool:
    """
    Ask the shop for the account's signup gift; return whether it answered.

    Asking again is safe: the shop gives the gift once per account. A failure
    never stops the signup; the account is marked and asked for again later.
    """
    try:
        return await _ask(bot_user)
    except Exception:
        # Not even a failed write of the mark may break a signup.
        logger.exception("Signup gift step failed for %s", bot_user.usso_user_id)
        return False


async def _ask(bot_user: BotUser) -> bool:
    user_id = bot_user.usso_user_id
    refs = [f"user:{user_id}"] if user_id else []
    if not user_id:
        # The account is not in USSO yet (it was down); ask once it is.
        await _set_pending(bot_user, True)
        request_events.emit("signup_gift", status="skip", detail="no account id")
        return False
    try:
        result = await ShopClient.grant_signup_gift(user_id)
        granted = bool(result.get("granted"))
    except Exception as exc:
        logger.exception("Signup gift not given to %s; will ask again", user_id)
        request_events.emit(
            "signup_gift", status="fail", detail=_failure(exc), refs=refs
        )
        await _set_pending(bot_user, True)
        return False
    request_events.emit(
        "signup_gift",
        status="ok" if granted else "skip",
        detail=f"{result.get('coins')} coins" if granted else "already given",
        refs=refs,
    )
    await _set_pending(bot_user, False)
    return True


async def retry_pending() -> int:
    """Ask again for the accounts still waiting; return how many were settled."""
    # An account still without a USSO id cannot be asked for; it waits.
    users = (
        await BotUser
        .find({
            "signup_gift_pending": True,
            "usso_user_id": {"$nin": ["", None]},
        })
        .limit(RETRY_BATCH)
        .to_list()
    )
    settled = 0
    for bot_user in users:
        settled += await ask(bot_user)
    if users:
        logger.info("Signup gift retry: %d of %d settled", settled, len(users))
    return settled


async def run_signup_gift_retry() -> None:
    """Background loop that asks again for gifts the shop did not answer for."""
    while True:
        await asyncio.sleep(RETRY_INTERVAL_SECONDS)
        with work_scope("job.signup_gift_retry"):
            try:
                await retry_pending()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Signup gift retry failed")


async def start_signup_gift_retry() -> None:
    """Register with FastAPI init_functions (same pattern as the watchdog)."""
    global _retry_task
    _retry_task = background.track(
        asyncio.create_task(run_signup_gift_retry(), name="signup-gift-retry")
    )
    await asyncio.sleep(0)
