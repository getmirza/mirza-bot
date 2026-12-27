"""A stopped request is said where the user and the owner can see it."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.ai import delivery_ledger, routes
from apps.bots.common import context, models

pytestmark = pytest.mark.asyncio


async def _stopped(submitted_at: float) -> None:
    await models.TaskDelivery.get_pymongo_collection().delete_many({})
    await models.MessageLog.get_pymongo_collection().delete_many({})
    await models.TaskDelivery(
        task_uid="t1",
        task_type="ocr",
        user_id="u1",
        submitted_at=submitted_at,
        outcome="failed",
        failure_reason="insufficient_quota",
        meta_data={
            "platform": "telegram",
            "chat_id": 1,
            "file_name_hint": "book.pdf",
        },
    ).insert()


async def _show(renderer: AsyncMock) -> None:
    await routes._show_task_error(
        renderer,
        payload=SimpleNamespace(uid="t1"),
        meta={
            "platform": "telegram",
            "chat_id": 1,
            "message_id": 8,
            "reply_to_message_id": 7,
            "bot_name": "b",
        },
        error_text="no coins",
        raw_error="insufficient_quota:1:5",
        upstream_credit=False,
        insufficient=True,
        notify_admin=False,
    )


async def test_the_reason_is_sent_again_when_the_chat_moved_on() -> None:
    now = datetime.now(UTC)
    await _stopped((now - timedelta(minutes=1)).timestamp())
    await models.MessageLog(
        chat_id="1", bot_name="b", content_type="text", content="?"
    ).insert()
    renderer = AsyncMock()
    await _show(renderer)
    assert renderer.send_inline_text.await_args.args[1] == "no coins"
    assert renderer.send_inline_text.await_args.kwargs["reply_to"] == 7


async def test_a_quiet_chat_gets_one_message() -> None:
    await _stopped((datetime.now(UTC) + timedelta(minutes=1)).timestamp())
    renderer = AsyncMock()
    await _show(renderer)
    renderer.edit_message.assert_awaited_once()
    renderer.send_inline_text.assert_not_awaited()


async def test_recent_failures_name_the_file_and_the_cause() -> None:
    await _stopped(datetime.now(UTC).timestamp())
    lines = await delivery_ledger.recent_failures("telegram", "1")
    assert lines == ["book.pdf: اعتبار کافی نبود"]
    assert await delivery_ledger.recent_failures("telegram", "2") == []


async def test_the_chat_and_the_owner_alert_carry_the_cause() -> None:
    await _stopped(datetime.now(UTC).timestamp())
    event = SimpleNamespace(platform="telegram", chat_type="private", chat_id=1)
    note = await context.recent_activity_note(event, "u1")
    assert note and "book.pdf: اعتبار کافی نبود" in note


async def test_a_replayed_request_is_no_longer_stopped() -> None:
    await _stopped(datetime.now(UTC).timestamp())
    await models.TaskDelivery(
        task_uid="t2",
        task_type="ocr",
        user_id="u1",
        submitted_at=datetime.now(UTC).timestamp(),
        meta_data={"platform": "telegram", "chat_id": 1, "retry_of": "t1"},
    ).insert()
    assert await delivery_ledger.recent_failures("telegram", "1") == []
