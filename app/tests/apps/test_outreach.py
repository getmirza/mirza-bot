"""The founder's hello to new users and the check-in when they go quiet."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from apps.bots.common import blocked, outreach, renderer_registry
from apps.bots.common.models import BotOutreach, BotUser, FeedbackCase, MessageLog
from server.config import Settings

CHAT = "5551"
# Noon in Tehran today, so the night rule does not depend on when tests run.
NOON = (
    datetime
    .now(ZoneInfo("Asia/Tehran"))
    .replace(hour=12, minute=0, second=0, microsecond=0)
    .timestamp()
)
DAY = 86400


class UserIsBlocked(Exception):  # ruff: ignore[exception-class-without-error-suffix] -- pyrogram's name
    """Same class name as pyrogram's error."""


@pytest.fixture(autouse=True)
async def clean(db, monkeypatch):
    monkeypatch.setattr(Settings, "outreach_enabled", True)
    monkeypatch.setattr(outreach, "_paused_until", 0.0)
    for model in (BotOutreach, BotUser, FeedbackCase, MessageLog):
        await model.get_pymongo_collection().delete_many({})


@pytest.fixture
def renderer():
    fake = SimpleNamespace(
        send_inline_text=AsyncMock(return_value=SimpleNamespace(id=77))
    )
    with patch.object(renderer_registry, "get_renderer", return_value=fake):
        yield fake


def start(chat_type: str = "private") -> SimpleNamespace:
    return SimpleNamespace(
        platform="telegram",
        chat_id=CHAT,
        chat_type=chat_type,
        sender=SimpleNamespace(id=int(CHAT), username="someone"),
        reply_to=None,
        file=None,
    )


async def arrive(at: float) -> None:
    await outreach.note_start(start(), "mirza")
    await BotOutreach.get_pymongo_collection().update_many(
        {}, {"$set": {"started_at": at}}
    )


async def row() -> dict:
    return await BotOutreach.get_pymongo_collection().find_one({"chat_id": CHAT})


async def test_hello_goes_once_after_an_hour(renderer):
    await arrive(NOON - 600)
    assert await outreach.run_once(NOON) == 0
    assert await outreach.run_once(NOON + 3600) == 1
    assert await outreach.run_once(NOON + 7200) == 0
    assert (await row())["message_ids"] == ["77"]


async def test_no_message_at_night(renderer):
    await arrive(NOON - DAY)
    assert await outreach.run_once(NOON + 11 * 3600) == 0


async def test_off_by_default(renderer, monkeypatch):
    monkeypatch.setattr(Settings, "outreach_enabled", False)
    await outreach.note_start(start(), "mirza")
    assert await row() is None


async def test_groups_and_old_users_are_left_alone(renderer):
    await outreach.note_start(start("group"), "mirza")
    await MessageLog.get_pymongo_collection().insert_one({
        "platform": "telegram",
        "chat_id": CHAT,
        "direction": "inbound",
        "created_at": datetime.fromtimestamp(NOON - 10 * DAY, UTC),
    })
    await outreach.note_start(start(), "mirza")
    assert await row() is None


async def test_checkin_only_for_a_quiet_user(renderer):
    await arrive(NOON - 2 * 3600)
    await outreach.run_once(NOON)
    later = NOON + 4 * DAY
    await MessageLog.get_pymongo_collection().insert_one({
        "platform": "telegram",
        "chat_id": CHAT,
        "direction": "inbound",
        "created_at": datetime.fromtimestamp(later - DAY, UTC),
    })
    assert await outreach.run_once(later) == 0
    assert await outreach.run_once(later + 3 * DAY) == 1
    assert await outreach.run_once(later + 9 * DAY) == 0


async def test_blocked_user_is_reported_to_the_admin_once(renderer):
    renderer.send_inline_text.side_effect = UserIsBlocked()
    await BotUser.get_pymongo_collection().insert_one({
        "platform": "telegram",
        "platform_user_id": CHAT,
        "phone_number": "+989120000000",
    })
    await arrive(NOON - 2 * 3600)
    with patch.object(blocked, "_tell_admin", AsyncMock()) as tell:
        assert await outreach.run_once(NOON) == 0
        assert await outreach.run_once(NOON + DAY) == 0
    tell.assert_awaited_once()
    assert "@someone" in tell.await_args.args[2]
    assert "+989120000000" in tell.await_args.args[2]


