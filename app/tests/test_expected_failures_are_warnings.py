"""A blocked user or a restarting ai-toolkit is not a software error."""

import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telebot.asyncio_helper import ApiTelegramException

from apps.ai import insights
from apps.bots.bale.bot import BaleBot
from utils.clients import toolkit


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_sending_to_a_user_who_blocked_the_bot_is_a_warning(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MIRZA-BOT issue 679."""
    blocked = ApiTelegramException(
        "sendMessage",
        MagicMock(),
        {"error_code": 403, "description": "Forbidden: bot was blocked by the user"},
    )
    client = MagicMock(send_message=AsyncMock(side_effect=blocked))
    monkeypatch.setattr(BaleBot, "_require_client", lambda _self: client)
    monkeypatch.setattr(logging.getLogger("apps.bots.bale.bot"), "disabled", False)

    with pytest.raises(ApiTelegramException):
        await BaleBot.send_message(object.__new__(BaleBot), 1, "hi")

    assert _errors(caplog) == []
    assert "user unreachable" in caplog.text


@pytest.mark.asyncio
async def test_a_lost_insight_event_during_a_restart_is_a_warning(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MIRZA-BOT issue 707: ai-toolkit was restarting for a deploy."""
    monkeypatch.setattr(insights.Settings, "mirza_events_api_key", "k")
    monkeypatch.setattr(insights.logger, "disabled", False)
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(side_effect=httpx.ConnectError("All connection attempts failed")),
    )

    await insights.emit_job_event(
        "job_failed",
        user_id="u",
        workspace_id=None,
        job_id="j",
        source_type="file",
        channel="bale",
    )

    assert _errors(caplog) == []
    assert "Unable to emit insight event job_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_slow_conversion_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """MIRZA-BOT issue 658: a book with ~280 pictures converts in ~150 s."""
    waits: list[float] = []

    async def post(client: httpx.AsyncClient, *_a: object, **_k: object) -> object:
        waits.append(client.timeout.read)
        return httpx.Response(
            200, json={"uid": "a"}, request=httpx.Request("POST", "http://t/convert")
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    await toolkit.convert_artifact("a", "pdf")

    assert waits == [240.0]
