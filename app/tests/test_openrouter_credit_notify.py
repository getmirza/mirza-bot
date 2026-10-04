"""Credit-failure mapping: user SaaS coins vs upstream AI service credits."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai.clients import (
    InsufficientCreditsError,
    OpenRouterCreditsExhaustedError,
    _raise_for_credits_status,
)
from apps.bots.common.context import message_for_credit_failure


def test_raise_for_credits_status_ignores_non_402() -> None:
    resp = SimpleNamespace(status_code=400, json=lambda: {})
    _raise_for_credits_status(resp)


def test_raise_for_credits_status_bad_json_defaults_to_user() -> None:
    def _boom() -> dict:
        raise ValueError("bad json")

    resp = SimpleNamespace(status_code=402, json=_boom)
    with pytest.raises(InsufficientCreditsError):
        _raise_for_credits_status(resp)


def test_raise_for_credits_status_user_quota() -> None:
    resp = SimpleNamespace(
        status_code=402,
        json=lambda: {"error_code": "insufficient_quota", "detail": "need coins"},
    )
    with pytest.raises(InsufficientCreditsError):
        _raise_for_credits_status(resp)


def test_raise_for_credits_status_upstream() -> None:
    resp = SimpleNamespace(
        status_code=402,
        json=lambda: {
            "error_code": "upstream_insufficient_credits",
            "detail": "Upstream AI service credits exhausted",
        },
    )
    with pytest.raises(OpenRouterCreditsExhaustedError):
        _raise_for_credits_status(resp)


def test_raise_for_credits_status_legacy_openrouter_code() -> None:
    resp = SimpleNamespace(
        status_code=402,
        json=lambda: {
            "error_code": "openrouter_insufficient_credits",
            "detail": "OpenRouter empty",
        },
    )
    with pytest.raises(OpenRouterCreditsExhaustedError):
        _raise_for_credits_status(resp)


def test_raise_for_credits_status_legacy_insufficient_credits_code() -> None:
    resp = SimpleNamespace(
        status_code=402,
        json=lambda: {"error_code": "insufficient_credits"},
    )
    with pytest.raises(OpenRouterCreditsExhaustedError):
        _raise_for_credits_status(resp)


@pytest.mark.asyncio
async def test_message_for_credit_failure_notifies_only_for_openrouter() -> None:
    renderer = AsyncMock()
    user_msg = await message_for_credit_failure(
        InsufficientCreditsError(),
        renderer=renderer,
        chat_id=1,
        locale="fa",
    )
    from utils.i18n import text as i18n_text

    assert user_msg == i18n_text("messages.insufficient_credits", locale="fa")
    renderer.send_text.assert_not_awaited()

    with patch("apps.bots.common.context.Settings.admin_chat_id", 99):
        or_msg = await message_for_credit_failure(
            OpenRouterCreditsExhaustedError(),
            renderer=renderer,
            chat_id=1,
            locale="fa",
        )
    assert or_msg == i18n_text("messages.openrouter_unavailable", locale="fa")
    renderer.send_text.assert_awaited()
    assert renderer.send_text.await_args.args[1] == (
        "⚠️ اعتبار سرویس هوش مصنوعی تمام شده است. لطفاً حساب را شارژ کنید."
    )
