"""
Uncertain deliveries are settled, resent once, or escalated; never left forever.

Also covers automatic closing of bot-opened support cases (contract: delivery).
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import delivery_ledger as ledger
from apps.bots.common import delivery, feedback_cases
from apps.bots.common.models import FeedbackCase, MessageLog, TaskDelivery

STATUS_MESSAGE_ID = 9572  # the "processing..." message of the task


@pytest.fixture(autouse=True)
async def clean(db):
    for model in (TaskDelivery, FeedbackCase, MessageLog):
        await model.delete_all()
    yield
    for model in (TaskDelivery, FeedbackCase, MessageLog):
        await model.delete_all()


def meta(**extra) -> dict:
    return {
        "user_id": "owner",
        "workspace_id": "workspace",
        "platform": "telegram",
        "chat_id": 12,
        "reply_to_message_id": 9570,
        "message_id": STATUS_MESSAGE_ID,
        "bot_name": "test",
        **extra,
    }


async def register(uid="task", *, user="owner", submitted_at=None, **extra):
    await ledger.register(uid, "webpage", user, meta(user_id=user, **extra))
    await ledger.collection().update_one(
        {"task_uid": uid},
        {
            "$set": {
                "submitted_at": time.time() if submitted_at is None else submitted_at,
                "processing_state": "completed",
            }
        },
    )


async def legacy_uncertain_row(uid: str, *, age: float = 2 * 86400) -> None:
    """Recreate the shape of the two production rows from 2026-10-26."""
    await register(uid, submitted_at=time.time() - age)
    await ledger.collection().update_one(
        {"task_uid": uid},
        {
            "$set": {
                "delivery_state": "uncertain",
                "attempts": 1,
                "lease": "old-lease",
                "failure_type": "TimeoutError",
                "message_ids": [str(STATUS_MESSAGE_ID)],
                "prepared_artifact_id": "cached",
            },
            "$unset": {"parts": "", "parts_total": ""},
        },
    )
    # The progress edit of the status message, audited under the task.
    await MessageLog(
        direction="outbound",
        platform="telegram",
        bot_name="test",
        chat_id="12",
        message_id=str(STATUS_MESSAGE_ID),
        reply_to_message_id="9570",
        content="در حال آماده کردن متن برای ارسال...",
        task_uid=uid,
    ).save()


async def recover(now_handler=None):
    handler = now_handler or AsyncMock()
    with (
        patch("apps.ai.task_poller._handle_completed_task", handler),
        patch.object(feedback_cases, "for_task", AsyncMock()) as for_task,
    ):
        await ledger.recover_once()
    return handler, for_task


def sent(message_id):
    return SimpleNamespace(id=message_id)


# --- legacy rows -----------------------------------------------------------


async def test_two_legacy_rows_are_resent_once_not_left_uncertain():
    for uid in ("01a17753-fda1", "01a177a3-8d99"):
        await legacy_uncertain_row(uid)
    handler, for_task = await recover()

    for uid in ("01a17753-fda1", "01a177a3-8d99"):
        row = await ledger.get(uid)
        # The status-message edit is not a result receipt.
        assert row["delivery_state"] == "retry"
        assert row["message_ids"] == []
        assert row["uncertain_resends"] == 1
        assert row["uncertain_failure_type"] == "TimeoutError"
        assert row["retry_at"] > time.time() + 20
        assert ledger.missing_parts(row) == [0]
    handler.assert_not_awaited()  # waits for the short delay first
    for_task.assert_not_awaited()  # no admin page while recovery is running


async def test_legacy_resend_uses_the_cached_result_and_ends_delivered():
    from apps.ai import routes
    from apps.ai.schemas import TaskWebhookPayload
    from apps.bots.common.renderer_registry import register_renderer

    await legacy_uncertain_row("legacy")
    await recover()
    await ledger.collection().update_one(
        {"task_uid": "legacy"}, {"$set": {"retry_at": 0}}
    )
    register_renderer("test", AsyncMock())

    async def deliver(**kwargs):
        await ledger.note_part(0, 1, 9600)

    with (
        patch.object(routes, "_transform_completed_result", AsyncMock()) as transform,
        patch.object(routes, "_deliver_completed_content", deliver),
        patch(
            "apps.bots.common.models.Artifact.get",
            AsyncMock(
                return_value=SimpleNamespace(user_id="owner", content="cached result")
            ),
        ),
    ):
        await routes._deliver_result(
            TaskWebhookPayload(uid="legacy", task_status="completed", result="x"),
            "url",
            source="poll",
        )
    transform.assert_not_awaited()  # no billable processing again
    row = await ledger.get("legacy")
    assert row["delivery_state"] == "delivered"
    assert row["message_ids"] == ["9600"]


async def test_legacy_row_with_a_real_result_receipt_is_delivered_without_resend():
    await legacy_uncertain_row("real")
    await MessageLog(
        direction="outbound",
        platform="telegram",
        bot_name="test",
        chat_id="12",
        message_id="9580",
        content="result",
        task_uid="real",
    ).save()
    handler, _ = await recover()
    row = await ledger.get("real")
    assert row["delivery_state"] == "delivered"
    assert "9580" in row["message_ids"]
    handler.assert_not_awaited()


async def test_very_old_uncertain_row_escalates_instead_of_resending():
    await legacy_uncertain_row("ancient", age=8 * 86400)
    _, for_task = await recover()
    row = await ledger.get("ancient")
    assert row["delivery_state"] == "escalated"
    assert row["failure_type"] == "delivery_unconfirmed"
    for_task.assert_awaited_once()
    assert for_task.await_args.kwargs["kind"] == "delivery_uncertain"


async def test_resend_window_outlives_the_four_hour_submission_deadline():
    await legacy_uncertain_row("late")
    await recover()
    handler, _ = await recover()
    assert (await ledger.get("late"))["delivery_state"] == "retry"
    await ledger.collection().update_one(
        {"task_uid": "late"}, {"$set": {"retry_at": 0}}
    )
    handler, _ = await recover()
    handler.assert_awaited_once()


# --- timeout in the middle of a multi-part result ---------------------------


class Renderer:
    platform = "bale"

    def __init__(self, fail_at: int | None = None, exc: BaseException | None = None):
        self.fail_at = fail_at
        self.exc = exc or TimeoutError("Failed to invoke messages.SendMessage")
        self.sent: list[str] = []
        self.next_id = 100

    async def _send(self, body):
        if self.fail_at is not None and len(self.sent) == self.fail_at:
            raise self.exc
        self.sent.append(body)
        self.next_id += 1
        return sent(self.next_id)

    async def send_text(self, chat_id, body, reply_to=None, **kwargs):
        return await self._send(body)

    async def send_inline_text(self, chat_id, body, keyboard, reply_to=None):
        return await self._send(body)

    async def delete_message(self, chat_id, message_id):
        return None


async def attempt(renderer: Renderer, uid: str = "chunks", chunks=("a", "b", "c")):
    token = await ledger.claim(uid)
    assert token
    with ledger.sending(uid, token):
        try:
            await delivery._deliver_chat_chunks(
                renderer,
                chat_id=12,
                message_id=9570,
                result="".join(chunks),
                chunks=list(chunks),
                content_type="text",
                include_actions=False,
                processing_message_id=None,
                locale="fa",
                audio_button=False,
            )
        except Exception as exc:
            await ledger.failed(uid, token, exc)
            return
        await ledger.finish(uid, token)


async def test_timeout_mid_chunks_resends_only_the_missing_chunks():
    await register("chunks")
    first = Renderer(fail_at=1)
    await attempt(first)
    row = await ledger.get("chunks")
    assert row["delivery_state"] == "uncertain"
    assert row["parts_total"] == 3 and row["parts"] == {"0": "101"}
    assert ledger.missing_parts(row) == [1, 2]

    await recover()
    assert (await ledger.get("chunks"))["delivery_state"] == "retry"
    await ledger.collection().update_one(
        {"task_uid": "chunks"}, {"$set": {"retry_at": 0}}
    )
    second = Renderer()
    await attempt(second)
    assert second.sent == ["b", "c"]  # chunk 0 is not sent again
    row = await ledger.get("chunks")
    assert row["delivery_state"] == "delivered"
    assert set(row["parts"]) == {"0", "1", "2"}


async def test_all_chunks_confirmed_then_post_send_error_is_marked_delivered():
    await register("chunks")
    token = await ledger.claim("chunks")
    with ledger.sending("chunks", token):
        for index in range(3):
            await ledger.note_part(index, 3, 200 + index)
    await ledger.failed("chunks", token, RuntimeError("history save failed"))
    assert (await ledger.get("chunks"))["delivery_state"] == "uncertain"
    handler, _ = await recover()
    assert (await ledger.get("chunks"))["delivery_state"] == "delivered"
    handler.assert_not_awaited()


async def test_resend_that_times_out_again_escalates_after_one_try():
    await register("chunks")
    await attempt(Renderer(fail_at=1))
    await recover()
    await ledger.collection().update_one(
        {"task_uid": "chunks"}, {"$set": {"retry_at": 0}}
    )
    await attempt(Renderer(fail_at=0))  # chunk 1 times out again
    assert (await ledger.get("chunks"))["delivery_state"] == "uncertain"
    _, for_task = await recover()
    row = await ledger.get("chunks")
    assert row["delivery_state"] == "escalated"
    assert row["uncertain_resends"] == 1
    for_task.assert_awaited_once()


async def test_definite_rejection_of_a_later_chunk_retries_only_missing_parts():
    class FloodWait(Exception):  # ruff: ignore[error-suffix-on-exception-name] - matched by name
        value = 3

    await register("chunks")
    await attempt(Renderer(fail_at=2, exc=FloodWait()))
    row = await ledger.get("chunks")
    assert row["delivery_state"] == "retry"
    assert ledger.missing_parts(row) == [2]


async def test_different_split_on_resend_sends_every_chunk():
    await register("chunks")
    await attempt(Renderer(fail_at=1))
    await recover()
    await ledger.collection().update_one(
        {"task_uid": "chunks"}, {"$set": {"retry_at": 0}}
    )
    second = Renderer()
    await attempt(second, chunks=("ab", "c"))
    assert second.sent == ["ab", "c"]  # a duplicate beats a gap


async def test_rich_result_records_part_zero_of_one():
    await register("rich")
    token = await ledger.claim("rich")
    renderer = SimpleNamespace(
        platform="telegram",
        send_rich_text=AsyncMock(return_value=sent(321)),
        delete_message=AsyncMock(),
    )
    with ledger.sending("rich", token):
        await delivery._deliver_rich(
            renderer,
            chat_id=12,
            message_id=9570,
            result="متن",
            content_type="url",
            user_id=None,
            workspace_id=None,
            file_name_hint=None,
            include_actions=False,
            processing_message_id=None,
            artifact_id=None,
        )
    row = await ledger.get("rich")
    assert row["parts"] == {"0": "321"} and row["parts_total"] == 1


# --- automatic closing of bot-opened cases ----------------------------------


async def case(kind: str, task_uid: str | None, *, user="owner", **extra) -> dict:
    row = await feedback_cases.register(
        platform="telegram",
        bot_name="test",
        chat_id="12",
        message_id=f"m-{kind}-{task_uid}",
        user_id=user,
        platform_user_id="12",
        task_uid=task_uid,
        kind=kind,
    )
    await feedback_cases.collection().update_one(
        {"case_id": row["case_id"]}, {"$set": {"status": "escalated", **extra}}
    )
    return row


async def status(row: dict) -> dict:
    return await feedback_cases.get(row["case_id"])


async def test_technical_case_closes_when_its_task_is_delivered():
    await register("t1")
    await ledger.collection().update_one(
        {"task_uid": "t1"}, {"$set": {"delivery_state": "delivered"}}
    )
    opened = await case("technical", "t1")
    renderer = AsyncMock()
    with patch(
        "apps.bots.common.renderer_registry.get_renderer", return_value=renderer
    ):
        assert await feedback_cases.resolve_recovered_once() == 1
    closed = await status(opened)
    assert closed["status"] == "resolved"
    assert closed["resolved_reason"] == "task_delivered"
    renderer.send_text.assert_not_awaited()  # no extra message to the user


async def test_case_closes_when_the_same_user_later_gets_a_result():
    await register("failed", submitted_at=1000)
    await ledger.collection().update_one(
        {"task_uid": "failed"}, {"$set": {"delivery_state": "escalated"}}
    )
    await register("newer", submitted_at=2000)
    await ledger.collection().update_one(
        {"task_uid": "newer"}, {"$set": {"delivery_state": "delivered"}}
    )
    opened = await case("technical", "failed")
    await feedback_cases.resolve_recovered_once()
    closed = await status(opened)
    assert closed["status"] == "resolved"
    assert closed["resolved_reason"] == "later_result_delivered"
    assert closed["resolved_by_task_uid"] == "newer"


async def test_delivered_error_notice_does_not_close_its_case():
    """The failure message reaching the user is not a result (2026-11-03)."""
    await register("bad", submitted_at=1000)
    await ledger.collection().update_one(
        {"task_uid": "bad"},
        {"$set": {"delivery_state": "delivered", "outcome": "failed"}},
    )
    opened = await case("technical", "bad")
    assert await feedback_cases.resolve_recovered_once() == 0
    assert (await status(opened))["status"] == "escalated"


async def test_later_error_notice_does_not_count_as_a_later_result():
    await register("first", submitted_at=1000)
    await ledger.collection().update_one(
        {"task_uid": "first"}, {"$set": {"delivery_state": "escalated"}}
    )
    await register("retry", submitted_at=2000)
    await ledger.collection().update_one(
        {"task_uid": "retry"},
        {"$set": {"delivery_state": "delivered", "outcome": "failed"}},
    )
    opened = await case("technical", "first")
    assert await feedback_cases.resolve_recovered_once() == 0
    assert (await status(opened))["status"] == "escalated"


async def test_error_state_alone_also_keeps_the_case_open():
    """Second, independent signal: the task callback itself was an error."""
    await register("err", submitted_at=1000)
    await ledger.collection().update_one(
        {"task_uid": "err"},
        {"$set": {"delivery_state": "delivered", "processing_state": "error"}},
    )
    opened = await case("technical", "err")
    assert await feedback_cases.resolve_recovered_once() == 0
    assert (await status(opened))["status"] == "escalated"


async def test_completed_result_still_closes_after_the_guard():
    await register("ok", submitted_at=1000)
    await ledger.collection().update_one(
        {"task_uid": "ok"},
        {"$set": {"delivery_state": "delivered", "processing_state": "completed"}},
    )
    opened = await case("technical", "ok")
    with patch("apps.bots.common.renderer_registry.get_renderer", return_value=AsyncMock()):
        assert await feedback_cases.resolve_recovered_once() == 1
    assert (await status(opened))["status"] == "resolved"


async def test_unresolved_failures_stay_counted_until_a_real_result():
    """Monitoring must not go quiet while a user is still without a result."""
    await register("lost", submitted_at=1000)
    await ledger.collection().update_one(
        {"task_uid": "lost"},
        {"$set": {"delivery_state": "delivered", "outcome": "failed"}},
    )
    await case("technical", "lost")
    await case("user_support", None)  # written by a user: not an automatic one
    assert await feedback_cases.unresolved_failure_count() == 1
    await feedback_cases.resolve_recovered_once()
    assert await feedback_cases.unresolved_failure_count() == 1  # error notice
    await ledger.collection().update_one(
        {"task_uid": "lost"},
        {"$set": {"outcome": None, "processing_state": "completed"}},
    )
    with patch(
        "apps.bots.common.renderer_registry.get_renderer", return_value=AsyncMock()
    ):
        await feedback_cases.resolve_recovered_once()
    assert await feedback_cases.unresolved_failure_count() == 0


async def test_older_or_other_users_results_do_not_close_a_case():
    await register("failed", submitted_at=2000)
    await ledger.collection().update_one(
        {"task_uid": "failed"}, {"$set": {"delivery_state": "escalated"}}
    )
    await register("older", submitted_at=1000)
    await register("someone-else", user="other", submitted_at=3000)
    for uid in ("older", "someone-else"):
        await ledger.collection().update_one(
            {"task_uid": uid}, {"$set": {"delivery_state": "delivered"}}
        )
    opened = await case("technical", "failed")
    assert await feedback_cases.resolve_recovered_once() == 0
    assert (await status(opened))["status"] == "escalated"


async def test_case_waits_while_its_own_task_is_still_being_resent():
    await register("stuck", submitted_at=1000)
    await ledger.collection().update_one(
        {"task_uid": "stuck"}, {"$set": {"delivery_state": "retry"}}
    )
    await register("newer", submitted_at=2000)
    await ledger.collection().update_one(
        {"task_uid": "newer"}, {"$set": {"delivery_state": "delivered"}}
    )
    opened = await case("delivery_uncertain", "stuck")
    assert await feedback_cases.resolve_recovered_once() == 0
    assert (await status(opened))["status"] == "escalated"


async def test_user_written_support_cases_are_never_auto_closed():
    await register("t1")
    await ledger.collection().update_one(
        {"task_uid": "t1"}, {"$set": {"delivery_state": "delivered"}}
    )
    support_case = await case("user_support", "t1", waiting_since=time.time())
    feedback = await case("unclassified", "t1")
    assert await feedback_cases.resolve_recovered_once() == 0
    assert (await status(support_case))["status"] == "escalated"
    assert (await status(feedback))["status"] == "escalated"


async def test_recovery_loop_closes_cases_for_recovered_tasks():
    await register("t1")
    await ledger.collection().update_one(
        {"task_uid": "t1"}, {"$set": {"delivery_state": "delivered"}}
    )
    opened = await case("technical", "t1")
    with patch("apps.ai.task_poller._handle_completed_task", AsyncMock()):
        await ledger.recover_once()
    assert (await status(opened))["status"] == "resolved"


async def test_oldest_unanswered_support_gauge_ignores_bot_opened_cases():
    from apps.bots.common import support

    now = 10_000.0
    await case("technical", "t-old", waiting_since=now - 5000)
    await case("delivery_uncertain", "t-old2", waiting_since=now - 4000)
    await case("user_support", None, waiting_since=now - 60)
    await support.refresh_metrics(now=now)
    assert support.OLDEST_UNANSWERED.value() == 60


async def test_one_request_is_counted_once_however_many_cases_it_opened():
    """Retries and re-runs of one message are one waiting user, not six."""
    for uid in ("a1", "a2", "a3"):
        await register(uid)
        await case("technical", uid, message_id="m-same")
    assert await feedback_cases.unresolved_failure_count() == 1


async def test_blocked_user_cases_become_unreachable_not_resolved():
    await register("b1")
    opened = await case("technical", "b1")
    assert await feedback_cases.unresolved_failure_count() == 1
    assert await feedback_cases.mark_unreachable("12") == 1
    closed = await status(opened)
    assert closed["status"] == "unreachable"  # never "resolved"
    assert closed.get("resolved_reason") is None
    assert await feedback_cases.unresolved_failure_count() == 0


async def test_unreachable_does_not_touch_other_chats_or_support_cases():
    await register("c1")
    mine = await case("technical", "c1")
    support = await case("user_support", None)
    assert await feedback_cases.mark_unreachable("999") == 0
    assert (await status(mine))["status"] == "escalated"
    assert await feedback_cases.mark_unreachable("12") == 1
    assert (await status(support))["status"] == "escalated"
