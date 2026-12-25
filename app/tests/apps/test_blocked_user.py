"""
A user who blocked the bot (contract: delivery, owner decision 2026-11-07).

Real case, 2026-11-06: a user blocked the bot while two PDFs were read. Each
send failed, every retry opened a new case (six), the admin got six notices,
and the finished results stayed charged.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import delivery_ledger as ledger
from apps.bots.common import blocked, feedback_cases
from apps.bots.common.models import BotUser, FeedbackCase, TaskDelivery
from apps.bots.common.unreachable import is_user_unreachable, note_send_failure

CHAT = 8672465282


class UserIsBlocked(Exception):  # ruff: ignore[error-suffix-on-exception-name] -- pyrogram's name
    """Same class name as pyrogram's error."""


@pytest.fixture(autouse=True)
async def clean(db):
    for model in (TaskDelivery, FeedbackCase, BotUser):
        await model.get_pymongo_collection().delete_many({})
    yield
    for model in (TaskDelivery, FeedbackCase, BotUser):
        await model.get_pymongo_collection().delete_many({})


@pytest.fixture
def admin():
    with patch.object(blocked, "_tell_admin", AsyncMock()) as mock:
        yield mock


@pytest.fixture
def refund():
    with patch.object(blocked, "request_refund", AsyncMock(return_value=True)) as mock:
        yield mock


async def user() -> None:
    await BotUser.get_pymongo_collection().insert_one({
        "platform": "telegram",
        "platform_user_id": str(CHAT),
        "telegram_user_id": str(CHAT),
        "user_id": "owner",
    })


async def bot_user() -> dict:
    return await BotUser.get_pymongo_collection().find_one({
        "platform_user_id": str(CHAT)
    })


async def task(uid: str, *, processing_state: str = "completed", **extra) -> str:
    """Register a task ready to send; return the claim token of its attempt."""
    meta = {
        "platform": "telegram",
        "chat_id": CHAT,
        "reply_to_message_id": 11285,
        "message_id": 11286,
        "bot_name": "test",
        "platform_user_id": str(CHAT),
    }
    await ledger.register(uid, "ocr", "owner", meta)
    await ledger.collection().update_one(
        {"task_uid": uid}, {"$set": {"processing_state": processing_state, **extra}}
    )
    token = await ledger.claim(uid)
    assert token
    return token


async def row(uid: str) -> dict:
    return await ledger.get(uid)


async def open_case(uid: str) -> dict:
    await feedback_cases.register(
        platform="telegram",
        bot_name="test",
        chat_id=str(CHAT),
        message_id="11285",
        user_id="owner",
        platform_user_id=str(CHAT),
        task_uid=uid,
        kind="technical",
    )
    await feedback_cases.collection().update_many({}, {"$set": {"status": "escalated"}})
    return await feedback_cases.collection().find_one({"task_uid": uid})


def test_blocked_wording_of_both_messengers_is_recognised():
    assert is_user_unreachable(UserIsBlocked("x"))
    assert is_user_unreachable(RuntimeError("[400 USER_IS_BLOCKED] - blocked"))
    assert is_user_unreachable(RuntimeError("Forbidden: bot was blocked by the user"))
    assert not is_user_unreachable(RuntimeError("Bad Request: message is too long"))


async def test_blocked_send_is_held_not_retried_and_opens_no_case(admin, refund):
    await user()
    old = await open_case("old-task")
    token = await task("t1")

    await ledger.failed("t1", token, UserIsBlocked("USER_IS_BLOCKED"))
    held = await row("t1")
    assert held["delivery_state"] == "unreachable"
    assert held["refund_state"] == "pending"
    refund.assert_awaited_once_with("t1")

    # The recovery loop neither retries it nor opens a new case for it.
    with patch("apps.ai.task_poller._handle_completed_task", AsyncMock()) as resend:
        await ledger.recover_once()
    resend.assert_not_awaited()
    assert await feedback_cases.collection().count_documents({"task_uid": "t1"}) == 0
    # Old cases close honestly, never as "resolved".
    closed = await feedback_cases.collection().find_one({"case_id": old["case_id"]})
    assert closed["status"] == "unreachable"
    assert await feedback_cases.unresolved_failure_count() == 0
    assert (await bot_user())["blocked_at"] > 0
    admin.assert_awaited_once()
    assert "بلاک" in admin.await_args.args[2]


