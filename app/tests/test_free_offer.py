"""Without credit the bot asks first, and finishes the work after a top-up."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.ai import free_offer
from apps.ai.clients import (
    CompletionClient,
    InsufficientCreditsError,
    _can_ask_free,
    _completion_reply,
)
from apps.bots.common import context, models
from apps.bots.common.context import message_for_credit_failure
from apps.bots.common.delivery import DeliveryOutcome, deliver_md_result
from utils.i18n import text

pytestmark = pytest.mark.unit

REQUEST = {
    "messages": [{"role": "user", "content": "سلام"}],
    "model": None,
    "user_id": "u1",
    "workspace_id": None,
}


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}

    async def set(self, key: str, value: str, **_: object) -> None:
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def getdel(self, key: str) -> str | None:
        return self.values.pop(key, None)

    async def sadd(self, key: str, value: str) -> None:
        self.sets.setdefault(key, set()).add(value)

    async def smembers(self, key: str) -> set[str]:
        return set(self.sets.get(key, ()))

    async def expire(self, key: str, ttl: int) -> None:
        return None

    async def delete(self, key: str) -> None:
        self.sets.pop(key, None)


@pytest.mark.parametrize(
    ("meta", "asks"),
    [
        ({"chat_id": 1}, True),
        ({"chat_id": 1, "free_approved": True}, False),
        ({"chat_id": 1, "auto_structured": True}, False),
        ({}, False),
    ],
)
def test_only_hand_asked_chat_work_is_questioned(meta: dict, asks: bool) -> None:
    assert _can_ask_free("https://hook", meta) is asks


def test_blocking_calls_are_never_questioned() -> None:
    assert _can_ask_free(None, {"chat_id": 1}) is False


@pytest.mark.parametrize(
    ("code", "offered"),
    [
        ("insufficient_quota_free_available", True),
        ("insufficient_quota", False),
    ],
)
def test_chat_refusal_says_whether_free_is_possible(code: str, offered: bool) -> None:
    response = httpx.Response(402, json={"error_code": code})
    with pytest.raises(InsufficientCreditsError) as exc:
        _completion_reply(response, MagicMock())
    assert exc.value.free_available is offered


async def test_complete_keeps_the_question_on_the_error() -> None:
    response = httpx.Response(
        402,
        json={"error_code": "insufficient_quota_free_available"},
        request=httpx.Request("POST", "http://toolkit"),
    )
    with (
        patch("apps.ai.clients.toolkit_client") as client,
        patch(
            "apps.ai.clients._post_completion_with_retry",
            AsyncMock(return_value=response),
        ) as post,
        pytest.raises(InsufficientCreditsError) as exc,
    ):
        client.return_value.__aenter__ = AsyncMock()
        client.return_value.__aexit__ = AsyncMock(return_value=False)
        await CompletionClient.complete(
            REQUEST["messages"], user_id="u1", ask_free=True
        )
    assert post.await_args.args[1]["ask_before_free_fallback"] is True
    assert exc.value.free_request["messages"] == REQUEST["messages"]


async def test_credit_failure_is_delivered_as_a_question_with_two_buttons() -> None:
    error = InsufficientCreditsError()
    error.free_request = REQUEST
    renderer = MagicMock(_platform="telegram", _bot_name="mirza")
    renderer.send_inline_text = AsyncMock(return_value=55)
    redis = _Redis()
    reply = await message_for_credit_failure(
        error, renderer=renderer, chat_id=7, locale="fa"
    )
    with patch.object(free_offer, "get_redis", return_value=redis):
        outcome = await deliver_md_result(
            renderer, chat_id=7, message_id=9, result=reply, content_type="chat"
        )

    assert outcome.message_id == 55
    chat_id, question, keyboard = renderer.send_inline_text.await_args.args
    assert (chat_id, question) == (7, text("messages.free_offer_question", locale="fa"))
    buttons = [b.callback_data for row in keyboard.rows for b in row]
    assert buttons[0].startswith("ffo:c:")
    assert buttons[1] == "menu:purchase"
    kept = json.loads(next(iter(redis.values.values())))
    assert (kept["message_id"], kept["bot_name"]) == (9, "mirza")


async def test_sent_question_is_stored_under_its_telegram_id() -> None:
    """A Telegram message has ``id``, not ``message_id`` (MIRZA-BOT-2L)."""
    reply = context.failure_reply("no credit", "insufficient_credits")
    reply.free_request = REQUEST
    renderer = MagicMock(_platform="telegram", _bot_name="mirza")
    renderer.send_inline_text = AsyncMock(return_value=SimpleNamespace(id=20688))
    with patch.object(free_offer, "get_redis", return_value=_Redis()):
        outcome = await deliver_md_result(
            renderer, chat_id=7, message_id=9, result=reply, content_type="chat"
        )

    assert outcome.message_id == 20688


async def test_free_answer_joins_the_chat_history() -> None:
    """
    The tap answers and keeps the answer for the next question.

    ``_answer`` runs for real here: it used to send the answer, then crash
    before storing it (MIRZA-BOT-2L).
    """
    redis = _Redis()
    redis.values["free_offer:abc"] = json.dumps({
        **REQUEST,
        "chat_id": 7,
        "message_id": 9,
        "locale": "fa",
        "platform": "telegram",
        "bot_name": "mirza",
    })
    ctx = MagicMock()
    ctx.renderer.edit_message = AsyncMock()
    with (
        patch.object(free_offer, "get_redis", return_value=redis),
        patch.object(
            free_offer,
            "require_verified_callback",
            AsyncMock(return_value=("u1", None)),
        ),
        patch.object(CompletionClient, "complete", AsyncMock(return_value="جواب")),
        patch(
            "apps.bots.common.delivery.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=20689)),
        ),
        patch.object(free_offer.request_events, "emit") as emit,
    ):
        handled = await free_offer.handle_free_offer_callback(
            "ffo:c:abc", MagicMock(), ctx, "fa"
        )

    assert handled is True
    stored = await models.Message.find_one({"platform_message_id": "20689"})
    assert stored is not None
    assert (stored.role, stored.content) == ("assistant", "جواب")
    assert stored.reply_to_platform_message_id == "9"
    assert emit.call_args.args == ("free_offer.accepted",)


async def test_purchase_answers_the_waiting_question_once() -> None:
    redis = _Redis()
    renderer = MagicMock()
    renderer.send_inline_text = AsyncMock(return_value=1)
    chat = {
        "chat_id": 7,
        "message_id": 9,
        "locale": "fa",
        "platform": "telegram",
        "bot_name": "mirza",
    }
    with (
        patch.object(free_offer, "get_redis", return_value=redis),
        patch(
            "apps.bots.common.renderer_registry.find_renderer", return_value=renderer
        ),
        patch.object(free_offer, "_answer", AsyncMock()) as answer,
        patch("apps.ai.free_choice.awaiting_uids", AsyncMock(return_value=set())),
    ):
        await free_offer.offer_chat(renderer, REQUEST, chat=chat)
        await free_offer.run_after_purchase("u1")
        await free_offer.run_after_purchase("u1")

    answer.assert_awaited_once()
    assert answer.await_args.args[1]["messages"] == REQUEST["messages"]


async def test_another_members_tap_leaves_the_question_waiting() -> None:
    redis = _Redis()
    redis.values["free_offer:abc"] = json.dumps({"user_id": "u1"})
    with (
        patch.object(free_offer, "get_redis", return_value=redis),
        patch.object(
            free_offer,
            "require_verified_callback",
            AsyncMock(return_value=("someone-else", None)),
        ),
        patch.object(free_offer, "_answer", AsyncMock()) as answer,
    ):
        await free_offer.handle_free_offer_callback(
            "ffo:c:abc", MagicMock(), MagicMock(), "fa"
        )

    answer.assert_not_awaited()
    assert "free_offer:abc" in redis.values


async def test_purchase_runs_a_file_still_waiting_on_the_question() -> None:
    with (
        patch.object(free_offer, "get_redis", return_value=_Redis()),
        patch("apps.ai.free_choice.awaiting_uids", AsyncMock(return_value={"t1"})),
        patch("apps.ai.free_choice.close_declined", AsyncMock()),
        patch(
            "apps.ai.clients.TranscribeClient.choose_free_fallback",
            AsyncMock(return_value=200),
        ) as close,
        patch("apps.ai.replay.replay_task", AsyncMock()) as replay,
    ):
        await free_offer.run_after_purchase("u1")

    close.assert_awaited_once_with("t1", "decline")
    replay.assert_awaited_once_with("t1", "transcribe")
