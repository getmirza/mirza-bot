"""The founder's hello to new users and the check-in when they go quiet."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from apps.bots.common import blocked, outreach, renderer_registry
from apps.bots.common.models import (
    BotOutreach,
    BotUser,
    FeedbackCase,
    MessageLog,
    TaskDelivery,
)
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
    for timer in ("_winback_scan_at", "_return_scan_at", "_remind_scan_at"):
        monkeypatch.setattr(outreach, timer, 0.0)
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


# --- the reminder to a quiet user (owner, 2026-12-27) ----------------------


def said(
    direction: str, content: str, at: float, kind: str = "text", task: str = ""
) -> dict:
    return {
        "uid": uuid.uuid4().hex,
        "platform": "telegram",
        "chat_id": CHAT,
        "direction": direction,
        "content": content,
        "content_type": kind,
        "sender_is_bot": direction == "outbound",
        "created_at": datetime.fromtimestamp(at, UTC),
    } | ({"task_uid": task} if task else {})


async def log(*messages: tuple) -> None:
    """Write a chat: (direction, content[, kind[, task]]) in order, a minute apart."""
    rows = [
        said(m[0], m[1], NOON - 10 * DAY + 60 * i, *m[2:])
        for i, m in enumerate(messages)
    ]
    await MessageLog.get_pymongo_collection().insert_many(rows)


START = ("inbound", "/start")
WELCOME = ("outbound", "سلام، من میرزام 👋")
VOICE = ("inbound", "", "voice")
# A task's answer in words, and one as a file.
RESULT = ("outbound", "متن ویس: امروز درباره‌ی فصل سه حرف زدیم", "text", "task-1")
FILE = ("outbound", "📄 فایل پاسخ", "document")
NO_CREDIT = ("outbound", outreach.text("messages.free_choice_question"))
ASK_FREE = ("outbound", outreach.text("messages.free_offer_question"))
REFUSED = ("outbound", outreach.text("messages.insufficient_credits"))
FREE_OK = ("outbound", outreach.text("messages.free_choice_accepted"))
PAID = ("outbound", outreach.text("messages.purchase_charged", coins=100, unit="سکه"))
PACKAGES = ("outbound", "بسته‌های خرید سکه")
HELLO = ("outbound", outreach.text("messages.outreach_hello"))
WORKING = ("outbound", "دارم فایلت رو دریافت می‌کنم", "text", "task-1")
# All that a free-model tap on a task leaves in the log.
REPLAYED = ("outbound", outreach.text("messages.processing"))
# The user's own words can hold the words of a refusal.
QUOTING = (
    "outbound",
    "متن ویس: گفت " + outreach.text("messages.free_choice_question"),
    "text",
    "task-1",
)


QUOTED_LINE = (
    "outbound",
    "متن ویس:\n" + outreach.text("messages.free_choice_question"),
    "text",
    "task-1",
)


def joined(days_ago: float = 10) -> dict:
    return {
        "platform": "telegram",
        "chat_id": CHAT,
        "started_at": NOON - days_ago * DAY,
    }


@pytest.mark.parametrize(
    ("chat", "stage"),
    [
        ((), "quiet"),
        ((START, WELCOME), "silent"),
        ((START, WELCOME, VOICE, RESULT), "served"),
        ((START, WELCOME, VOICE, FILE), "served"),
        ((START, WELCOME, VOICE, NO_CREDIT), "wall"),
        ((START, WELCOME, VOICE, ASK_FREE), "wall"),
        ((START, WELCOME, VOICE, NO_CREDIT, PACKAGES), "wall"),
        ((START, WELCOME, VOICE, NO_CREDIT, FREE_OK, RESULT), "served"),
        ((START, WELCOME, VOICE, NO_CREDIT, PAID, RESULT), "served"),
        ((START, WELCOME, VOICE, RESULT, VOICE, NO_CREDIT), "wall"),
        ((START, WELCOME, VOICE, WORKING), "quiet"),
        # The free model was taken and the answer came, with no "accepted" line.
        ((START, WELCOME, VOICE, ASK_FREE, WORKING, RESULT), "served"),
        ((START, WELCOME, VOICE, NO_CREDIT, FILE), "served"),
        # It was taken, and nothing came: "half way" is not known any more.
        ((START, WELCOME, VOICE, NO_CREDIT, FREE_OK), "quiet"),
        ((START, WELCOME, VOICE, ASK_FREE, REPLAYED), "quiet"),
        # They tried again after the refusal, and that try is not known to have failed.
        ((START, WELCOME, VOICE, NO_CREDIT, VOICE, WORKING), "quiet"),
        # A refusal that offers no free way is not followed by a promise of one.
        ((START, WELCOME, VOICE, REFUSED), "quiet"),
        ((START, WELCOME, VOICE, RESULT, VOICE, REFUSED), "served"),
        ((START, WELCOME, VOICE, QUOTING), "served"),
        ((START, WELCOME, VOICE, QUOTED_LINE), "served"),
        # The sample voice of the first run is the bot's, not the user's work.
        ((START, WELCOME, ("outbound", "", "voice")), "silent"),
        # Menu buttons, commands and what the bot says by itself are not work.
        ((START, WELCOME, ("inbound", "تعرفه و قیمت‌ها"), PACKAGES), "silent"),
        (
            (START, WELCOME, ("inbound", outreach.button("buy_credits")), PACKAGES),
            "silent",
        ),
        ((START, WELCOME, ("inbound", "/support"), PACKAGES), "silent"),
        ((START, WELCOME, HELLO), "silent"),
        ((START, WELCOME, VOICE, WORKING, HELLO), "quiet"),
        ((START, WELCOME, VOICE, ("outbound", "الان نشد، دوباره بفرست")), "quiet"),
        # A written question is a try, so "you sent nothing" is not said.
        ((START, WELCOME, ("inbound", "میرزا چه کارهایی می‌کنه؟"), PACKAGES), "quiet"),
    ],
)
async def test_the_stage_says_only_what_the_log_proves(chat, stage):
    if chat:
        await log(*chat)
    assert await outreach._stage(joined(), NOON) == stage


async def test_an_old_account_is_never_told_it_sent_nothing():
    """The log is 30 days long; before that the user may have worked a lot."""
    await log(START, WELCOME)
    assert await outreach._stage(joined(days_ago=200), NOON) == "quiet"
    assert await outreach._stage(joined(days_ago=29), NOON) == "silent"


async def test_a_new_user_with_only_the_sample_voice_has_sent_nothing():
    """Through the real first-run code and the renderer that writes the log."""
    from apps.bots.common import trial
    from apps.bots.common.message_log import LoggingRenderer

    await log(START, WELCOME)
    inner = SimpleNamespace(send_voice=AsyncMock(), send_inline_text=AsyncMock())
    bot = SimpleNamespace(
        renderer=LoggingRenderer(inner, platform="telegram", bot_name="mirza")
    )
    assert await trial.send_offer(bot, CHAT, "fa")
    inner.send_voice.assert_awaited_once()
    assert await outreach._stage(joined(), NOON) == "silent"


async def test_the_error_of_a_failed_task_is_not_a_result():
    """Its notice carries the task id like an answer does."""
    notice = ("outbound", "توی این فایل صدای واضحی پیدا نکردم", "text", "task-9")
    await TaskDelivery.get_pymongo_collection().insert_one({
        "uid": uuid.uuid4().hex,
        "task_uid": "task-9",
        "outcome": "failed",
    })
    await log(START, WELCOME, VOICE, ASK_FREE, notice)
    assert await outreach._stage(joined(), NOON) == "wall"
    await MessageLog.get_pymongo_collection().delete_many({})
    await log(START, WELCOME, VOICE, notice)
    assert await outreach._stage(joined(), NOON) == "quiet"


async def test_failed_notes_still_leave_the_transcript_as_a_result():
    """The follow-up failed, and the transcript went out under its task id."""
    await TaskDelivery.get_pymongo_collection().insert_one({
        "uid": uuid.uuid4().hex,
        "task_uid": "task-1",
        "outcome": "failed",
        "meta_data": {"auto_structure_failed": True},
    })
    await log(START, WELCOME, VOICE, RESULT)
    assert await outreach._stage(joined(), NOON) == "served"


async def test_a_voice_logged_without_its_sender_is_still_work():
    voice = said("inbound", "", NOON - 5 * DAY, "voice")
    del voice["sender_is_bot"]
    await log(START, WELCOME)
    await MessageLog.get_pymongo_collection().insert_one(voice)
    assert await outreach._stage(joined(), NOON) == "quiet"


async def test_a_user_who_works_in_a_group_is_neither_silent_nor_quiet(renderer):
    await arrive(NOON - 10 * DAY - 3600)
    await BotOutreach.get_pymongo_collection().update_many(
        {}, {"$set": {"hello_at": NOON - 10 * DAY}}
    )
    await log(START, WELCOME)

    def in_group(at: float) -> dict:
        return said("inbound", "", at, "voice") | {
            "chat_id": "-100777",
            "platform_user_id": CHAT,
        }

    await MessageLog.get_pymongo_collection().insert_one(in_group(NOON - 5 * DAY))
    assert await outreach._stage(await row(), NOON) == "quiet"
    # Five days ago is quiet; yesterday is not.
    await MessageLog.get_pymongo_collection().insert_one(in_group(NOON - DAY))
    assert await outreach.run_once(NOON) == 0


@pytest.mark.parametrize("locale", ["fa", "en"])
@pytest.mark.parametrize("key", outreach._FREE_ASKED + outreach._NO_CREDIT)
async def test_every_no_credit_answer_is_known(key, locale):
    """None of them is taken for a result; only the free offers make a wall."""
    numbers = dict.fromkeys(
        ("quota", "unit", "headroom", "debt", "required", "shortfall"), "5"
    )
    refusal = outreach.text(f"messages.{key}", locale=locale, **numbers)
    await log(START, WELCOME, VOICE, ("outbound", refusal, "text", "task-1"))
    wall = "wall" if key in outreach._FREE_ASKED else "quiet"
    assert await outreach._stage(joined(), NOON) == wall


async def remind(renderer, *chat: tuple) -> tuple[str, list[list[str]]]:
    """Let a user go quiet after this chat; return the reminder and its buttons."""
    await arrive(NOON - 10 * DAY - 3600)
    await BotOutreach.get_pymongo_collection().update_many(
        {}, {"$set": {"hello_at": NOON - 10 * DAY}}
    )
    await log(*chat)
    assert await outreach.run_once(NOON) == 1
    _chat, body, keyboard = renderer.send_inline_text.await_args.args
    return body, [[b.callback_data for b in row] for row in keyboard.rows]


async def test_a_user_who_sent_nothing_is_shown_what_to_send(renderer):
    body, buttons = await remind(renderer, START, WELCOME)
    assert body == outreach.text("messages.outreach_remind_silent")
    assert (await row())["stage"] == "silent"
    # They never got a result, so they are not asked to judge one.
    assert buttons == [
        ["outreach:why:price"],
        ["outreach:why:confused"],
        ["outreach:why:no_need", "outreach:why:other_tool"],
        ["support:hello"],
        ["outreach:mute"],
    ]


async def test_a_user_who_got_a_result_can_say_it_was_not_good(renderer):
    body, buttons = await remind(renderer, START, WELCOME, VOICE, RESULT)
    assert body == outreach.text("messages.outreach_remind_served")
    assert buttons[0] == ["outreach:why:quality", "outreach:why:price"]


async def test_a_user_out_of_credit_is_told_of_the_free_model(renderer):
    body, _ = await remind(renderer, START, WELCOME, VOICE, NO_CREDIT)
    assert body == outreach.text("messages.outreach_remind_wall")
    assert (await row())["stage"] == "wall"


@pytest.mark.parametrize("locale", ["fa", "en"])
def test_no_text_names_a_button_the_user_may_not_see(locale):
    """Two keyboards offer the free model, each with its own label."""
    labels = [
        outreach.button(key, locale)
        # Two free-model keyboards, and the menu a user sees only after signup.
        for key in ("free_offer_use", "free_choice_confirm", "support")
    ]
    keys = [f"outreach_remind_{stage}" for stage in outreach.STAGES]
    keys += [f"outreach_said_{reason}" for reason in (*outreach.REASONS, "mute")]
    for key in keys:
        body = outreach.text(f"messages.{key}", locale=locale, answer_button="✍️")
        assert "{" not in body, key
        assert not any(label in body for label in labels), key


def test_a_tap_under_a_reminder_shows_no_working_toast():
    from apps.bots.common import actions

    assert actions.processing_text_for_callback("outreach:why:price", "fa") == ""
    assert actions.processing_text_for_callback("outreach:mute", "fa") == ""


def tap(data: str) -> SimpleNamespace:
    return SimpleNamespace(platform="telegram", chat_id=CHAT, data=data, message_id=5)


def ctx() -> SimpleNamespace:
    return SimpleNamespace(
        bot_name="mirza",
        renderer=SimpleNamespace(send_text=AsyncMock(), send_inline_text=AsyncMock()),
    )


async def test_a_tapped_reason_is_kept_and_counted_once(renderer):
    await remind(renderer, START, WELCOME, VOICE, RESULT)
    before = outreach.REASONS_TOTAL.value(
        platform="telegram", stage="served", reason="price"
    )
    bot = ctx()
    assert await outreach.handle_callback(tap("outreach:why:price"), bot, "fa")
    assert await outreach.handle_callback(tap("outreach:why:price"), bot, "fa")
    assert await outreach.handle_callback(tap("outreach:why:no_need"), bot, "fa")
    assert sorted((await row())["reasons"]) == ["no_need", "price"]
    after = outreach.REASONS_TOTAL.value(
        platform="telegram", stage="served", reason="price"
    )
    assert after - before == 1
    answer = bot.renderer.send_text.await_args_list[0].args[1]
    assert answer == outreach.text("messages.outreach_said_price")
    # "I did not get it" points at a button that is under the reminder itself.
    await outreach.handle_callback(tap("outreach:why:confused"), bot, "fa")
    assert (
        outreach.button("outreach_answer") in bot.renderer.send_text.await_args.args[1]
    )


async def test_not_good_asks_for_a_sentence_that_goes_to_the_founder(renderer):
    from apps.bots.common import support

    await remind(renderer, START, WELCOME, VOICE, RESULT)
    assert not await support.has_pending(tap(""), "mirza")
    bot = ctx()
    await outreach.handle_callback(tap("outreach:why:quality"), bot, "fa")
    assert await support.has_pending(tap(""), "mirza")
    # Their next message is taken for the founder, so they can call it off.
    _chat, body, keyboard = bot.renderer.send_inline_text.await_args.args
    assert body == outreach.text("messages.outreach_said_quality")
    assert [[b.callback_data for b in r] for r in keyboard.rows] == [
        [support.CANCEL_CALLBACK]
    ]


async def test_no_more_messages_is_kept(renderer):
    await arrive(NOON - 600)
    bot = ctx()
    assert await outreach.handle_callback(tap("outreach:mute"), bot, "fa")
    assert (await row())["stopped"] == "muted"
    assert await outreach.run_once(NOON + 3600) == 0
    assert await outreach.run_once(NOON + 9 * DAY) == 0
    assert bot.renderer.send_text.await_args.args[1] == outreach.text(
        "messages.outreach_said_mute"
    )


async def test_a_button_that_is_not_ours_is_left_alone(renderer):
    bot = ctx()
    assert not await outreach.handle_callback(tap("outreach:why:spam"), bot, "fa")
    assert not await outreach.handle_callback(tap("support:hello"), bot, "fa")
    bot.renderer.send_text.assert_not_awaited()


async def test_support_passes_the_tap_on(renderer):
    from apps.bots.common import support

    await remind(renderer, START, WELCOME, VOICE, RESULT)
    assert await support.handle_callback(tap("outreach:why:no_need"), ctx(), "fa")
    assert list((await row())["reasons"]) == ["no_need"]


async def test_coming_back_is_noted_once_and_only_for_work(renderer, monkeypatch):
    await remind(renderer, START, WELCOME, VOICE, RESULT)

    def counted() -> float:
        return outreach.RETURNS.value(platform="telegram", stage="served")

    before = counted()
    # The sentence the reminder asked for is an answer, not a return.
    await MessageLog.get_pymongo_collection().insert_one(
        said("inbound", "نتیجه‌ی فایل آخرم خیلی غلط داشت", NOON + DAY)
    )
    monkeypatch.setattr(outreach, "_return_scan_at", 0.0)
    await outreach.run_once(NOON + 2 * DAY)
    assert (await row()).get("returned_at") is None
    await MessageLog.get_pymongo_collection().insert_one(
        said("inbound", "", NOON + 3 * DAY, "voice")
    )
    for _ in range(2):
        monkeypatch.setattr(outreach, "_return_scan_at", 0.0)
        await outreach.run_once(NOON + 4 * DAY)
    assert (await row())["returned_at"] == NOON + 3 * DAY
    assert counted() - before == 1


# --- users from before the founder messages -------------------------------


@pytest.fixture
def old_users(renderer, monkeypatch):
    """Three accounts from long ago, and the switch for them turned on."""
    monkeypatch.setattr(Settings, "outreach_winback", True)
    with patch.object(
        renderer_registry, "find_platform_renderer", return_value=("mirza", renderer)
    ):
        yield renderer


async def join(*chats: str, days_ago: float = 90, **more: object) -> None:
    await BotUser.get_pymongo_collection().insert_many([
        {
            "uid": uuid.uuid4().hex,
            "platform": "telegram",
            "platform_user_id": chat,
            "created_at": datetime.fromtimestamp(NOON - days_ago * DAY, UTC),
            **more,
        }
        for chat in chats
    ])


async def test_an_old_user_gets_the_reminder_once_and_no_hello(old_users):
    await join(CHAT)
    assert await outreach.run_once(NOON) == 1
    assert await outreach.run_once(NOON + DAY) == 0
    kept = await row()
    assert kept["source"] == "winback"
    assert kept["hello_at"] is None
    assert kept["stage"] == "quiet"
    body = old_users.send_inline_text.await_args.args[1]
    assert body == outreach.text("messages.outreach_remind_quiet")


async def test_old_users_are_left_alone_unless_switched_on(old_users, monkeypatch):
    monkeypatch.setattr(Settings, "outreach_winback", False)
    await join(CHAT)
    assert await outreach.run_once(NOON) == 0
    assert await row() is None


async def test_switching_off_stops_the_old_users_already_taken_in(
    old_users, monkeypatch
):
    monkeypatch.setattr(outreach, "WINBACK_PER_DAY", 1)
    await join(CHAT, "5552")
    assert await outreach.run_once(NOON) == 1
    monkeypatch.setattr(Settings, "outreach_winback", False)
    assert await outreach.run_once(NOON + 2 * DAY) == 0


async def test_only_a_few_old_users_a_day(old_users, monkeypatch):
    monkeypatch.setattr(outreach, "WINBACK_PER_DAY", 2)
    await join(CHAT, "5552", "5553")
    assert await outreach.run_once(NOON) == 2
    assert await outreach.run_once(NOON + 3600) == 0
    assert await outreach.run_once(NOON + DAY + 60) == 1


async def test_blocked_recent_and_admin_accounts_are_not_taken_in(
    old_users, monkeypatch
):
    monkeypatch.setattr(Settings, "admin_chat_id", "5553")
    await join("5552", blocked_at=NOON - DAY)
    await join("5553")
    await join("5554", days_ago=1)
    assert await outreach.run_once(NOON) == 0
    assert await BotOutreach.get_pymongo_collection().count_documents({}) == 0


async def test_an_active_old_user_is_not_reminded(old_users):
    await join(CHAT)
    await MessageLog.get_pymongo_collection().insert_one(
        said("inbound", "", NOON - DAY, "voice")
    )
    assert await outreach.run_once(NOON) == 0
    assert await outreach.run_once(NOON + 3 * DAY) == 1


async def test_old_users_who_left_take_no_place_of_the_day(old_users, monkeypatch):
    monkeypatch.setattr(outreach, "WINBACK_PER_DAY", 1)
    await join("9001", "9002")
    old_users.send_inline_text.side_effect = [UserIsBlocked(), SimpleNamespace(id=5)]
    with (
        patch.object(blocked, "_tell_admin", AsyncMock()),
        patch.object(blocked, "mark_user_blocked", AsyncMock()),
    ):
        assert await outreach.run_once(NOON) == 1
    assert await outreach._winback_left(NOON) == 0


async def test_an_outage_does_not_open_the_day_to_every_old_user(
    old_users, monkeypatch
):
    """A send that failed may have arrived, so it keeps its place."""
    monkeypatch.setattr(outreach, "WINBACK_PER_DAY", 2)
    await join("9001", "9002", "9003", "9004")
    old_users.send_inline_text.side_effect = TimeoutError()
    for scan in range(4):
        monkeypatch.setattr(outreach, "_remind_scan_at", 0.0)
        monkeypatch.setattr(outreach, "_paused_until", 0.0)
        await outreach.run_once(NOON + scan)
    tried = await BotOutreach.get_pymongo_collection().count_documents({
        "checkin_at": {"$ne": None}
    })
    assert tried == 2


async def test_an_old_user_who_left_is_not_reported_one_by_one(old_users):
    old_users.send_inline_text.side_effect = UserIsBlocked()
    await join(CHAT)
    with (
        patch.object(blocked, "_tell_admin", AsyncMock()) as tell,
        patch.object(blocked, "mark_user_blocked", AsyncMock()) as mark,
    ):
        assert await outreach.run_once(NOON) == 0
    tell.assert_not_awaited()
    mark.assert_awaited_once_with("telegram", CHAT)
    assert (await row())["stopped"] == "blocked"


async def test_a_new_user_still_gets_the_hello_first(old_users):
    await arrive(NOON - 2 * 3600)
    assert await outreach.run_once(NOON) == 1
    body = old_users.send_inline_text.await_args.args[1]
    assert body == outreach.text("messages.outreach_hello")


# --- a look at the reminders, and the daily report --------------------------


async def test_the_admin_can_look_at_every_reminder(monkeypatch):
    monkeypatch.setattr(Settings, "admin_chat_id", CHAT)
    bot = ctx()
    assert await outreach.preview(start(), bot, "fa")
    sent = bot.renderer.send_inline_text.await_args_list
    assert [call.args[1] for call in sent] == [
        outreach.text(
            f"messages.outreach_remind_{stage}",
            free_button=outreach.button("free_offer_use"),
        )
        for stage in outreach.STAGES
    ]
    data = [b.callback_data for call in sent for r in call.args[2].rows for b in r]
    assert all(d.endswith(":p") for d in data if d.startswith("outreach:"))


async def test_nobody_else_can_unless_the_bot_is_a_test_bot(monkeypatch):
    monkeypatch.setattr(Settings, "admin_chat_id", "1")
    bot = ctx()
    assert not await outreach.preview(start(), bot, "fa")
    bot.renderer.send_inline_text.assert_not_awaited()
    monkeypatch.setattr(Settings, "outreach_preview", True)
    assert await outreach.preview(start(), bot, "fa")


async def test_a_tap_in_the_preview_answers_and_keeps_nothing(renderer):
    from apps.bots.common import support

    await arrive(NOON - 600)
    bot = ctx()
    assert await outreach.handle_callback(tap("outreach:why:quality:p"), bot, "fa")
    assert await outreach.handle_callback(tap("outreach:mute:p"), bot, "fa")
    assert bot.renderer.send_inline_text.await_count == 1
    assert bot.renderer.send_text.await_count == 1
    kept = await row()
    assert kept["reasons"] == {}
    assert kept.get("stopped") is None
    assert not await support.has_pending(tap(""), "mirza")


async def test_the_daily_report_says_what_the_reminders_did(renderer, monkeypatch):
    from apps.ai import needs_report

    await remind(renderer, START, WELCOME, VOICE, RESULT)
    monkeypatch.setattr(outreach.time, "time", lambda: NOON + 60)
    await outreach.handle_callback(tap("outreach:why:price"), ctx(), "fa")
    await MessageLog.get_pymongo_collection().insert_one(
        said("inbound", "", NOON + DAY, "voice")
    )
    monkeypatch.setattr(outreach, "_return_scan_at", 0.0)
    await outreach.run_once(NOON + 2 * DAY)
    told = await outreach.summary(NOON - 3600)
    assert told == {
        "sent": {"served": 1},
        "reasons": {"price": 1},
        "returned": 1,
        "sent_total": 1,
        "returned_total": 1,
    }
    facts = needs_report.Facts(
        hours=24, requests=[], feedback=[], active_users=0, reminders=told
    )
    lines = needs_report._reminder_lines(facts)
    assert lines[1] == (
        "📣 یادآوری به کاربران ساکت: 1 فرستاده شد (نتیجه گرفته بود ×1)"
        " · 1 نفر دوباره کار فرستادند"
    )
    assert lines[2] == "  جواب‌های یک‌لمسی: گران بود ×1"
    assert lines[3] == "  از ابتدا: 1 یادآوری، 1 نفر برگشتند"
    assert "📣" in needs_report.compose(facts)


async def test_the_report_does_not_count_a_reminder_nobody_got(old_users):
    old_users.send_inline_text.side_effect = UserIsBlocked()
    await join(CHAT)
    with (
        patch.object(blocked, "_tell_admin", AsyncMock()),
        patch.object(blocked, "mark_user_blocked", AsyncMock()),
    ):
        await outreach.run_once(NOON)
    told = await outreach.summary(NOON - 3600)
    assert told["sent"] == {}
    assert told["sent_total"] == 0


async def test_a_reason_is_counted_on_the_day_it_was_said(renderer, monkeypatch):
    await remind(renderer, START, WELCOME, VOICE, RESULT)
    monkeypatch.setattr(outreach.time, "time", lambda: NOON + 60)
    await outreach.handle_callback(tap("outreach:why:price"), ctx(), "fa")
    monkeypatch.setattr(outreach.time, "time", lambda: NOON + DAY + 60)
    await outreach.handle_callback(tap("outreach:why:no_need"), ctx(), "fa")
    await outreach.handle_callback(tap("outreach:why:price"), ctx(), "fa")
    assert (await outreach.summary(NOON))["reasons"] == {"price": 1, "no_need": 1}
    assert (await outreach.summary(NOON + DAY))["reasons"] == {"no_need": 1}


async def test_the_daily_report_is_silent_when_no_reminder_went():
    from apps.ai import needs_report

    told = await outreach.summary(NOON)
    facts = needs_report.Facts(
        hours=24, requests=[], feedback=[], active_users=0, reminders=told
    )
    assert needs_report._reminder_lines(facts) == []


async def test_the_command_reaches_the_preview_and_no_one_else(monkeypatch):
    from apps.bots.common import support

    monkeypatch.setattr(Settings, "admin_chat_id", CHAT)
    bot = ctx()
    assert await support.handle_message(start(), bot, "/reminders", "fa")
    assert bot.renderer.send_inline_text.await_count == len(outreach.STAGES)
    monkeypatch.setattr(Settings, "admin_chat_id", "1")
    stranger = ctx()
    assert not await support.handle_message(start(), stranger, "/reminders", "fa")
    stranger.renderer.send_inline_text.assert_not_awaited()
