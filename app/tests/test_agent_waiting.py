"""An order sent beside its file waits for the file's result and runs once."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from apps.bots.agent import config, planner, runner, waiting
from apps.bots.common import context, models
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handlers.messages import _is_long_paste_for_actions
from tests.test_agent import _ctx, _event, _plan, _renderer, _result

PRESS = "apps.bots.common.callbacks.dispatcher.handle_callback_event"


@pytest_asyncio.fixture(autouse=True)
async def clean(db: None) -> AsyncIterator[None]:
    for model in (
        models.Message, models.Artifact, models.AgentCommand, models.AgentPending,
        models.TaskDelivery, models.MessageLog,
    ):  # fmt: skip
        await model.get_pymongo_collection().delete_many({})
    with patch.object(config, "enabled_users", lambda: frozenset({"u1"})):
        yield


async def _upload(message_id: int, seconds_ago: float = 3, name: str = "a.m4a") -> None:
    row = models.MessageLog(
        direction="inbound", platform="telegram", bot_name="t", chat_id="1",
        message_id=str(message_id), content_type="audio", file_name=name,
    )  # fmt: skip
    await row.insert()
    await models.MessageLog.get_pymongo_collection().update_one(
        {"uid": row.uid},
        {"$set": {"created_at": datetime.now(UTC) - timedelta(seconds=seconds_ago)}},
    )


async def _task(uid: str, file_id: int, **fields: object) -> None:
    meta = {
        "platform": "telegram", "chat_id": 1, "bot_name": "t",
        "reply_to_message_id": file_id, "platform_user_id": "9", "locale": "fa",
        **fields.pop("meta", {}),
    }  # fmt: skip
    values = {"task_type": "transcribe", "user_id": "u1", "submitted_at": time.time()}
    await models.TaskDelivery(
        task_uid=uid, meta_data=meta, **{**values, **fields}
    ).insert()


async def _say(
    sentence: str, tool: str | None, message_id: int = 50, *, during: object = None
) -> tuple:
    """Say it to the bot; ``during`` runs while the sentence is being read."""
    renderer = _renderer()
    plan = _plan(tool)
    if during is not None:

        async def slow(*_args: object, **_kwargs: object) -> planner.Plan:
            await during()
            return planner.Plan(tool)

        plan = AsyncMock(side_effect=slow)
    with patch.object(planner, "plan", plan):
        handled = await runner.try_handle(
            replace(_event(sentence), message_id=message_id), _ctx(renderer),
            sentence=sentence, usso_uid="u1", bot_user=None, workspace_id=None,
            locale="fa",
        )  # fmt: skip
    return handled, renderer, plan


async def _deliver(uid: str, result_id: int) -> list[tuple[str, int]]:
    """The task's result reached the user: return the buttons pressed on it."""
    await models.TaskDelivery.get_pymongo_collection().update_one(
        {"task_uid": uid},
        {"$set": {"delivery_state": "delivered", "message_ids": [str(result_id)]}},
    )
    pressed: list[tuple[str, int]] = []

    async def fake(event: CallbackEvent, ctx: object) -> None:
        assert str(event.sender.id) == "9"
        pressed.append((event.data, event.message_id))

    with (
        patch(PRESS, fake),
        patch(
            "apps.bots.common.renderer_registry.get_renderer",
            lambda _name: _renderer(),
        ),
    ):
        await waiting.run_for_task(uid)
    return pressed


