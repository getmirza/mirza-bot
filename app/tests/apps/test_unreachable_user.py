"""A blocked user is logged as a warning, never as an error with a traceback."""

import logging

import pytest

from apps.bots.common.unreachable import is_user_unreachable, log_send_failure


class UserIsBlocked(Exception):  # same name Pyrogram uses
    pass


def test_blocked_user_is_unreachable_by_name_and_by_text():
    assert is_user_unreachable(UserIsBlocked("x"))
    assert is_user_unreachable(RuntimeError("[400 USER_IS_BLOCKED] - You were blocked"))
    assert not is_user_unreachable(RuntimeError("network down"))


def test_blocked_user_logs_a_warning_without_traceback(caplog):
    log = logging.getLogger("t")
    with caplog.at_level(logging.WARNING, logger="t"):
        log_send_failure(log, "Failed to send", UserIsBlocked("x"))
    rec = caplog.records[-1]
    assert rec.levelno == logging.WARNING and rec.exc_info is None


def test_real_failure_is_still_an_error_with_traceback(caplog):
    log = logging.getLogger("t")
    with caplog.at_level(logging.WARNING, logger="t"):
        try:
            raise ValueError("boom")
        except ValueError as exc:
            log_send_failure(log, "Failed to send", exc)
    rec = caplog.records[-1]
    assert rec.levelno == logging.ERROR and rec.exc_info is not None