async def test_reply_to_the_hello_is_recognised(renderer):
    await arrive(NOON - 2 * 3600)
    await outreach.run_once(NOON)
    event = start()
    event.reply_to = SimpleNamespace(message_id=77)
    assert await outreach.is_reply(event, "mirza")
    event.reply_to = SimpleNamespace(message_id=78)
    assert not await outreach.is_reply(event, "mirza")


async def test_known_user_without_a_log_is_not_new(renderer):
    await BotUser.get_pymongo_collection().insert_one({
        "platform": "telegram",
        "platform_user_id": CHAT,
        "created_at": datetime.fromtimestamp(NOON - 90 * DAY, UTC),
    })
    await outreach.note_start(start(), "mirza")
    assert await row() is None


async def test_first_short_typed_answer_is_taken_once(renderer, monkeypatch):
    await arrive(NOON - 2 * 3600)
    await outreach.run_once(NOON)
    monkeypatch.setattr(outreach.time, "time", lambda: NOON + 60)
    assert not await outreach.is_typed_answer(start(), "mirza", "https://a.ir/x")
    assert not await outreach.is_typed_answer(start(), "mirza", "x" * 600)
    assert await outreach.is_typed_answer(start(), "mirza", "for my classes")
    assert not await outreach.is_typed_answer(start(), "mirza", "and a question")


@pytest.mark.parametrize(
    "request_text",
    [
        "خلاصه تهیه کن بشدت کامل باشه الان میاد",
        "اینارو تبدیل کن به جزوه",
        "این دو تا رو ادغام کن",
        "میشه ترجمه‌ش کنی؟",
        "پی دی اف بده",
        "متنش رو برام بنویس",
    ],
)
async def test_a_work_request_is_not_taken_as_an_answer(
    renderer, monkeypatch, request_text
):
    await arrive(NOON - 2 * 3600)
    await outreach.run_once(NOON)
    monkeypatch.setattr(outreach.time, "time", lambda: NOON + 60)
    assert not await outreach.is_typed_answer(start(), "mirza", request_text)
    # What follows belongs to the request, not to the founder.
    assert not await outreach.is_typed_answer(start(), "mirza", "کامل باشه")


@pytest.mark.parametrize(
    "feedback",
    [
        "کار خلاصه‌تون عالیه",
        "خلاصه‌ش خوب نمیشه",
        "تبدیل به متن نمی‌شه",
        "در مورد ربات می‌خواستم بگم عالیه",
    ],
)
async def test_feedback_about_the_work_is_still_an_answer(
    renderer, monkeypatch, feedback
):
    await arrive(NOON - 2 * 3600)
    await outreach.run_once(NOON)
    monkeypatch.setattr(outreach.time, "time", lambda: NOON + 60)
    assert await outreach.is_typed_answer(start(), "mirza", feedback)


async def test_a_reply_to_another_message_is_not_an_answer(renderer, monkeypatch):
    await arrive(NOON - 2 * 3600)
    await outreach.run_once(NOON)
    monkeypatch.setattr(outreach.time, "time", lambda: NOON + 60)
    event = start()
    event.reply_to = SimpleNamespace(message_id="18837")
    assert not await outreach.is_typed_answer(event, "mirza", "همه‌ی اینا")


async def test_rate_limit_stops_the_batch_and_retries_later(renderer):
    class FloodWait(Exception):  # ruff: ignore[error-suffix-on-exception-name]
        value = 60

    renderer.send_inline_text.side_effect = FloodWait()
    await arrive(NOON - 2 * 3600)
    assert await outreach.run_once(NOON) == 0
    assert (await row())["hello_at"] is None
    renderer.send_inline_text.side_effect = None
    assert await outreach.run_once(NOON + 30) == 0
    assert await outreach.run_once(NOON + 61) == 1
