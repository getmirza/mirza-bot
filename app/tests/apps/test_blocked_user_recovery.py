"""
Recovery of blocked-user refunds: money first, fair, durable, bounded.

Review of PR #68, third round (2026-11-13).
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from apps.bots.common import blocked
from apps.bots.common.models import TaskDelivery
from tests.apps import test_blocked_user_review as review

# The fixtures and helpers of the sibling module (pytest finds fixtures by name).
clock, world = review.clock, review.world
seed, state, toolkit_says = review.seed, review.state, review.toolkit_says

pytestmark = pytest.mark.asyncio


async def put(database, task, **fields):
    row = {
        "task_uid": task,
        "processing_state": "completed",
        "delivery_state": "unreachable",
        "meta_data": {
            "platform": "telegram",
            "platform_user_id": "123",
            "chat_id": 123,
            "bot_name": "fixture",
        },
        **fields,
    }
    await database.delivery.insert_one(row)


async def test_failing_admin_notices_do_not_starve_a_pending_refund(
    world, monkeypatch, clock
):
    database, admin = world
    admin.return_value = False  # every admin send fails
    for i in range(60):
        await put(database, f"review-{i:02}", refund_state="needs_review")
    await put(database, "money", refund_state="pending")
    calls = toolkit_says(monkeypatch, 503, "pending")

    sends = []
    for _ in range(3):
        before = admin.await_count
        await blocked.retry_refunds_once()
        sends.append(admin.await_count - before)

    assert "/billing/tasks/money/refund" in calls  # money was asked first
    # A pass sends a bounded number of notices, and a failed one waits: 3 passes
    # try 60 different rows once each, never the same row twice.
    assert all(count <= blocked.NOTICE_BATCH for count in sends)
    assert admin.await_count == sum(sends) <= 60


async def test_a_failed_notice_backs_off_and_does_not_block_others(
    world, monkeypatch, clock
):
    database, admin = world
    admin.return_value = False
    await put(database, "bad", refund_state="needs_review")
    await blocked.retry_refunds_once()
    first = admin.await_count
    await blocked.retry_refunds_once()  # same moment: still waiting
    assert admin.await_count == first

    clock[0] += 3600 * 2
    await put(database, "good", refund_state="needs_review")
    admin.return_value = True
    await blocked.retry_refunds_once()
    assert (await state(database, "good"))["review_notified_at"]


async def test_many_pending_refunds_are_asked_in_turn(world, monkeypatch, clock):
    database, _admin = world
    for i in range(60):
        await put(database, f"p{i:02}", refund_state="pending")
    calls = toolkit_says(monkeypatch, 503, "pending")

    await blocked.retry_refunds_once()
    clock[0] += 1
    await blocked.retry_refunds_once()

    assert len(set(calls)) == 60  # nobody waits behind the first 50 forever


async def test_live_claims_do_not_use_the_batch(world, monkeypatch, clock):
    database, _admin = world
    for i in range(blocked.NOTICE_BATCH + 5):
        await put(
            database,
            f"claimed-{i:02}",
            refund_state="needs_review",
            review_claim_owner="someone",
            review_claim_at=clock[0],  # claimed just now: not eligible
        )
    await put(database, "free", refund_state="needs_review")

    await blocked.retry_refunds_once()

    assert (await state(database, "free"))["review_notified_at"]


async def test_an_expired_sender_cannot_clear_a_newer_claim(world, monkeypatch, clock):
    database, admin = world
    await put(database, "t", refund_state="needs_review")
    a_started, a_release = asyncio.Event(), asyncio.Event()
    b_started, b_release = asyncio.Event(), asyncio.Event()
    sends: list[str] = []

    async def send(platform, bot_name, body):
        who = "A" if not sends else "B"
        sends.append(who)
        (a_started if who == "A" else b_started).set()
        await (a_release if who == "A" else b_release).wait()
        if who == "A":
            raise RuntimeError("A fails")
        return True

    admin.side_effect = send
    a = asyncio.create_task(blocked._notify_review("t"))
    await a_started.wait()
    clock[0] += blocked.REVIEW_CLAIM_LEASE + 1  # A's claim has expired
    b = asyncio.create_task(blocked._notify_review("t"))
    await b_started.wait()

    a_release.set()
    await a  # A fails: its cleanup must not touch B's claim
    await blocked._notify_review("t")  # C
    assert sends == ["A", "B"]  # C found B's live claim and did not send

    b_release.set()
    await b
    assert (await state(database))["review_notified_at"]


async def test_a_send_that_hangs_is_cut_before_its_claim_can_expire(
    world, monkeypatch, clock
):
    assert blocked.REVIEW_SEND_TIMEOUT < blocked.REVIEW_CLAIM_LEASE
    database, admin = world
    await put(database, "t", refund_state="needs_review")

    async def hang(*args):
        await asyncio.sleep(3600)

    admin.side_effect = hang
    monkeypatch.setattr(blocked, "REVIEW_SEND_TIMEOUT", 0.05)

    await blocked._notify_review("t")

    row = await state(database)
    assert not row.get("review_notified_at")
    assert not row.get("review_claim_owner")  # released
    assert row["next_notice_at"] > clock[0]


async def test_a_missing_renderer_is_a_failed_send_not_a_delivered_one(
    world, monkeypatch, clock
):
    database, _admin = world
    monkeypatch.undo()  # use the real _tell_admin
    await put(database, "t", refund_state="needs_review")
    with (
        patch("apps.ai.routes._admin_chat_id_for_platform", return_value="42"),
        patch("apps.bots.common.renderer_registry.get_renderer", return_value=None),
        patch(
            "apps.bots.common.renderer_registry.get_renderer_for_platform",
            return_value=None,
        ),
    ):
        assert await blocked._tell_admin("telegram", "fixture", "x") is False
    # No admin set up at all: nobody to retry for.
    with patch("apps.ai.routes._admin_chat_id_for_platform", return_value=None):
        assert await blocked._tell_admin("telegram", "fixture", "x") is True


async def test_the_recovery_filters_have_indexes():
    keys = [
        list(index.document["key"].keys())
        for index in TaskDelivery.Settings.indexes
        if hasattr(index, "document")
    ]
    assert ["refund_state", "last_refund_try_at"] in keys
    assert ["refund_state", "review_notified_at", "next_notice_at"] in keys


async def test_the_backoff_is_part_of_the_claim_for_every_caller(
    world, monkeypatch, clock
):
    database, admin = world
    admin.return_value = False  # the messenger is down
    await put(database, "t", refund_state="needs_review")

    for _ in range(4):  # direct calls, not only the sweep
        await blocked._notify_review("t")

    assert admin.await_count == 1
    clock[0] += 3600
    admin.return_value = True
    await blocked._notify_review("t")
    assert admin.await_count == 2
    assert (await state(database, "t"))["review_notified_at"]


async def test_repeated_reports_of_one_block_do_not_resend_during_the_backoff(
    world, monkeypatch, clock
):
    database, admin = world
    admin.return_value = False
    toolkit_says(monkeypatch, 409, "needs_review")
    for _ in range(4):
        row = await seed(database, "same")
        await blocked.on_unreachable(row)
        await database.delivery.delete_many({"task_uid": "same", "refund_state": None})

    assert admin.await_count == 1


async def test_a_partly_returned_refund_tells_the_admin_how_much_came_back(
    world, monkeypatch, clock
):
    database, admin = world
    row = await seed(database)
    toolkit_says(
        monkeypatch,
        409,
        "needs_review",
        returned_amount="1",
        manual_amount="3.5",
    )

    await blocked.on_unreachable(row)

    text = admin.await_args.args[2]
    assert "1 سکه" in text and "3.5 سکه" in text
    saved = await state(database)
    assert (saved["refund_returned_amount"], saved["refund_manual_amount"]) == (
        "1",
        "3.5",
    )
    # The return message keeps the same truth.
    await blocked.on_return("telegram", 123)
    assert "1 سکه" in admin.await_args.args[2]


async def test_coins_written_to_an_expired_pack_are_named_in_the_admin_message(
    world, monkeypatch, clock
):
    database, admin = world
    row = await seed(database)
    toolkit_says(
        monkeypatch,
        409,
        "needs_review",
        returned_amount="3",
        manual_amount="0",
        unusable_amount="2",
    )

    await blocked.on_unreachable(row)

    text = admin.await_args.args[2]
    assert "3 سکه برگشت داده شد" in text
    assert "2 سکه فقط روی بستهٔ منقضی نوشته شد و قابل خرج نیست" in text
    assert "0 سکه" not in text  # a zero part is not mentioned
    saved = await state(database)
    assert saved["refund_unusable_amount"] == "2"


async def test_all_three_parts_are_named_when_all_exist(world, monkeypatch, clock):
    database, admin = world
    row = await seed(database)
    toolkit_says(
        monkeypatch,
        409,
        "needs_review",
        returned_amount="1",
        manual_amount="3.5",
        unusable_amount="2",
    )

    await blocked.on_unreachable(row)

    text = admin.await_args.args[2]
    assert "1 سکه برگشت داده شد" in text
    assert "3.5 سکه به بررسی دستی نیاز دارد" in text
    assert "2 سکه فقط روی بستهٔ منقضی نوشته شد و قابل خرج نیست" in text
    await blocked.on_return("telegram", 123)
    assert "2 سکه" in admin.await_args.args[2]
