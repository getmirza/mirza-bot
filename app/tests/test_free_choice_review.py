"""
Regression tests for the independent review of the free-tier question.

Each test names the finding it guards (review item numbers in the commit).
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.ai import task_poller
from apps.ai.schemas import TaskWebhookPayload
from apps.bots.common.callbacks import free_choice
from apps.bots.common.events import CallbackEvent
from utils.i18n import button, text

TASK_UID = "t-review-1"
OWNER = "usso-owner"
NOW = 1_000.0 + 14_401  # past MAX_TASK_AGE_SECONDS for a task submitted at 1000


def _toolkit(status: int = 200, body: dict | None = None):
    calls: list[tuple[str, str, object]] = []

    async def get(path: str, **_: object) -> httpx.Response:
        calls.append(("GET", path, None))
        return httpx.Response(200, json=body or {}, request=httpx.Request("GET", path))

    async def post(path: str, json: object = None, **_: object) -> httpx.Response:
        calls.append(("POST", path, json))
        return httpx.Response(status, json=body or {}, request=httpx.Request("POST", path))

    client = SimpleNamespace(get=get, post=post)

    @asynccontextmanager
    async def _ctx(*_a: object, **_k: object):
        yield client

    return _ctx, calls


def _task(*, submitted_at: float = 1_000.0, meta: dict | None = None) -> dict:
    return {
        "task_uid": TASK_UID,
        "task_type": "transcribe",
        "submitted_at": submitted_at,
        "meta_data": meta
        if meta is not None
        else {"chat_id": 77, "message_id": 88, "bot_name": "telegram", "locale": "fa"},
    }


@contextmanager
def _env(*, row, toolkit_body, edit_error: Exception | None = None):
    ctx, calls = _toolkit(body=toolkit_body)
    renderer = MagicMock()
    renderer.edit_message = AsyncMock(side_effect=edit_error)
    ledger = MagicMock()
    ledger.update_one = AsyncMock()
    touch, remove = AsyncMock(), AsyncMock()
    with (
        patch("utils.clients.toolkit.toolkit_client", ctx),
        patch("apps.ai.clients.toolkit_client", ctx),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=row)),
        patch("apps.ai.delivery_ledger.collection", return_value=ledger),
        patch("apps.ai.delivery_ledger.note_failed", AsyncMock()) as failed,
        patch("apps.bots.common.renderer_registry.get_renderer", return_value=renderer),
        patch("apps.ai.pending_tasks.touch", touch),
        patch("apps.ai.pending_tasks.remove", remove),
        patch.object(task_poller, "_notify_timeout", AsyncMock()) as timeout,
    ):
        yield SimpleNamespace(
            renderer=renderer,
            ledger=ledger,
            touch=touch,
            remove=remove,
            failed=failed,
            timeout=timeout,
            calls=calls,
        )


# --- Finding 1: a failed question edit must not stop polling for everyone ----


@pytest.mark.unit
async def test_failed_question_edit_does_not_raise_and_is_not_marked_asked() -> None:
    body = {"task_status": "init", "fallback_state": "needs_choice"}
    with _env(
        row={"processing_state": None},
        toolkit_body=body,
        edit_error=RuntimeError("telegram edit failed"),
    ) as env:
        await task_poller._poll_task(_task(), now=1_010.0)  # must not raise
    env.ledger.update_one.assert_not_awaited()  # asked only after a real edit


@pytest.mark.unit
async def test_one_failed_question_does_not_stop_polling_other_users() -> None:
    body = {"task_status": "init", "fallback_state": "needs_choice"}
    # _poll_once reads the real clock, so the tasks must be recent.
    failing = _task(submitted_at=time.time())
    healthy = _task(submitted_at=time.time())
    healthy["task_uid"] = "t-review-2"
    healthy["meta_data"] = {**healthy["meta_data"], "chat_id": 99, "message_id": 5}

    async def edit(chat_id, message_id, *_a, **_k):
        if chat_id == 77:
            raise RuntimeError("telegram edit failed")

    with _env(row={"processing_state": None}, toolkit_body=body) as env:
        env.renderer.edit_message.side_effect = edit
        with (
            patch("apps.ai.pending_tasks.all_pending", AsyncMock(return_value=[failing, healthy])),
            patch("apps.ai.task_lifecycle.observe_pending", MagicMock()),
            patch(
                "apps.bots.common.typing_keepalive.release_stale_tasks",
                AsyncMock(),
            ),
        ):
            await task_poller._poll_once()  # must not raise
    chats = [call.args[0] for call in env.renderer.edit_message.await_args_list]
    assert chats == [77, 99]


@pytest.mark.unit
async def test_failed_decline_for_unreachable_question_does_not_raise() -> None:
    body_error = {"task_status": "init", "fallback_state": "needs_choice"}
    no_chat = _task(meta={})
    ctx_503, _calls = _toolkit(status=503)
    with (
        _env(row=None, toolkit_body=body_error) as env,
        patch("apps.ai.clients.toolkit_client", ctx_503),
    ):
        await task_poller._poll_task(no_chat, now=1_010.0)  # must not raise
    env.remove.assert_not_awaited()  # toolkit did not confirm; retry next poll


# --- Finding 2: unanswered question expires as a decline, not a failure -----


@pytest.mark.unit
async def test_expired_question_is_declined_with_top_up_and_no_support_case() -> None:
    row = {"processing_state": "awaiting_choice", "user_id": OWNER}
    with _env(row=row, toolkit_body={"task_status": "error"}) as env:
        ctx, calls = _toolkit(status=200)
        with patch("apps.ai.clients.toolkit_client", ctx):
            await task_poller._poll_task(_task(), now=NOW)
    assert ("POST", f"/transcribes/{TASK_UID}/free-fallback-choice", {"choice": "decline"}) in [
        (m, p, j) for m, p, j in calls
    ]
    env.timeout.assert_not_awaited()
    args = env.renderer.edit_message.await_args
    assert args.args[2] == text("messages.free_choice_declined", locale="fa")
    labels = [b.label for r in args.kwargs["inline_keyboard"].rows for b in r]
    assert labels == [button("buy_credits", "fa")]
    env.failed.assert_awaited_once()
    env.ledger.update_one.assert_awaited()  # delivery closed, not escalated
    env.remove.assert_awaited_once_with(TASK_UID)


@pytest.mark.unit
async def test_expired_question_answered_meanwhile_uses_normal_timeout() -> None:
    row = {"processing_state": "awaiting_choice", "user_id": OWNER}
    with _env(row=row, toolkit_body={}) as env:
        ctx, _calls = _toolkit(status=409)
        with patch("apps.ai.clients.toolkit_client", ctx):
            await task_poller._poll_task(_task(), now=NOW)
    env.timeout.assert_awaited_once()


@pytest.mark.unit
async def test_expired_task_without_a_question_keeps_normal_timeout() -> None:
    with _env(row={"processing_state": "processing"}, toolkit_body={}) as env:
        await task_poller._poll_task(_task(), now=NOW)
    env.timeout.assert_awaited_once()


@pytest.mark.unit
async def test_watchdog_does_not_alert_on_a_question_waiting_for_the_user() -> None:
    from apps.ai import unanswered_watchdog

    row = {"processing_state": "awaiting_choice", "user_id": OWNER}
    with (
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=row)),
        patch(
            "apps.ai.pending_tasks.all_pending",
            AsyncMock(return_value=[_task(submitted_at=1.0)]),
        ),
        patch.object(unanswered_watchdog, "_notify_admin", AsyncMock()) as notify,
        patch("apps.ai.recovery.apologize_for_delay", AsyncMock()) as apologize,
    ):
        await unanswered_watchdog._scan_pending(now=1_000_000.0, threshold=60.0)
    notify.assert_not_awaited()
    apologize.assert_not_awaited()


# --- Finding 3: the decline's own error webhook must not send a quota notice -


@pytest.mark.unit
async def test_decline_error_webhook_sends_nothing() -> None:
    from apps.ai import routes

    payload = TaskWebhookPayload(
        uid=TASK_UID, task_status="error", task_report="free_choice_declined"
    )
    claim = AsyncMock(return_value="token")
    failed = AsyncMock()
    register = AsyncMock()
    progress = AsyncMock()
    pending = {
        "task_uid": TASK_UID,
        "task_type": "transcribe",
        "user_id": OWNER,
        "meta_data": {"chat_id": 77, "message_id": 88, "bot_name": "telegram"},
    }
    with (
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value=pending)),
        patch("apps.ai.delivery_ledger.register", register),
        patch("apps.ai.delivery_ledger.claim", claim),
        patch("apps.ai.delivery_ledger.failed", failed),
        patch.object(routes, "_notify_task_progress", progress),
        patch.object(routes, "_notify_task_error", AsyncMock()) as notify_error,
        patch.object(routes, "_resolve_delivery_meta", AsyncMock()) as resolve,
    ):
        await routes._deliver_result(payload, "voice")
    # The decline record never touches the delivery: no ledger claim, no
    # "delivering" edit, no failed/escalation, no quota or admin notice.
    register.assert_not_awaited()
    claim.assert_not_awaited()
    progress.assert_not_awaited()
    failed.assert_not_awaited()
    notify_error.assert_not_awaited()
    resolve.assert_not_awaited()


# --- Late question: the webhook must not wait for the poller -----------------


@pytest.mark.unit
async def test_needs_choice_webhook_asks_the_question_now() -> None:
    from apps.ai import routes

    pending = _task()
    payload = TaskWebhookPayload(
        uid=TASK_UID, task_status="init", fallback_state="needs_choice"
    )
    with (
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value=pending)),
        patch.object(task_poller, "ask_free_choice", AsyncMock()) as ask,
    ):
        handled = await routes._handle_delivery_status(payload)
    assert handled is True
    ask.assert_awaited_once_with(pending)


# --- Should-fix: a settled tap removes live buttons; a free run restarts clocks


@pytest.mark.unit
async def test_settled_tap_removes_the_live_buttons() -> None:
    ctx = SimpleNamespace(renderer=MagicMock(), bot_name="telegram")
    ctx.renderer.edit_message = AsyncMock()
    ctx.renderer.send_text = AsyncMock()
    ctx.renderer.answer_callback = AsyncMock()
    tk, _calls = _toolkit(status=409, body={})
    event = CallbackEvent(platform="telegram", callback_id="c", chat_id=77, message_id=88)
    with (
        patch.object(
            free_choice,
            "require_verified_callback",
            AsyncMock(return_value=(OWNER, None)),
        ),
        patch(
            "apps.ai.delivery_ledger.get",
            AsyncMock(return_value={"user_id": OWNER, "meta_data": {"locale": "fa"}}),
        ),
        patch("apps.ai.clients.toolkit_client", tk),
    ):
        await free_choice.handle_free_choice_callback(
            f"ffc:decline:{TASK_UID}", event, ctx, "fa"
        )
    ctx.renderer.edit_message.assert_awaited_once()
    kwargs = ctx.renderer.edit_message.await_args.kwargs
    assert kwargs.get("inline_keyboard") is None
    assert ctx.renderer.edit_message.await_args.args[2] == text(
        "messages.free_choice_settled", locale="fa"
    )


@pytest.mark.unit
async def test_free_tap_restarts_the_wait_clock() -> None:
    ctx = SimpleNamespace(renderer=MagicMock(), bot_name="telegram")
    ctx.renderer.edit_message = AsyncMock()
    tk, _calls = _toolkit(status=200, body={})
    event = CallbackEvent(platform="telegram", callback_id="c", chat_id=77, message_id=88)
    with (
        patch.object(
            free_choice,
            "require_verified_callback",
            AsyncMock(return_value=(OWNER, None)),
        ),
        patch(
            "apps.ai.delivery_ledger.get",
            AsyncMock(return_value={"user_id": OWNER, "meta_data": {"locale": "fa"}}),
        ),
        patch("apps.ai.clients.toolkit_client", tk),
        patch("apps.ai.free_choice.restart_clock", AsyncMock()) as restart,
    ):
        await free_choice.handle_free_choice_callback(
            f"ffc:free:{TASK_UID}", event, ctx, "fa"
        )
    restart.assert_awaited_once_with(TASK_UID)


@pytest.mark.unit
async def test_restart_clock_resets_pending_and_ledger_times() -> None:
    from apps.ai import free_choice as state

    redis = MagicMock()
    redis.hset = AsyncMock()
    ledger = MagicMock()
    ledger.update_one = AsyncMock()
    with (
        patch("apps.ai.pending_tasks.get_redis", return_value=redis),
        patch("apps.ai.delivery_ledger.collection", return_value=ledger),
    ):
        await state.restart_clock(TASK_UID, now=5_000.0)
    redis.hset.assert_awaited_once()
    assert redis.hset.await_args.kwargs["value"] == "5000.0"
    ledger.update_one.assert_awaited_once_with(
        {"task_uid": TASK_UID},
        {"$set": {"submitted_at": 5_000.0, "free_choice_answered_at": 5_000.0}},
    )


@pytest.mark.unit
def test_settled_copy_exists() -> None:
    assert text("messages.free_choice_settled", locale="fa") != "messages.free_choice_settled"
    assert text("messages.free_choice_settled", locale="en") != "messages.free_choice_settled"


# --- Alert noise: waiting for the user's tap is not a stuck task ----------------


@pytest.mark.unit
async def test_open_question_does_not_age_the_pending_gauge() -> None:
    """2026-12-10: an unanswered question fired MirzaTranscriptionStuck for 3 h."""
    waiting = _task(submitted_at=time.time() - 7_200)
    working = _task(submitted_at=time.time() - 30)
    working["task_uid"] = "t-working"
    ledger = MagicMock()
    ledger.distinct = AsyncMock(return_value=[TASK_UID])
    with (
        patch("apps.ai.pending_tasks.all_pending", AsyncMock(return_value=[waiting, working])),
        patch("apps.ai.delivery_ledger.collection", return_value=ledger),
        patch("apps.ai.task_lifecycle.observe_pending", MagicMock()) as observe,
        patch("apps.bots.common.typing_keepalive.release_stale_tasks", AsyncMock()),
        patch.object(task_poller, "_poll_task", AsyncMock()) as poll,
    ):
        await task_poller._poll_once()
    assert [t["task_uid"] for t in observe.call_args.args[0]] == ["t-working"]
    assert poll.await_count == 2  # the open question is still polled and expired


@pytest.mark.unit
async def test_accepted_or_overdue_questions_stay_visible_to_alerts() -> None:
    """An answered task, or one that failed to expire, must not be hidden."""
    from apps.ai import free_choice as state

    ledger = MagicMock()
    ledger.update_one = AsyncMock()
    ledger.distinct = AsyncMock(return_value=[TASK_UID])
    overdue = _task(submitted_at=time.time() - task_poller.MAX_TASK_AGE_SECONDS - 60)
    with (
        patch("apps.ai.delivery_ledger.collection", return_value=ledger),
        patch("apps.ai.pending_tasks.restart_clock", AsyncMock()),
        patch("apps.ai.pending_tasks.all_pending", AsyncMock(return_value=[overdue])),
        patch("apps.ai.task_lifecycle.observe_pending", MagicMock()) as observe,
        patch("apps.bots.common.typing_keepalive.release_stale_tasks", AsyncMock()),
        patch.object(task_poller, "_poll_task", AsyncMock()),
    ):
        await state.restart_clock(TASK_UID, 5.0)
        await task_poller._poll_once()
    assert ledger.update_one.await_args.args[1]["$set"]["free_choice_answered_at"] == 5.0
    assert ledger.distinct.await_args.args[1]["free_choice_answered_at"] is None
    assert observe.call_args.args[0] == [overdue]