@pytest.mark.asyncio
class TestOrderAfterTheFile:
    async def test_seconds_after_the_upload_it_waits_and_then_runs_once(self) -> None:
        # The real case: the order came 3 s after the voice, before any task.
        await _upload(40)
        handled, renderer, plan = await _say("به جزوه‌ی کامل تبدیل کن", "structure")
        assert handled is True
        assert plan.await_args.args[2] is True  # the planner knows of the file
        assert "جزوه" in renderer.send_text.await_args.args[1]
        await _task("t1", 40)
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:structure", 60)]
        assert await _deliver("t1", 60) == []
        row = await models.AgentCommand.find_one({"tool": "structure"})
        assert row.status == "done" and row.target_message_id == "60"

    async def test_a_running_file_wins_over_an_older_result(self) -> None:
        await _result(30, 5)
        await _task("t1", 40)
        with patch(PRESS, AsyncMock()) as press:
            handled, _, _ = await _say("اینو خلاصه کن", "summarize")
        assert handled is True
        press.assert_not_awaited()
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:summarize", 60)]

    async def test_another_file_does_not_take_the_order(self) -> None:
        await _task("t1", 40)
        await _say("خلاصه کن", "summarize")
        await _task("t2", 41)
        await _result(61, 0)
        assert await _deliver("t2", 61) == []
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:summarize", 60)]

    async def test_the_last_order_for_a_file_replaces_the_first(self) -> None:
        await _task("t1", 40)
        await _say("خلاصه کن", "summarize")
        await _say("نه جزوه کن", "structure", 51)
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:structure", 60)]

    async def test_a_summary_and_its_pdf_are_both_made(self) -> None:
        await _task("t1", 40)
        await _say("خلاصه کن", "summarize")
        await _say("پی‌دی‌افش هم بده", "convert_pdf", 51)
        await _result(60, 0)
        assert sorted(await _deliver("t1", 60)) == [
            ("action:summarize", 60), ("convert:pdf", 60),
        ]  # fmt: skip

    async def test_automatic_notes_are_not_made_twice(self) -> None:
        await _task("t1", 40)
        await _say("جزوه کن", "structure")
        await _result(60, 0, action="structure")
        assert await _deliver("t1", 60) == []

    async def test_a_failed_file_keeps_the_order_for_its_retry(self) -> None:
        await _task("t1", 40)
        await _say("خلاصه کن", "summarize")
        await models.TaskDelivery.get_pymongo_collection().update_one(
            {"task_uid": "t1"}, {"$set": {"outcome": "failed"}}
        )
        await _result(60, 0)
        assert await _deliver("t1", 60) == []
        await _task("t1-again", 40)
        assert await _deliver("t1-again", 60) == [("action:summarize", 60)]

    async def test_a_refused_file_type_is_not_in_progress(self) -> None:
        await _upload(40, name="app.apk")
        assert await waiting.file_in_progress("u1", "telegram", "t", 1) is None

    async def test_an_answered_upload_is_not_in_progress(self) -> None:
        await _upload(40)
        await _task("t1", 40, delivery_state="delivered")
        assert await waiting.file_in_progress("u1", "telegram", "t", 1) is None

    async def test_a_button_already_running_is_not_a_file(self) -> None:
        await _task("t1", 40, task_type="promptic")
        assert await waiting.file_in_progress("u1", "telegram", "t", 1) is None


@pytest.mark.asyncio
class TestOrderBeforeTheFile:
    async def test_the_next_file_gets_it_even_with_an_older_result(self) -> None:
        await _result(30, 5)
        handled, _, _ = await _say(
            "این فایل که میاد الان برات خلاصه کامل درست کن", "summarize"
        )
        assert handled is True
        await _upload(55, seconds_ago=-1)
        await _task("t1", 55)
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:summarize", 60)]

    async def test_a_file_sent_before_the_order_does_not_take_it(self) -> None:
        await _upload(40, seconds_ago=900)
        await _task("t1", 40, delivery_state="delivered")
        await _say("یه فایل می‌فرستم خلاصه کن", "summarize")
        await _result(60, 0)
        assert await _deliver("t1", 60) == []

    async def test_a_stopped_file_is_explained_not_asked_for_again(self) -> None:
        with patch(
            "apps.ai.delivery_ledger.recent_failures",
            AsyncMock(return_value=["a.pdf: no coins"]),
        ):
            handled, renderer, _ = await _say("اون فایل رو خلاصه کن", "summarize")
        assert handled is False
        renderer.send_text.assert_not_awaited()

    async def test_an_expired_order_does_not_run(self) -> None:
        await _task("t1", 40)
        await _say("خلاصه کن", "summarize")
        await models.AgentPending.get_pymongo_collection().update_many(
            {}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}}
        )
        await _result(60, 0)
        assert await _deliver("t1", 60) == []


