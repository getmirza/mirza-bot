"""Chat completions under router 429/5xx (MIRZA-BOT-3)."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apps.ai import clients
from apps.ai.clients import AIRateLimitedError, CompletionClient, failure_kind
from apps.bots.common import context, keyboards, settings
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.events import InlineQueryEvent, MessageEvent, MessageRef, Sender
from apps.bots.common.models import Message
from utils.tracing import trace_scope

TRACE_ID = "01a15441-6b25-7298-9090-43a7133b0d26"
COOLDOWN_BODY = (
    '{"error":{"message":"codex | all 1 active accounts cooling down for model '
    'gpt-6.1-sol (reset after 2h 12m 50s)"}}'
)
_URL = "http://ai-toolkit:8000/api/ai/v1/openai/v1/chat/completions"


def _resp(
    status: int,
    *,
    json: dict | None = None,
    text: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    kwargs: dict = {"headers": headers or {}, "request": httpx.Request("POST", _URL)}
    if json is not None:
        kwargs["json"] = json
    else:
        kwargs["text"] = text or ""
    return httpx.Response(status, **kwargs)


def _ok(content: str = "answer") -> httpx.Response:
    return _resp(200, json={"choices": [{"message": {"content": content}}]})


def _toolkit(*responses: httpx.Response | Exception):
    client = SimpleNamespace(post=AsyncMock(side_effect=list(responses)))

    @asynccontextmanager
    async def _ctx(*_args: object, **_kwargs: object):
        yield client

    return client, patch("apps.ai.clients.toolkit_client", _ctx)


async def _complete(*responses: httpx.Response | Exception, model: str = "m"):
    client, toolkit = _toolkit(*responses)
    sleep = AsyncMock()
    with toolkit, patch("apps.ai.clients.asyncio.sleep", sleep):
        result = await CompletionClient.complete(
            [{"role": "user", "content": "private prompt"}],
            model=model,
            user_id="u1",
            audit_source="reply_chat",
        )
    return result, client, sleep


# --- CompletionClient ---------------------------------------------------------


async def test_429_with_short_retry_after_is_retried() -> None:
    result, client, sleep = await _complete(
        _resp(429, text="burst", headers={"Retry-After": "1"}), _ok("hello")
    )

    assert result == "hello"
    assert client.post.await_count == 2
    sleep.assert_awaited_once_with(1.0)


async def test_429_with_long_cooldown_raises_typed_busy_error_without_retry() -> None:
    client, toolkit = _toolkit(
        _resp(429, text=COOLDOWN_BODY, headers={"Retry-After": "7970"})
    )
    sleep = AsyncMock()
    with (
        trace_scope(TRACE_ID),
        toolkit,
        patch("apps.ai.clients.asyncio.sleep", sleep),
        pytest.raises(AIRateLimitedError) as caught,
    ):
        await CompletionClient.complete(
            [{"role": "user", "content": "hi"}], model="codex/gpt-6.1-sol"
        )

    assert client.post.await_count == 1
    sleep.assert_not_awaited()
    exc = caught.value
    assert exc.status_code == 429
    assert exc.model == "codex/gpt-6.1-sol"
    assert exc.retry_after == pytest.approx(7970.0)
    assert exc.trace_id == TRACE_ID
    assert "cooling down" in exc.detail


async def test_429_without_retry_after_is_not_retried() -> None:
    client, toolkit = _toolkit(_resp(429, text="Too Many Requests"), _ok())
    with (
        toolkit,
        patch("apps.ai.clients.asyncio.sleep", AsyncMock()),
        pytest.raises(AIRateLimitedError) as caught,
    ):
        await CompletionClient.complete([{"role": "user", "content": "hi"}])

    assert client.post.await_count == 1
    assert caught.value.retry_after is None
    assert caught.value.model is None


async def test_429_short_retry_after_on_last_attempt_raises_busy() -> None:
    burst = _resp(429, text="burst", headers={"Retry-After": "0"})
    client, toolkit = _toolkit(burst, burst, burst)
    with (
        toolkit,
        patch("apps.ai.clients.asyncio.sleep", AsyncMock()),
        pytest.raises(AIRateLimitedError),
    ):
        await CompletionClient.complete([{"role": "user", "content": "hi"}])

    assert client.post.await_count == 3


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_5xx_is_retried_with_backoff(status: int) -> None:
    result, client, sleep = await _complete(_resp(status, text="upstream"), _ok())

    assert result == "answer"
    assert client.post.await_count == 2
    sleep.assert_awaited_once_with(0.8)


async def test_5xx_exhausted_raises_and_logs_status_and_body() -> None:
    client, toolkit = _toolkit(*[_resp(500, text="router exploded")] * 3)
    with (
        trace_scope(TRACE_ID),
        toolkit,
        patch("apps.ai.clients.asyncio.sleep", AsyncMock()) as sleep,
        patch("apps.ai.clients.logger.warning") as warning,
        pytest.raises(httpx.HTTPStatusError),
    ):
        await CompletionClient.complete(
            [{"role": "user", "content": "hi"}], model="mirza-chat"
        )

    assert client.post.await_count == 3
    assert [c.args[0] for c in sleep.await_args_list] == [0.8, 1.6]
    failed = [
        c.args
        for c in warning.call_args_list
        if c.args[0].startswith("completion_attribution failed")
    ]
    assert len(failed) == 1
    args = failed[0]
    assert TRACE_ID in args
    assert "mirza-chat" in args
    assert 500 in args
    assert "HTTPStatusError" in args
    assert "router exploded" in args
    assert 3 in args


async def test_transport_error_on_last_attempt_logs_failure_without_status() -> None:
    connect = httpx.ConnectError("refused")
    client, toolkit = _toolkit(_resp(503, text="x"), connect, connect)
    with (
        toolkit,
        patch("apps.ai.clients.asyncio.sleep", AsyncMock()),
        patch("apps.ai.clients.logger.warning") as warning,
        pytest.raises(httpx.ConnectError),
    ):
        await CompletionClient.complete([{"role": "user", "content": "hi"}])

    assert client.post.await_count == 3
    failed = next(
        c.args
        for c in warning.call_args_list
        if c.args[0].startswith("completion_attribution failed")
    )
    # The stale 503 of attempt 1 must not be reported as the final status.
    assert failed[4] is None
    assert failed[5] == "ConnectError"
    assert "toolkit-default" in failed


async def test_success_logs_one_outcome_line_with_trace_model_latency() -> None:
    _client, toolkit = _toolkit(_resp(502, text="blip"), _ok())
    with (
        trace_scope(TRACE_ID),
        toolkit,
        patch("apps.ai.clients.asyncio.sleep", AsyncMock()),
        patch("apps.ai.clients.logger.info") as info,
    ):
        await CompletionClient.complete(
            [{"role": "user", "content": "private prompt"}], model="mirza-chat"
        )

    completed = [
        c.args
        for c in info.call_args_list
        if c.args[0].startswith("completion_attribution completed")
    ]
    assert len(completed) == 1
    fmt, *values = completed[0]
    for field in ("trace_id=", "model=", "status_code=", "latency_ms=", "attempt="):
        assert field in fmt
    assert values[1] == TRACE_ID
    assert values[2] == "mirza-chat"
    assert values[3] == 200
    assert isinstance(values[4], int)
    assert values[5] == 2
    assert "private prompt" not in repr(info.call_args_list)


async def test_failure_log_never_echoes_validation_bodies() -> None:
    _client, toolkit = _toolkit(
        _resp(422, text='{"detail":[{"input":"private prompt"}]}')
    )
    with (
        toolkit,
        patch("apps.ai.clients.logger.warning") as warning,
        pytest.raises(httpx.HTTPStatusError),
    ):
        await CompletionClient.complete([{"role": "user", "content": "private prompt"}])

    assert "private prompt" not in repr(warning.call_args_list)


async def test_failure_after_2xx_never_logs_the_model_output() -> None:
    _client, toolkit = _toolkit(_resp(200, text="private answer, not JSON"))
    with (
        toolkit,
        patch("apps.ai.clients.logger.warning") as warning,
        pytest.raises(ValueError),
    ):
        await CompletionClient.complete([{"role": "user", "content": "hi"}])

    failed = [
        c.args
        for c in warning.call_args_list
        if c.args[0].startswith("completion_attribution failed")
    ]
    assert len(failed) == 1
    assert failed[0][4] == 200
    assert "private answer" not in repr(warning.call_args_list)


async def test_one_trace_id_is_shared_outside_a_trace_scope() -> None:
    from utils.tracing import get_trace_id, sanitize_trace_id

    sent_with: list[str | None] = []

    async def post(*_args: object, **_kwargs: object) -> httpx.Response:
        sent_with.append(get_trace_id())
        return _resp(429, text=COOLDOWN_BODY)

    async def run_without_trace() -> tuple[str | None, str | None]:
        assert get_trace_id() is None
        with pytest.raises(AIRateLimitedError) as caught:
            await CompletionClient.complete([{"role": "user", "content": "hi"}])
        return caught.value.trace_id, get_trace_id()

    client, toolkit = _toolkit()
    client.post = AsyncMock(side_effect=post)
    with toolkit:
        # A fresh context: no request, bot event or earlier test bound an ID.
        trace_id, after = await asyncio.get_running_loop().create_task(
            run_without_trace(), context=contextvars.Context()
        )

    # The toolkit request header, the error and the user's code share one ID.
    assert trace_id is not None
    assert sanitize_trace_id(trace_id) == trace_id
    assert sent_with == [trace_id]
    assert context.reference_code(trace_id) == trace_id.rsplit("-", 1)[-1]
    assert after is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("2", 2.0),
        (" 4.5 ", 4.5),
        ("-3", 0.0),
        ("soon", None),
        ("nan", None),
        ("inf", None),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0),
        ("Wed, 21 Oct 2015 07:28:00", 0.0),
    ],
)
def test_retry_after_parsing(raw: str | None, expected: float | None) -> None:
    headers = {"Retry-After": raw} if raw is not None else {}
    assert clients._retry_after_seconds(_resp(429, headers=headers)) == expected


def test_retry_after_http_date_in_the_future() -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    seconds = clients._retry_after_seconds(_resp(429, headers={"Retry-After": when}))
    assert seconds is not None
    assert 25 <= seconds <= 31


# --- chat_completion / extracted_content_completion ---------------------------


def _event(**kwargs: object) -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=kwargs.pop("chat_id", 77001),
        message_id=kwargs.pop("message_id", 10),
        sender=Sender(id="tg-77001"),
        text="hi",
        **kwargs,
    )


def _busy() -> AIRateLimitedError:
    return AIRateLimitedError(
        model="codex/gpt-6.1-sol",
        retry_after=None,
        detail="cooling down",
        trace_id=TRACE_ID,
    )


async def test_chat_completion_busy_returns_ai_busy_with_reference_code() -> None:
    with (
        patch(
            "apps.bots.common.context.build_reply_chain_messages",
            AsyncMock(return_value=[{"role": "user", "content": "hi"}]),
        ),
        patch(
            "apps.bots.common.context.CompletionClient.complete",
            AsyncMock(side_effect=_busy()),
        ),
        patch(
            "apps.bots.common.settings.get_user_model",
            AsyncMock(return_value="codex/gpt-6.1-sol"),
        ),
        patch("apps.bots.common.context.logger") as log,
    ):
        reply = await context.chat_completion(_event(), "hi", locale="fa")

    assert "شلوغ" in reply
    assert "43a7133b0d26" in reply
    # An explicit single-account model can cool down for hours: point the
    # user at the model picker instead of "a few minutes".
    assert "codex/gpt-6.1-sol" in reply
    assert "⚙️ تنظیمات" in reply
    assert failure_kind(reply) == "ai_busy"
    log.exception.assert_not_called()
    log.log.assert_called_once()
    assert log.log.call_args.args[0] == logging.WARNING
    warned = repr(log.log.call_args_list)
    assert "43a7133b0d26" in warned
    assert TRACE_ID in warned
    assert "codex/gpt-6.1-sol" in warned


@pytest.mark.parametrize("model", ["mirza-chat", None])
async def test_busy_default_combo_is_an_error_level_outage(model: str | None) -> None:
    exc = AIRateLimitedError(
        model=model, retry_after=None, detail="all accounts", trace_id=TRACE_ID
    )
    with patch("apps.bots.common.context.logger") as log:
        reply = context.busy_reply(exc, locale="en", source="reply_chat")

    # Every member of the failover combo is exhausted: this must still alert.
    log.log.assert_called_once()
    assert log.log.call_args.args[0] == logging.ERROR
    assert "few minutes" in reply
    assert "Reference code: 43a7133b0d26" in reply
    assert failure_kind(reply) == "ai_busy"


async def test_chat_completion_busy_reference_in_english() -> None:
    with (
        patch(
            "apps.bots.common.context.CompletionClient.complete",
            AsyncMock(side_effect=_busy()),
        ),
        patch(
            "apps.bots.common.settings.get_user_model",
            AsyncMock(return_value=None),
        ),
    ):
        reply = await context.chat_completion(
            _event(),
            "hi",
            locale="en",
            messages=[{"role": "user", "content": "hi"}],
        )

    assert "busy" in reply
    assert "Reference code: 43a7133b0d26" in reply


async def test_chat_completion_unclassified_error_is_still_recorded() -> None:
    with (
        patch(
            "apps.bots.common.context.CompletionClient.complete",
            AsyncMock(side_effect=RuntimeError("boom")),
        ),
        patch(
            "apps.bots.common.settings.get_user_model",
            AsyncMock(return_value=None),
        ),
        patch("apps.bots.common.context.logger") as log,
    ):
        reply = await context.chat_completion(
            _event(), "hi", messages=[{"role": "user", "content": "hi"}]
        )

    assert failure_kind(reply) == "ai_error"
    log.exception.assert_called_once()


async def test_extracted_content_completion_marks_failures() -> None:
    from apps.ai.clients import ContextLimitExceededError

    for exc, kind in (
        (_busy(), "ai_busy"),
        (ContextLimitExceededError(), "context_limit"),
        (RuntimeError("boom"), "ai_error"),
    ):
        with patch(
            "apps.bots.common.context.CompletionClient.complete",
            AsyncMock(side_effect=exc),
        ):
            reply = await context.extracted_content_completion("doc", "summarize")
        assert failure_kind(reply) == kind


async def test_credit_failure_notices_are_marked() -> None:
    from apps.ai.clients import (
        InsufficientCreditsError,
        OpenRouterCreditsExhaustedError,
    )

    renderer = AsyncMock()
    with patch.object(context.Settings, "admin_chat_id", None):
        coins = await context.message_for_credit_failure(
            InsufficientCreditsError(), renderer=renderer, chat_id=1, locale="fa"
        )
        upstream = await context.message_for_credit_failure(
            OpenRouterCreditsExhaustedError(),
            renderer=renderer,
            chat_id=1,
            locale="fa",
        )
    assert failure_kind(coins) == "insufficient_credits"
    assert failure_kind(upstream) == "openrouter_unavailable"


def test_reference_code_falls_back_to_a_fresh_id() -> None:
    code = context.reference_code()
    assert len(code) == 12
    int(code, 16)


# --- conversation store ------------------------------------------------------


async def test_store_message_never_stores_failure_text() -> None:
    notice = context.failure_reply("سرویس شلوغ است", "ai_busy")
    await context.store_message(
        platform="telegram",
        platform_chat_id="77002",
        platform_message_id="2",
        role="assistant",
        content=notice,
        user_id="u1",
        reply_to_platform_message_id="1",
        meta_data={"source": "test"},
    )

    stored = await Message.find_one({
        "platform_chat_id": "77002",
        "platform_message_id": "2",
    })
    assert stored is not None
    assert stored.content == ""
    assert stored.role == "assistant"
    assert stored.reply_to_platform_message_id == "1"
    assert stored.meta_data == {"source": "test", "error_kind": "ai_busy"}


async def test_reply_chain_skips_failure_notice_and_keeps_question() -> None:
    chat = "77003"
    await context.store_message(
        platform="telegram",
        platform_chat_id=chat,
        platform_message_id="1",
        role="user",
        content="What is RAG?",
        user_id="u1",
    )
    await context.store_message(
        platform="telegram",
        platform_chat_id=chat,
        platform_message_id="2",
        role="assistant",
        content=context.failure_reply("busy, ref abc", "ai_busy"),
        user_id="u1",
        reply_to_platform_message_id="1",
    )
    event = _event(chat_id=int(chat), message_id=3, reply_to=MessageRef(message_id=2))

    messages = await context.build_reply_chain_messages(
        event, "again please", user_id="u1", workspace_id="u1"
    )

    assert messages == [
        {"role": "user", "content": "What is RAG?"},
        {"role": "user", "content": "again please"},
    ]


async def test_chat_handler_does_not_store_busy_notice_as_assistant_turn() -> None:
    from apps.bots.common.handlers import messages as handler

    event = _event(chat_id=77004, message_id=40)
    ctx = SimpleNamespace(renderer=AsyncMock(), bot_name="b", bot_username=None)
    deliver = AsyncMock(return_value=DeliveryOutcome(message_id=41))
    with (
        patch(
            "apps.bots.common.context.CompletionClient.complete",
            AsyncMock(side_effect=_busy()),
        ),
        patch(
            "apps.bots.common.context.build_reply_chain_messages",
            AsyncMock(return_value=[{"role": "user", "content": "hi"}]),
        ),
        patch(
            "apps.bots.common.settings.get_user_model",
            AsyncMock(return_value="codex/gpt-6.1-sol"),
        ),
        patch.object(handler, "deliver_md_result", deliver),
    ):
        await handler._handle_chat_text(
            event, ctx, usso_uid="u1", locale="fa", text_value="hi"
        )

    delivered = deliver.await_args.kwargs["result"]
    assert "43a7133b0d26" in delivered
    stored = await Message.find_one({
        "platform_chat_id": "77004",
        "platform_message_id": "41",
    })
    assert stored is not None
    assert stored.content == ""
    assert (stored.meta_data or {}).get("error_kind") == "ai_busy"


async def test_chat_handler_empty_reply_notice_is_not_stored() -> None:
    from apps.bots.common.handlers import messages as handler

    event = _event(chat_id=77005, message_id=50)
    ctx = SimpleNamespace(renderer=AsyncMock(), bot_name="b", bot_username=None)
    with (
        patch.object(handler.context, "chat_completion", AsyncMock(return_value="")),
        patch.object(
            handler,
            "deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=51)),
        ),
    ):
        await handler._handle_chat_text(
            event, ctx, usso_uid="u1", locale="fa", text_value="hi"
        )

    stored = await Message.find_one({
        "platform_chat_id": "77005",
        "platform_message_id": "51",
    })
    assert stored is not None
    assert stored.content == ""
    assert (stored.meta_data or {}).get("error_kind") == "empty_reply"


async def test_webhook_delivery_retry_never_reuses_a_failure_notice() -> None:
    from apps.ai import delivery_ledger, routes
    from apps.ai.schemas import TaskWebhookPayload
    from apps.bots.common.models import Artifact
    from apps.bots.common.renderer_registry import register_renderer

    uid, owner = "task-busy-77007", "owner-77007"
    await delivery_ledger.register(
        uid,
        "promptic",
        owner,
        {
            "user_id": owner,
            "workspace_id": owner,
            "platform": "telegram",
            "chat_id": 77007,
            "reply_to_message_id": 5,
            "message_id": 6,
            "bot_name": "test",
            "user_prompt": "summarize",
        },
    )
    register_renderer("test", AsyncMock())
    payload = TaskWebhookPayload(uid=uid, task_status="completed", result="source")
    sent: list[str] = []

    async def send(**kwargs: object) -> None:
        sent.append(cast(str, kwargs["result"]))
        if len(sent) == 1:
            raise httpx.ConnectError("not connected")
        await delivery_ledger.note_receipt(77)

    completion = AsyncMock(side_effect=[_busy(), "the summary"])
    with (
        patch("apps.bots.common.context.CompletionClient.complete", completion),
        patch.object(routes, "_deliver_completed_content", send),
    ):
        await routes._deliver_result(payload, "promptic")
        row = await delivery_ledger.get(uid)
        assert row is not None
        assert row["delivery_state"] == "retry"
        assert not row.get("prepared_artifact_id")
        await delivery_ledger.collection().update_one(
            {"task_uid": uid}, {"$set": {"retry_at": 0}}
        )
        await routes._deliver_result(payload, "promptic")

    # The retry asks the model again instead of re-sending the stale notice
    # as plain text (which would then be stored as an assistant answer).
    assert completion.await_count == 2
    assert failure_kind(sent[0]) == "ai_busy"
    assert sent[1] == "the summary"
    final = await delivery_ledger.get(uid)
    assert final is not None
    assert final["delivery_state"] == "delivered"
    prepared = await Artifact.find({
        "user_id": owner,
        "source_type": "delivery_prepared",
    }).to_list()
    assert [a.content for a in prepared] == ["the summary"]


async def test_inline_query_busy_answers_with_reference_code() -> None:
    from apps.bots.common.auth_gate import VerifiedUser, VerifiedUserStatus
    from apps.bots.common.handler_context import (
        BotRuntimeContext,
        PlatformCapabilities,
    )
    from apps.bots.common.handlers.inline import handle_inline_query_event
    from apps.bots.common.models import BotUser

    renderer = AsyncMock()
    ctx = BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(supports_inline_query=True),
    )
    verified = VerifiedUser(
        usso_uid="u1",
        bot_user=BotUser(user_id="u1", platform_user_id="tg-1"),
    )
    event = InlineQueryEvent(
        platform="telegram", query_id="q1", text="ask", sender=Sender(id=1)
    )
    with (
        patch(
            "apps.bots.common.handlers.inline.resolve_verified_user",
            AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
        ),
        patch(
            "apps.bots.common.handlers.inline.get_user_locale",
            AsyncMock(return_value="fa"),
        ),
        patch(
            "apps.bots.common.handlers.inline.CompletionClient.complete",
            AsyncMock(side_effect=_busy()),
        ),
    ):
        await handle_inline_query_event(event, ctx)

    assert "43a7133b0d26" in renderer.answer_inline_query.await_args.args[1]


# --- default model ------------------------------------------------------------


def test_default_model_is_router_failover_combo() -> None:
    assert settings.DEFAULT_MODEL == "mirza-chat"
    assert settings.AVAILABLE_MODELS[0] == settings.DEFAULT_MODEL
    # The single-account model stays an explicit opt-in.
    assert settings.is_allowed_model("codex/gpt-6.1-sol")


def _current_marks(keyboard: keyboards.InlineKeyboard) -> list[str]:
    return [
        button.label
        for row in keyboard.rows
        for button in row
        if button.label.startswith("✅")
    ]


@pytest.mark.parametrize(
    ("current", "marked"),
    [
        ("openai/gpt-5.6-luna", "✅ mirza-chat"),
        ("retired/model", "✅ mirza-chat"),
        ("mirza-chat", "✅ mirza-chat"),
        ("codex/gpt-6.1-sol", "✅ codex/gpt-6.1-sol"),
    ],
)
def test_model_keyboard_always_marks_one_current_choice(
    current: str, marked: str
) -> None:
    assert _current_marks(keyboards.settings_model_keyboard(current)) == [marked]


async def test_stale_stored_model_is_served_as_default() -> None:
    from apps.bots.common.models import BotUser

    bot_user = BotUser(
        user_id="u-stale",
        platform_user_id="tg-stale-77006",
        telegram_user_id="tg-stale-77006",
        preferred_model="retired/model",
    )
    await bot_user.save()

    assert await settings.get_user_model("tg-stale-77006") == "mirza-chat"
