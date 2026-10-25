"""Durable delivery contracts, including crashes and ambiguous sends."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apps.ai import delivery_ledger as ledger
from apps.bots.common.models import TaskDelivery


@pytest.fixture(autouse=True)
async def clean_delivery(db):
    await TaskDelivery.delete_all()
    yield
    await TaskDelivery.delete_all()


async def register(uid="task"):
    await ledger.register(
        uid,
        "promptic",
        "owner",
        {
            "user_id": "owner",
            "workspace_id": "workspace",
            "platform": "telegram",
            "chat_id": 12,
            "reply_to_message_id": 5,
            "message_id": 6,
            "bot_name": "test",
        },
    )


async def test_definite_send_failure_can_retry_instead_of_waiting_one_hour():
    await register()
    token = await ledger.claim("task", now=100)
    assert token
    await ledger.failed("task", token, httpx.ConnectError("not connected"), now=100)
    assert await ledger.claim("task", now=104) is None
    assert await ledger.claim("task", now=105)


async def test_poll_and_webhook_cannot_both_claim():
    await register()
    claims = await asyncio.gather(ledger.claim("task"), ledger.claim("task"))
    assert sum(bool(c) for c in claims) == 1


async def test_timeout_is_uncertain_and_not_blindly_retried():
    await register()
    token = await ledger.claim("task", now=100)
    await ledger.failed("task", token, httpx.ReadTimeout("ambiguous"), now=100)
    assert (await ledger.get("task"))["delivery_state"] == "uncertain"
    assert await ledger.claim("task", now=5000) is None


async def test_crash_after_claim_requires_reconciliation():
    await register()
    assert await ledger.claim("task", now=100)
    assert await ledger.claim("task", now=10000) is None
    assert (await ledger.get("task"))["delivery_state"] == "uncertain"


async def test_receipt_survives_restart_and_prevents_resend():
    await register()
    token = await ledger.claim("task")
    await ledger.receipt("task", token, 77)
    await ledger.finish("task", token)
    assert (await ledger.get("task"))["message_ids"] == ["77"]
    assert await ledger.claim("task") is None


async def test_missing_receipt_cannot_be_marked_delivered():
    await register()
    token = await ledger.claim("task")
    with pytest.raises(ValueError):
        await ledger.finish("task", token)


async def test_callback_cannot_overwrite_original_owner_or_destination():
    await register()
    await ledger.register("task", "ocr", "attacker", {"chat_id": 999})
    record = await ledger.get("task")
    assert record["user_id"] == "owner" and record["meta_data"]["chat_id"] == 12


async def test_receipt_then_post_send_failure_does_not_resend():
    await register()
    token = await ledger.claim("task")
    await ledger.receipt("task", token, 77)
    await ledger.failed("task", token, RuntimeError("artifact persistence failed"))
    assert (await ledger.get("task"))["delivery_state"] == "uncertain"
    assert await ledger.claim("task") is None


async def test_retry_budget_is_bounded_and_delays_are_5_30_120():
    await register()
    now = 100
    for delay in (5, 30, 120):
        token = await ledger.claim("task", now=now)
        await ledger.failed("task", token, httpx.ConnectError("offline"), now=now)
        assert (await ledger.get("task"))["retry_at"] == now + delay
        now += delay
    token = await ledger.claim("task", now=now)
    await ledger.failed("task", token, httpx.ConnectError("offline"), now=now)
    assert (await ledger.get("task"))["delivery_state"] == "escalated"


async def test_redis_outage_keeps_trusted_pending_record():
    from apps.ai import pending_tasks

    with patch.object(pending_tasks, "get_redis", return_value=None):
        await pending_tasks.add("task", "ocr", "owner", {"chat_id": 12})
        record = await pending_tasks.get("task")
        assert record["meta_data"]["chat_id"] == 12
        assert len(await pending_tasks.all_pending()) == 1


async def test_completed_callback_failure_is_retried_through_the_shared_path():
    from apps.ai import routes
    from apps.ai.schemas import TaskWebhookPayload

    await register()
    payload = TaskWebhookPayload(uid="task", task_status="completed", result="answer")
    with patch.object(
        routes,
        "_deliver_result_inner",
        AsyncMock(side_effect=httpx.ConnectError("offline")),
    ):
        await routes._deliver_result(payload, "promptic")
    assert (await ledger.get("task"))["delivery_state"] == "retry"


async def test_delivery_retry_reuses_prepared_result_without_another_model_call():
    from apps.ai import routes
    from apps.ai.schemas import TaskWebhookPayload
    from apps.bots.common.renderer_registry import register_renderer

    await register()
    register_renderer("test", AsyncMock())
    payload = TaskWebhookPayload(uid="task", task_status="completed", result="source")
    calls = 0

    async def send(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("not connected")
        await ledger.note_receipt(77)

    with (
        patch.object(
            routes,
            "_transform_completed_result",
            AsyncMock(return_value=("prepared", "source")),
        ) as transform,
        patch.object(routes, "_deliver_completed_content", send),
    ):
        await routes._deliver_result(payload, "promptic")
        await ledger.collection().update_one(
            {"task_uid": "task"}, {"$set": {"retry_at": 0}}
        )
        await routes._deliver_result(payload, "promptic")
    transform.assert_awaited_once()
    assert (await ledger.get("task"))["delivery_state"] == "delivered"


async def _deliver_blog_draft(published: bool):
    from apps.ai import routes
    from apps.ai.schemas import TaskWebhookPayload
    from apps.bots.common.renderer_registry import register_renderer

    await ledger.register(
        "blog",
        "promptic",
        "blog-automation",
        {
            "user_id": "blog-automation",
            "platform": "telegram",
            "chat_id": 12,
            "message_id": 6,
            "bot_name": "test",
            "action_name": "blog_article",
            "blog_publish": True,
            "blog_token": "tok",
        },
    )
    renderer = AsyncMock()
    register_renderer("test", renderer)
    payload = TaskWebhookPayload(uid="blog", task_status="completed", result="{}")
    # The real finish only edits the admin's approval message; it never sends,
    # so no messenger receipt is recorded by the send path.
    with patch(
        "apps.bots.blog_automation.finish_async_publish",
        AsyncMock(return_value=published),
    ) as finish:
        await routes._deliver_result(payload, "promptic")
    finish.assert_awaited_once()
    return await ledger.get("blog")


async def test_published_blog_article_is_delivered_not_escalated():
    row = await _deliver_blog_draft(published=True)
    assert row["delivery_state"] == "delivered"
    assert row["attempts"] == 1


async def test_failed_blog_publish_escalates_once_with_a_clear_cause():
    row = await _deliver_blog_draft(published=False)
    assert row["delivery_state"] == "escalated"
    assert row["failure_type"] == "BlogPublishFailedError"
    assert await ledger.claim("blog") is None