async def _delivered(uid: str, result_id: int) -> None:
    await models.TaskDelivery.get_pymongo_collection().update_one(
        {"task_uid": uid},
        {"$set": {"delivery_state": "delivered", "message_ids": [str(result_id)]}},
    )
    await _result(result_id, 0)


@pytest.mark.asyncio
class TestReviewFindings:
    async def test_the_result_came_while_the_order_was_read(self) -> None:
        await _task("t1", 40)
        press = AsyncMock()
        with (
            patch(PRESS, press),
            patch(
                "apps.bots.common.renderer_registry.get_renderer",
                lambda _name: _renderer(),
            ),
        ):
            await _say("خلاصه کن", "summarize", during=lambda: _delivered("t1", 60))
        assert press.await_args.args[0].message_id == 60
        press.assert_awaited_once()

    async def test_the_next_file_came_while_the_order_was_read(self) -> None:
        async def upload() -> None:
            await _upload(55, seconds_ago=0)
            await _task("t1", 55)

        await _say("یه فایل می‌فرستم خلاصه کن", "summarize", during=upload)
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:summarize", 60)]

    async def test_repeating_the_order_leaves_nothing_for_a_later_file(self) -> None:
        await _say("یه فایل می‌فرستم خلاصه کن", "summarize")
        await _upload(55, seconds_ago=0)
        await _task("t1", 55)
        await _say("خلاصه کن", "summarize", 56)
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:summarize", 60)]
        await _upload(57, seconds_ago=-1)
        await _task("t2", 57)
        await _result(61, 0)
        assert await _deliver("t2", 61) == []

    async def test_a_captioned_file_still_gets_the_follow_up(self) -> None:
        await _task("t1", 40, meta={"user_prompt": "خلاصه کن"})
        await _say("پی‌دی‌افش هم کن", "convert_pdf")
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("convert:pdf", 60)]

    async def test_a_caption_replaces_the_order_for_the_next_file(self) -> None:
        await _say("یه فایل می‌فرستم خلاصه کن", "summarize")
        await _upload(55, seconds_ago=-1)
        await _task("t1", 55, meta={"user_prompt": "خلاصه کن"})
        await _result(60, 0)
        assert await _deliver("t1", 60) == []
        assert await models.AgentPending.find_one({"state": "open"}) is None

    async def test_reading_aloud_waits_too_and_heavy_work_is_told(self) -> None:
        await _task("t1", 40)
        await _say("بخونش", "read_aloud")
        with patch.object(
            planner, "plan",
            AsyncMock(return_value=planner.Plan("highlight_clip", {})),
        ):  # fmt: skip
            handled, renderer, _ = await _say("کلیپ لحظه‌های مهم", "highlight_clip", 51)
        assert handled is True
        assert "کار می‌کنم" in renderer.send_text.await_args.args[1]
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("listen:get", 60)]

    async def test_a_later_file_already_answered_is_the_one_meant(self) -> None:
        # A Word file has no task row, and a long upload is registered last.
        await _upload(40, seconds_ago=300)
        await _upload(41, seconds_ago=60, name="b.docx")
        await _task("long", 40)
        await _result(61, 0)
        await models.Message.get_pymongo_collection().update_one(
            {"platform_message_id": "61"},
            {"$set": {"reply_to_platform_message_id": "41"}},
        )
        press = AsyncMock()
        with patch(PRESS, press):
            await _say("خلاصه کن", "summarize")
        assert press.await_args.args[0].message_id == 61

    async def test_a_slow_file_that_came_in_time_keeps_its_order(self) -> None:
        await _say("یه فایل می‌فرستم خلاصه کن", "summarize")
        past = datetime.now(UTC) - timedelta(minutes=45)
        await models.AgentPending.get_pymongo_collection().update_many(
            {},
            {"$set": {"created_at": past, "expires_at": past + timedelta(minutes=30)}},
        )
        await _upload(55, seconds_ago=44 * 60)
        await _task("t1", 55)
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:summarize", 60)]

    async def test_an_expired_order_is_not_revived_by_a_new_one(self) -> None:
        await _say("یه فایل می‌فرستم خلاصه کن", "summarize")
        past = datetime.now(UTC) - timedelta(hours=20)
        await models.AgentPending.get_pymongo_collection().update_many(
            {},
            {"$set": {"created_at": past, "expires_at": past + timedelta(minutes=30)}},
        )
        await _upload(55, seconds_ago=0)
        await _task("t1", 55)
        await _say("پی‌دی‌افش کن", "convert_pdf", 56)
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("convert:pdf", 60)]

    async def test_a_settled_free_choice_is_not_in_progress(self) -> None:
        await _task(
            "t1", 40, delivery_state="delivered", processing_state="awaiting_choice"
        )
        assert await waiting.file_in_progress("u1", "telegram", "t", 1) is None

    async def test_a_second_order_keeps_the_one_given_before_the_file(self) -> None:
        await _say("یه فایل می‌فرستم خلاصه کن", "summarize")
        await _upload(55, seconds_ago=0)
        await _task("t1", 55)
        await _say("پی‌دی‌افش هم بده", "convert_pdf", 56)
        await _say("ورد هم بده", "convert_docx", 57)
        await _result(60, 0)
        assert sorted(data for data, _ in await _deliver("t1", 60)) == [
            "action:summarize", "convert:docx", "convert:pdf",
        ]  # fmt: skip

    async def test_yesterday_describes_the_file_not_an_older_one(self) -> None:
        await _result(30, 5)
        await _task("t1", 40)
        await _say("جلسه‌ی دیروز بود، خلاصه کن", "summarize")
        await _result(60, 0)
        assert await _deliver("t1", 60) == [("action:summarize", 60)]

    async def test_an_order_about_the_earlier_one_does_not_wait(self) -> None:
        await _result(30, 5)
        await _task("t1", 40)
        press = AsyncMock()
        with patch(PRESS, press):
            await _say("جزوه قبلی رو پی دی اف کن", "convert_pdf")
        assert press.await_args.args[0].message_id == 30

    async def test_never_mind_cancels_the_waiting_order(self) -> None:
        await _task("t1", 40)
        await _say("خلاصه کن", "summarize")
        handled, _, plan = await _say("ولش کن", None, 51)
        assert handled is True
        plan.assert_not_awaited()
        await _result(60, 0)
        assert await _deliver("t1", 60) == []
        assert (await _say("ولش کن", None, 52))[0] is False

    async def test_a_delivery_confirmed_later_runs_the_order(self) -> None:
        from apps.ai import delivery_ledger

        await _task("t1", 40, delivery_state="uncertain", message_ids=["60"])
        await _say("خلاصه کن", "summarize")
        with patch.object(waiting, "run_for_task", AsyncMock()) as run:
            assert await delivery_ledger.reconcile("t1") is True
        run.assert_awaited_once_with("t1")


