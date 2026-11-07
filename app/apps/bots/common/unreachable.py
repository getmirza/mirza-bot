"""A user who blocked the bot is a normal outcome, not a software error."""

from __future__ import annotations

import logging

_UNREACHABLE_NAMES = frozenset({
    "UserIsBlocked",
    "InputUserDeactivated",
    "UserDeactivated",
    "UserDeactivatedBan",
})


# Bot API wording (Bale, Telegram Bot API) for the same outcome.
_UNREACHABLE_TEXT = (
    "user_is_blocked",
    "bot was blocked by the user",
    "user is deactivated",
    "input_user_deactivated",
)


def is_user_unreachable(exc: BaseException) -> bool:
    """Tell whether the messenger says the user blocked the bot or left."""
    if type(exc).__name__ in _UNREACHABLE_NAMES:
        return True
    message = str(exc).lower()
    return any(text in message for text in _UNREACHABLE_TEXT)


def log_send_failure(logger: logging.Logger, message: str, exc: BaseException) -> None:
    """
    Log a failed send: a warning for an unreachable user, an error otherwise.

    An unreachable user must not reach error tracking on every retry (2026-11-06),
    but it stays visible: the request keeps its open case, and the
    ``MirzaUserWithoutResult`` alert still names it.
    """
    if is_user_unreachable(exc):
        logger.warning("%s: user unreachable (blocked the bot)", message)
    else:
        logger.error(message, exc_info=exc)


async def note_send_failure(
    logger: logging.Logger, message: str, exc: BaseException, chat_id: object
) -> None:
    """
    Log a failed send and, for an unreachable user, close their open cases.

    A caught send error never reaches the delivery ledger, so the result row
    being sent is flagged here; the ledger then settles it as "unreachable"
    instead of opening a new case (see bots/common/blocked.py).
    """
    log_send_failure(logger, message, exc)
    if is_user_unreachable(exc) and chat_id:
        from apps.ai import delivery_ledger
        from apps.bots.common import feedback_cases

        try:
            await delivery_ledger.note_unreachable()
            await feedback_cases.mark_unreachable(chat_id)
        except Exception:
            logger.exception("could not mark chat %s unreachable", chat_id)
