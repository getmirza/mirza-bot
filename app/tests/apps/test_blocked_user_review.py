"""
A refund that needs a person is told to the admin durably and exactly once.

Review of PR #68 (2026-11-13): the notice was sent after the state was saved
(a restart in between lost it), a failed send was swallowed, two overlapping
passes both sent it, and a returning user made the bot claim the cost had been
returned while the refund was still pending.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

from apps.bots.common import blocked, feedback_cases

pytestmark = pytest.mark.asyncio

RETURNED = "قبلاً برگشت داده شده بود"
SENT = "هزینه‌اش برگشت داده شد"


@pytest.fixture
def clock(monkeypatch):
    """Return a clock the tests move; blocked.time.time() reads it."""
    now = [1_800_000_000.0]
    monkeypatch.setattr(blocked, "time", SimpleNamespace(time=lambda: now[0]))
    return now


@pytest.fixture
def world(monkeypatch, clock):
    database = AsyncMongoMockClient().review_bot
    monkeypatch.setattr(blocked, "_ledger", lambda: database.delivery)
    monkeypatch.setattr(
        blocked.BotUser, "get_pymongo_collection", lambda: database.users
    )
    monkeypatch.setattr(feedback_cases, "mark_unreachable", AsyncMock())
    monkeypatch.setattr(blocked.Settings, "mirza_events_api_key", "fixture")
    admin = AsyncMock(return_value=True)
    monkeypatch.setattr(blocked, "_tell_admin", admin)
    return database, admin


async def seed(database, task="t"):
    await database.users.update_one(
        {"platform": "telegram", "platform_user_id": "123"},
        {"$setOnInsert": {"platform": "telegram", "platform_user_id": "123"}},
        upsert=True,
    )
    row = {
        "task_uid": task,
        "processing_state": "completed",
        "delivery_state": "unreachable",
        "refund_state": None,
        "meta_data": {
            "platform": "telegram",
            "platform_user_id": "123",
            "chat_id": 123,
            "bot_name": "fixture",
        },
    }
    await database.delivery.insert_one(dict(row))
    return row


def toolkit_says(monkeypatch, status, outcome, gate=None, **extra):
    calls = []

    async def post(path, **kwargs):
        calls.append(path)
        if gate is not None:
            if len(calls) == 2:
                gate.set()
            await gate.wait()
        body = {"outcome": outcome, "refunded": int(status == 200), **extra}
        return httpx.Response(
            status, json=body, request=httpx.Request("POST", "https://x.invalid" + path)
        )

    @asynccontextmanager
    async def client(**kwargs):
        yield SimpleNamespace(post=post)

    monkeypatch.setattr(blocked, "toolkit_client", client)
    return calls


async def state(database, task="t"):
    return await database.delivery.find_one({"task_uid": task})


async def to_needs_review(database, admin, monkeypatch, *, notice_ok=True):
    """Block (503 pending), then ai-toolkit says needs_review; admin not told yet."""
    row = await seed(database)
    toolkit_says(monkeypatch, 503, "pending")
    await blocked.on_unreachable(row)
    admin.reset_mock()
    toolkit_says(monkeypatch, 409, "needs_review")


async def test_a_failed_admin_send_is_retried_until_it_is_delivered(
    world, monkeypatch, clock
):
    database, admin = world
    await to_needs_review(database, admin, monkeypatch)
    admin.return_value = False  # the messenger is down

    await blocked.retry_refunds_once()
    row = await state(database)
    assert row["refund_state"] == "needs_review"
    assert not row.get("review_notified_at")  # not recorded as told

    admin.return_value = True
    clock[0] += 7200  # the failed notice waits (backoff) before its next try
    await blocked.retry_refunds_once()
    assert (await state(database))["review_notified_at"]
    delivered = admin.await_count
    await blocked.retry_refunds_once()
    assert admin.await_count == delivered  # told, and not again


async def test_a_restart_between_the_saved_state_and_the_notice_loses_nothing(
    world, monkeypatch
):
    database, admin = world
    await to_needs_review(database, admin, monkeypatch)
    admin.side_effect = asyncio.CancelledError("restart")
    with pytest.raises(asyncio.CancelledError):
        await blocked.retry_refunds_once()
    assert not (await state(database)).get("review_notified_at")

    admin.side_effect = None
    admin.return_value = True
    await blocked.retry_refunds_once()  # the process is back
    assert (await state(database))["review_notified_at"]


async def test_a_hard_kill_after_the_claim_is_recovered_when_the_lease_ends(
    world, monkeypatch
):
    database, admin = world
    await to_needs_review(database, admin, monkeypatch)
    await blocked.retry_refunds_once()  # a first call may have set needs_review
    await database.delivery.update_one(
        {"task_uid": "t"},
        {
            "$unset": {"review_notified_at": ""},
            "$set": {
                "review_claim_owner": "dead",
                "review_claim_at": 1.0,
            },  # never finished
        },
    )
    admin.reset_mock()

    await blocked.retry_refunds_once()

    assert admin.await_count == 1


async def test_overlapping_passes_send_exactly_one_notice(world, monkeypatch):
    database, admin = world
    row = await seed(database)
    toolkit_says(monkeypatch, 503, "pending")
    await blocked.on_unreachable(row)
    admin.reset_mock()
    release = asyncio.Event()

    async def slow_send(*args, **kwargs):
        await release.wait()
        return True

    admin.side_effect = slow_send
    toolkit_says(monkeypatch, 409, "needs_review", gate=asyncio.Event())

    first = asyncio.create_task(blocked.retry_refunds_once())
    second = asyncio.create_task(blocked.retry_refunds_once())
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.gather(first, second)

    assert admin.await_count == 1


async def test_return_while_the_refund_is_pending_does_not_claim_it_was_returned(
    world, monkeypatch
):
    database, admin = world
    row = await seed(database)
    toolkit_says(monkeypatch, 503, "pending")
    await blocked.on_unreachable(row)

    await blocked.on_return("telegram", 123)

    text = admin.await_args.args[2]
    assert RETURNED not in text
    assert "هنوز" in text  # still being returned


async def test_return_after_a_settled_refund_still_says_it_was_returned(
    world, monkeypatch
):
    database, admin = world
    row = await seed(database)
    toolkit_says(monkeypatch, 200, "refunded")
    await blocked.on_unreachable(row)

    await blocked.on_return("telegram", 123)

    assert RETURNED in admin.await_args.args[2]


async def test_return_with_a_refund_that_needs_review_says_it_was_not_returned(
    world, monkeypatch
):
    database, admin = world
    row = await seed(database)
    toolkit_says(monkeypatch, 409, "needs_review")
    await blocked.on_unreachable(row)

    await blocked.on_return("telegram", 123)

    text = admin.await_args.args[2]
    assert RETURNED not in text and "بررسی دستی" in text


async def test_a_return_does_not_stop_the_refund_recovery(world, monkeypatch):
    database, _admin = world
    row = await seed(database)
    calls = toolkit_says(monkeypatch, 503, "pending")
    await blocked.on_unreachable(row)
    await blocked.on_return("telegram", 123)  # delivery_state becomes "retry"
    before = len(calls)

    await blocked.retry_refunds_once()
    assert len(calls) == before + 1

    toolkit_says(monkeypatch, 200, "refunded")
    assert await blocked.retry_refunds_once() == 1
    assert (await state(database))["refund_state"] == "refunded"


async def test_the_first_report_still_tells_the_admin_once(world, monkeypatch):
    database, admin = world
    row = await seed(database)
    toolkit_says(monkeypatch, 409, "needs_review")
    await blocked.on_unreachable(row)
    for _ in range(3):
        await blocked.retry_refunds_once()
    assert admin.await_count == 1
    assert "بررسی دستی" in admin.await_args.args[2]
    assert (await state(database))["review_notified_at"]