@pytest.mark.asyncio
async def test_a_result_of_this_morning_is_offered_not_denied() -> None:
    # «این متن رو پی‌دی‌اف کن» 40 minutes later used to get «I cannot make PDFs».
    await _result(30, 40)
    handled, renderer, _ = await _say(
        "این متن رو داخل فایل پی دی اف بذار", "convert_pdf"
    )
    assert handled is True
    keyboard = renderer.send_inline_text.await_args.args[2]
    assert len(keyboard.rows) == 1


@pytest.mark.parametrize(
    "sentence",
    ["این فایل که میاد الان خلاصه کن", "یه فایل می‌فرستم جزوه‌اش کن", "الان فایل میاد"],
)
def test_a_coming_file_is_recognized(sentence: str) -> None:
    assert waiting.announces_a_file(sentence)


@pytest.mark.parametrize(
    "sentence",
    [
        "فایل قبلی رو خلاصه کن",
        "فایلی که فرستادم",
        "فایل نمیاد",
        "به نظر میاد فایل خرابه",
    ],
)
def test_a_sent_file_is_not_a_coming_one(sentence: str) -> None:
    assert not waiting.announces_a_file(sentence)


@pytest.mark.parametrize(
    "order",
    [
        "ترجم للغة العربية",
        "به ترکی",
        "به فارسی ترجمه کن",
        "خلاصه‌اش کن",
        "translate to Arabic",
        "ترجمه به عربی",
    ],
)
def test_a_long_text_with_an_order_is_answered(order: str) -> None:
    body = "متن بلند اطلاعیه " * 60
    assert not _is_long_paste_for_actions(f"{body}\n\n{order}")
    assert not _is_long_paste_for_actions(f"{order}\n{body}")