async def test_a_caught_file_send_error_is_held_too(admin, refund):
    """_deliver_as_file swallows the error; the ledger only sees 'no output'."""
    await user()
    token = await task("t2")
    with ledger.sending("t2", token):
        await note_send_failure(
            __import__("logging").getLogger("t"),
            "Failed to send result document",
            UserIsBlocked("USER_IS_BLOCKED"),
            CHAT,
        )
    await ledger.failed("t2", token, RuntimeError("No confirmed final output"))
    assert (await row("t2"))["delivery_state"] == "unreachable"
    refund.assert_awaited_once_with("t2")


async def test_admin_hears_once_per_block_not_per_request(admin, refund):
    await user()
    for uid in ("a", "b"):
        token = await task(uid)
        await ledger.failed(uid, token, UserIsBlocked("x"))
    assert admin.await_count == 1


async def test_an_error_notice_is_not_refunded_again(admin, refund):
    """A failed task was already refunded by ai-toolkit when it failed."""
    await user()
    token = await task("t3", processing_state="error", outcome="failed")
    await ledger.failed("t3", token, UserIsBlocked("x"))
    assert (await row("t3"))["delivery_state"] == "unreachable"
    refund.assert_not_awaited()
    assert "خطا" in admin.await_args.args[2]


async def test_a_failed_refund_is_retried_by_the_recovery_loop(admin):
    await user()
    token = await task("t4")
    with patch.object(blocked, "request_refund", AsyncMock(return_value=False)):
        await ledger.failed("t4", token, UserIsBlocked("x"))
    assert (await row("t4"))["refund_state"] == "pending"
    with patch.object(blocked, "request_refund", AsyncMock(return_value=True)) as again:
        assert await blocked.retry_refunds_once() == 1
    again.assert_awaited_once_with("t4")


async def test_returning_user_gets_ready_results_and_admin_is_told(admin, refund):
    await user()
    for uid, state in (("r1", "completed"), ("r2", "error")):
        token = await task(uid, processing_state=state)
        await ledger.failed(uid, token, UserIsBlocked("x"))
    admin.reset_mock()

    assert await blocked.on_return("telegram", str(CHAT), CHAT) == 1
    queued = await row("r1")
    assert queued["delivery_state"] == "retry"
    assert queued["retry_at"] <= time.time()
    assert queued["attempts"] == 0
    # The old error notice is not resent.
    assert (await row("r2"))["delivery_state"] == "unreachable"
    assert "blocked_at" not in await bot_user()
    admin.assert_awaited_once()
    # The next message from the same user changes nothing.
    assert await blocked.on_return("telegram", str(CHAT), CHAT) == 0
    assert admin.await_count == 1


async def test_ordinary_messages_cost_nothing_when_no_one_is_blocked(admin):
    await user()
    assert await blocked.on_return("telegram", CHAT, CHAT) == 0
    admin.assert_not_awaited()


async def test_blocking_again_after_returning_is_held_again(admin, refund):
    await user()
    token = await task("t5")
    await ledger.failed("t5", token, UserIsBlocked("x"))
    await blocked.on_return("telegram", CHAT, CHAT)
    token = await ledger.claim("t5")
    await ledger.failed("t5", token, UserIsBlocked("x"))
    held = await row("t5")
    assert held["delivery_state"] == "unreachable"
    assert held["user_returned_at"] is None
    assert await blocked.on_return("telegram", CHAT, CHAT) == 1


async def test_other_failures_keep_their_retry_rules(admin, refund):
    import httpx

    token = await task("t6")
    await ledger.failed("t6", token, httpx.ConnectError("down"))
    assert (await row("t6"))["delivery_state"] == "retry"
    refund.assert_not_awaited()


async def test_any_message_from_the_user_starts_the_return(admin, refund):
    from apps.bots.common.events import MessageEvent, Sender
    from apps.bots.common.message_log import log_inbound

    await user()
    token = await task("t7")
    await ledger.failed("t7", token, UserIsBlocked("x"))
    event = MessageEvent(
        platform="telegram",
        chat_id=CHAT,
        message_id=12000,
        text="/start",
        sender=Sender(id=CHAT),
    )
    await log_inbound(event, bot_name="test")
    assert (await row("t7"))["delivery_state"] == "retry"


