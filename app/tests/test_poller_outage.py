"""Bale long-poll failures: WARNING each, one ERROR for a sustained outage, INFO on recovery."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.bots.runtime import poller
from server.config import Settings
from utils import sentry_filters

ClientConnectorError = type("ClientConnectorError", (Exception,), {})


@pytest.fixture
def poller_logs(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Iterator[pytest.LogCaptureFixture]:
    log = logging.getLogger(poller.__name__)
    monkeypatch.setattr(log, "disabled", False)
    poller._health.clear()
    with caplog.at_level(logging.INFO, logger=poller.__name__):
        yield caplog
    poller._health.clear()


def _records(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == poller.__name__ and r.levelno == level
    ]


def _outage_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == poller.__name__ and r.levelno == logging.ERROR
    ]


def _bot(**kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(me="mirzabenevis_bot", last_update_id=None, **kwargs)


async def test_outage_is_reported_once_and_recovery_is_logged(
    poller_logs: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Settings, "bale_poll_outage_failures", 3)
    monkeypatch.setattr(Settings, "bale_poll_outage_seconds", 3600.0)
    bot = _bot(get_updates=AsyncMock(side_effect=ClientConnectorError("dns timeout")))

    for _ in range(2):
        assert await poller._fetch_updates(bot) is None
    assert _records(poller_logs, logging.ERROR) == []

    for _ in range(2):
        assert await poller._fetch_updates(bot) is None
    errors = _records(poller_logs, logging.ERROR)
    assert errors == [
        (
            "Polling: Bale getUpdates outage for mirzabenevis_bot; "
            "updates are delayed until it recovers"
        )
    ]
    (outage,) = _outage_records(poller_logs)
    assert outage.poll_failures == 3
    assert outage.poll_last_error == "ClientConnectorError: dns timeout"
    warnings = _records(poller_logs, logging.WARNING)
    assert len(warnings) == 4
    assert "(4 in a row" in warnings[-1]

    bot.get_updates = AsyncMock(return_value=[])
    assert await poller._fetch_updates(bot) == []
    (recovered,) = _records(poller_logs, logging.INFO)
    assert recovered.startswith(
        "Polling: recovered for mirzabenevis_bot after 4 failed polls"
    )
    assert recovered.endswith("(outage was reported)")

    # A new blip after recovery is a WARNING again, not a second outage.
    bot.get_updates = AsyncMock(side_effect=ClientConnectorError("blip"))
    await poller._fetch_updates(bot)
    assert len(_records(poller_logs, logging.ERROR)) == 1


async def test_outage_is_reported_after_the_time_threshold(
    poller_logs: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Settings, "bale_poll_outage_failures", 100)
    monkeypatch.setattr(Settings, "bale_poll_outage_seconds", 120.0)
    bot = _bot(get_updates=AsyncMock(side_effect=TimeoutError()))

    await poller._fetch_updates(bot)
    assert _records(poller_logs, logging.ERROR) == []
    poller._health["mirzabenevis_bot"].first_failure_at -= 130  # down since 130s
    await poller._fetch_updates(bot)
    (outage,) = _outage_records(poller_logs)
    assert (outage.poll_failures, outage.poll_down_seconds) == (2, 130)

    bot.get_updates = AsyncMock(return_value=[SimpleNamespace(update_id=1)])
    assert await poller._fetch_updates(bot)
    assert "over 130s (outage was reported)" in _records(poller_logs, logging.INFO)[0]


async def test_short_blip_recovers_without_an_error(
    poller_logs: pytest.LogCaptureFixture,
) -> None:
    bot = _bot(get_updates=AsyncMock(side_effect=[ClientConnectorError("x"), []]))
    assert await poller._fetch_updates(bot) is None
    assert await poller._fetch_updates(bot) == []
    assert _records(poller_logs, logging.ERROR) == []
    (recovered,) = _records(poller_logs, logging.INFO)
    assert "after 1 failed polls" in recovered
    assert "outage was reported" not in recovered


async def test_unexpected_errors_are_logged_with_traceback(
    poller_logs: pytest.LogCaptureFixture,
) -> None:
    bot = _bot(get_updates=AsyncMock(side_effect=ValueError("bad payload")))
    assert await poller._fetch_updates(bot) is None
    (record,) = [
        r
        for r in poller_logs.records
        if r.levelno == logging.ERROR and r.name == poller.__name__
    ]
    assert record.getMessage() == "Polling: failed to get updates for mirzabenevis_bot"
    assert record.exc_info is not None


async def test_get_updates_runs_inside_the_long_poll_scope() -> None:
    seen: list[bool] = []

    async def probe(**_: object) -> list[object]:
        seen.append(sentry_filters._in_long_poll.get())
        return []

    poller._health.clear()
    await poller._fetch_updates(_bot(get_updates=probe))
    assert seen == [True]
    assert sentry_filters._in_long_poll.get() is False


def test_messenger_server_errors_are_transient():
    from apps.bots.runtime import poller

    class MessengerHTTPError(Exception):
        pass

    busy = MessengerHTTPError(
        "A request to the Telegram API was unsuccessful. "
        "The server returned HTTP 502 Bad Gateway. Response body: ..."
    )
    assert poller._is_transient(busy)
    limited = MessengerHTTPError("too many")
    limited.error_code = 429
    assert poller._is_transient(limited)
    assert not poller._is_transient(
        MessengerHTTPError("The server returned HTTP 401 Unauthorized.")
    )