@pytest.mark.parametrize(
    "title",
    [
        "خلاصه‌ی درس اول",
        "خلاصه:",
        "به فارسی سخن گفتن آسان است",
        "ترجمه‌ی کتاب ایلیاد",
        "ترجمه المیزان جلد اول",
        "ترجمه الکترونیکی متون",
        "ترجمه",
    ],
)
def test_a_title_is_not_an_order(title: str) -> None:
    assert _is_long_paste_for_actions(f"{title}\n" + "متن بلند اطلاعیه " * 60)


@pytest.mark.asyncio
async def test_the_chat_knows_what_the_bot_can_do() -> None:
    await _result(30, 5)
    note = await context.recent_activity_note(_event("بخونش"), "u1")
    assert "PDF" in note and "voice" in note


async def _concerns(sentence: str, **changes: object) -> bool:
    event = replace(_event(sentence), message_id=50, **changes)
    return await waiting.concerns(event, "t", "u1", sentence)


@pytest.mark.asyncio
async def test_only_words_that_may_be_for_a_file_are_kept_from_the_core() -> None:
    assert not await _concerns("سلام، حالت چطوره؟")
    assert not await _concerns("ولش کن")  # nothing waits: ordinary talk
    await _upload(40)
    assert await _concerns("خلاصه کن")
    assert not await _concerns("/new")
    assert not await _concerns("خلاصه کن", chat_type="group")


@pytest.mark.asyncio
async def test_cancelling_a_waiting_order_is_for_the_order() -> None:
    await models.AgentPending(
        user_id="u1", platform="telegram", chat_id="1", kind=waiting.KIND,
        state="open", tool="summarize",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    ).insert()  # fmt: skip
    assert await _concerns("ولش کن")
    assert not await _concerns("پایتخت ژاپن کجاست؟")


@pytest.mark.asyncio
@pytest.mark.parametrize("taken", [True, False])
async def test_a_question_beside_a_file_still_reaches_the_core(taken: bool) -> None:
    from apps.bots.agent import core
    from apps.bots.common.handlers import messages

    order = AsyncMock(return_value=taken)
    asked = AsyncMock(return_value=True)
    with (
        patch.object(core, "enabled_for", lambda _: True),
        patch.object(waiting, "concerns", AsyncMock(return_value=True)),
        patch.object(runner, "try_handle", order),
        patch.object(core, "try_handle", asked),
    ):
        await messages._handle_chat_text(
            _event("پایتخت ژاپن کجاست؟"), _ctx(_renderer()),
            text_value="پایتخت ژاپن کجاست؟", usso_uid="u1", locale="fa",
        )  # fmt: skip
    assert order.await_count == 1
    assert asked.await_count == (0 if taken else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "answered"),
    [("——————-", False), ("---", False), ("ـــــ", False), ("؟", True), ("...", True)],
)
async def test_a_drawn_line_is_not_a_request(said: str, *, answered: bool) -> None:
    from apps.bots.agent import core
    from apps.bots.common.handlers import messages

    asked = AsyncMock(return_value=True)
    with (
        patch.object(messages.context, "store_message", AsyncMock()),
        patch.object(core, "try_handle", asked),
        patch.object(waiting, "concerns", AsyncMock(return_value=False)),
    ):
        await messages._handle_chat_text(
            _event(said), _ctx(_renderer()), text_value=said, usso_uid="u1", locale="fa"
        )
    assert asked.await_count == int(answered)
