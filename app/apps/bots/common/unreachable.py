"""A user who blocked the bot is a normal outcome, not a software error."""

from __future__ import annotations

import logging

_UNREACHABLE_NAMES = frozenset({
    "UserIsBlocked",
    "InputUserDeactivated",
    "UserDeactivated",
    "UserDeactivatedBan",
})


def is_user_unreachable(exc: BaseException) -> bool:
    """True when Telegram says the user blocked the bot or left."""
    return type(exc).__name__ in _UNREACHABLE_NAMES or "USER_IS_BLOCKED" in str(exc)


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
