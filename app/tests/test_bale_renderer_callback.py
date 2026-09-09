"""Regression coverage for Bale callback acknowledgements."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telebot.asyncio_helper import ApiTelegramException

from apps.bots.bale.renderer import BaleEventRenderer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "description",
    [
        "Bad Request: query is too old and response timeout expired",
        "Bad Request: query ID is invalid",
    ],
)
async def test_bale_answer_callback_ignores_stale_query(description: str) -> None:
    bot = AsyncMock()
    bot.answer_callback_query = AsyncMock(
        side_effect=ApiTelegramException(
            "answerCallbackQuery",
            MagicMock(),
            {"error_code": 400, "description": description},
        )
    )
    renderer = BaleEventRenderer(bot)

    with patch("apps.bots.bale.renderer.logger.debug") as log_debug:
        await renderer.answer_callback("stale-callback", "done")

    log_debug.assert_called_once_with(
        "Bale callback query expired for callback_id=%s", "stale-callback"
    )


@pytest.mark.asyncio
async def test_bale_answer_callback_reraises_unrelated_api_error() -> None:
    error = ApiTelegramException(
        "answerCallbackQuery",
        MagicMock(),
        {"error_code": 500, "description": "Internal Server Error"},
    )
    bot = AsyncMock()
    bot.answer_callback_query = AsyncMock(side_effect=error)
    renderer = BaleEventRenderer(bot)

    with pytest.raises(ApiTelegramException) as exc_info:
        await renderer.answer_callback("callback", "done")

    assert exc_info.value is error