@pytest.mark.parametrize(
    ("status", "body", "settled", "state"),
    [
        (200, {"outcome": "refunded", "refunded": 1}, True, "refunded"),
        # ai-toolkit main (before the outcome answers) says 200 {"refunded": 0}
        # for a refund that is pending, in conflict or needs review: not refunded.
        (200, {"refunded": 0}, False, "pending"),
        (200, {"refunded": 1}, False, "pending"),
        (200, {}, False, "pending"),
        (200, {"outcome": "something_new", "refunded": 1}, False, "pending"),
        (404, {"detail": "task not found"}, True, "not_charged"),
        # An ai-toolkit without the refund route: try again later.
        (404, {"detail": "Not Found"}, False, "pending"),
        (503, {"detail": "down"}, False, "pending"),
        # ai-toolkit (2026-11-13): a refund saas has not accepted is never a 200.
        (503, {"outcome": "pending", "refunded": 0}, False, "pending"),
        (409, {"outcome": "needs_review", "needs_review": 1}, False, "needs_review"),
        (409, {"detail": "task is still running"}, False, "pending"),
        (200, {"outcome": "pending", "refunded": 0}, False, "pending"),
        (200, {"outcome": "refunded", "refunded": 2}, True, "refunded"),
    ],
)
async def test_refund_answers(status, body, settled, state, monkeypatch):
    import contextlib

    import httpx

    from server.config import Settings

    monkeypatch.setattr(Settings, "mirza_events_api_key", "k")
    await task("t8")
    await ledger.collection().update_one(
        {"task_uid": "t8"}, {"$set": {"refund_state": "pending"}}
    )
    calls = []

    class Client:
        async def post(self, url, **kwargs):
            calls.append((url, kwargs["json"], kwargs["headers"]))
            return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    @contextlib.asynccontextmanager
    async def fake_client(**_):
        yield Client()

    monkeypatch.setattr(blocked, "toolkit_client", fake_client)
    assert await blocked.request_refund("t8") is settled
    assert (await row("t8"))["refund_state"] == state
    assert calls == [
        (
            "/billing/tasks/t8/refund",
            {"reason": "undelivered"},
            {"X-Mirza-Events-Key": "k"},
        )
    ]


def _toolkit_says(monkeypatch, status, body):
    """Make the real request_refund talk to a fake ai-toolkit."""
    import contextlib

    import httpx

    from server.config import Settings

    monkeypatch.setattr(Settings, "mirza_events_api_key", "k")

    class Client:
        async def post(self, url, **kwargs):
            return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    @contextlib.asynccontextmanager
    async def fake_client(**_):
        yield Client()

    monkeypatch.setattr(blocked, "toolkit_client", fake_client)


async def test_the_admin_is_not_told_the_cost_was_returned_when_it_was_not(
    admin, monkeypatch
):
    """Pending (503) and needs_review (409) must never read as «refunded»."""
    for uid, status, body in (
        ("p1", 503, {"outcome": "pending"}),
        ("r1", 409, {"outcome": "needs_review"}),
    ):
        await BotUser.get_pymongo_collection().delete_many({})
        await user()
        token = await task(uid)
        _toolkit_says(monkeypatch, status, body)
        await ledger.failed(uid, token, UserIsBlocked("x"))
        text = admin.await_args.args[2]
        assert "هزینه‌اش برگشت داده شد" not in text, uid
        assert (await row(uid))["refund_state"] == (
            "pending" if status == 503 else "needs_review"
        )
    assert "بررسی دستی" in text


async def test_needs_review_stops_the_retries_and_is_flagged_once(admin, monkeypatch):
    await user()
    token = await task("r2")
    _toolkit_says(monkeypatch, 503, {"outcome": "pending"})
    await ledger.failed("r2", token, UserIsBlocked("x"))
    admin.reset_mock()

    _toolkit_says(monkeypatch, 409, {"outcome": "needs_review"})
    assert await blocked.retry_refunds_once() == 0
    assert (await row("r2"))["refund_state"] == "needs_review"
    assert "بررسی دستی" in admin.await_args.args[2]

    admin.reset_mock()
    assert await blocked.retry_refunds_once() == 0  # no longer retried
    admin.assert_not_awaited()


async def test_a_pending_refund_is_settled_when_toolkit_finishes_it(admin, monkeypatch):
    await user()
    token = await task("p2")
    _toolkit_says(monkeypatch, 503, {"outcome": "pending"})
    await ledger.failed("p2", token, UserIsBlocked("x"))
    assert (await row("p2"))["refund_state"] == "pending"

    _toolkit_says(monkeypatch, 200, {"outcome": "refunded", "refunded": 1})
    assert await blocked.retry_refunds_once() == 1
    assert (await row("p2"))["refund_state"] == "refunded"
