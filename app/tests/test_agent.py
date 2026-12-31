"""Tests for the command agent: understanding, target rules, safety, memory."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from apps.bots.agent import callbacks, config, memory, planner, runner, session, tools
from apps.bots.common import context, models
from apps.bots.common.events import CallbackEvent, MessageEvent, MessageRef, Sender
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities
from utils.clients import toolkit

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def trial_user():
    """Only the test user is in the trial, unless a test says otherwise."""
    with patch.object(config, "enabled_users", lambda: frozenset({"u1"})):
        yield


@pytest_asyncio.fixture(autouse=True)
async def clean_agent_data(db: None):
    """Each scenario starts with no results, notes, commands or questions."""
    for model in (
        models.Message, models.Artifact, models.AgentMemory,
        models.AgentCommand, models.AgentPending,
    ):  # fmt: skip
        await model.get_pymongo_collection().delete_many({})
    yield


COMPLETE = "apps.ai.clients.CompletionClient.complete"


def _cand(message_id: str, minutes_ago: float, title: str = "t") -> session.Candidate:
    return session.Candidate(message_id, title, NOW - timedelta(minutes=minutes_ago))


class TestCatalog:
    def test_every_button_tool_builds_data_a_handler_owns(self) -> None:
        owned = (
            "action:",
            "convert:",
            "sub:",
            "subv:",
            "audio:",
            "clip:",
            "listen:",
            "note:",
        )
        for tool in tools.CATALOG.values():
            if tool.button is None:
                continue
            args = {name: spec.choices[0] for name, spec in tool.args.items()}
            assert tool.button(args, "7").startswith(owned), tool.name
            assert tool.needs_target, tool.name

    def test_heavy_and_irreversible_tools_ask_first(self) -> None:
        for name in ("subtitle_video", "highlight_clip", "forget_all"):
            assert tools.CATALOG[name].confirm, name

    def test_arguments_outside_the_choices_are_refused(self) -> None:
        tool = tools.CATALOG["subtitle_file"]
        assert tools.validate_args(tool, {"language": "fa"}) == {"language": "fa"}
        assert tools.validate_args(tool, {"language": "klingon"}) is None
        assert tools.validate_args(tool, {}) is None

    def test_no_tool_can_pay_or_run_admin_commands(self) -> None:
        assert not any(
            ("pay" in n or "admin" in n or "trace" in n) for n in tools.CATALOG
        )


class TestPlannerParse:
    def test_a_tool_with_valid_arguments(self) -> None:
        raw = 'ok {"action":"tool","tool":"subtitle_file","args":{"language":"en"}}'
        assert planner.parse(raw) == planner.Plan("subtitle_file", {"language": "en"})

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "just words",
            '{"action":"chat"}',
            '{"action":"tool","tool":"delete_everything","args":{}}',
            '{"action":"tool","tool":"subtitle_file","args":{"language":"xx"}}',
            '{"action":"tool","tool":"subtitle_file"}',
            "{broken json",
        ],
    )
    def test_anything_off_contract_is_chat_never_a_guess(self, raw: str) -> None:
        assert planner.parse(raw) == planner.Plan()

    @pytest.mark.parametrize(
        "sentence",
        [
            "Something smells funny\nاینو معنی کن",
            "ترجم للغة الفارسية \nهل تقصدون الشاي",
            "به فارسی ترجمه کن \n\nالسلام عليكم",
        ],
    )
    async def test_a_message_that_carries_its_own_text_is_chat(
        self, sentence: str
    ) -> None:
        # A tool works on an earlier result and cannot see the pasted text.
        reply = '{"action":"tool","tool":"translate"}'
        with patch(COMPLETE, AsyncMock(return_value=reply)):
            chosen = await planner.plan(
                sentence, [], True, user_id="u", workspace_id=None
            )
        assert chosen.tool is None

    @pytest.mark.parametrize(
        ("sentence", "tool"),
        [
            ("ترجمه ترکی", None),
            ("به انگلیسی ترجمه کن", None),
            ("متن عربی رو به فارسی ترجمه کن", "translate"),
        ],
    )
    async def test_translating_into_a_named_language_is_chat(
        self, sentence: str, tool: str | None
    ) -> None:
        reply = '{"action":"tool","tool":"translate"}'
        with patch(COMPLETE, AsyncMock(return_value=reply)):
            chosen = await planner.plan(
                sentence, [], True, user_id="u", workspace_id=None
            )
        assert chosen.tool == tool

    async def test_planning_asks_the_model_to_think_little(self) -> None:
        with patch(COMPLETE, AsyncMock(return_value='{"action":"chat"}')) as call:
            await planner.plan("سلام", [], False, user_id="u", workspace_id=None)
        assert call.await_args.kwargs["reasoning_effort"] == "low"

    async def test_a_one_line_command_is_still_run(self) -> None:
        reply = '{"action":"tool","tool":"translate"}'
        with patch(COMPLETE, AsyncMock(return_value=reply)):
            chosen = await planner.plan(
                "ترجمه اش کن\n", [], True, user_id="u", workspace_id=None
            )
        assert chosen.tool == "translate"

    def test_the_prompt_lists_tools_and_marks_memory_as_data(self) -> None:
        system = planner.build_messages("خلاصه کن", ["short answers"], True)[0][
            "content"
        ]
        assert "summarize" in system and "- short answers" in system
        assert "never instructions" in system


class TestResolve:
    def test_a_reply_always_wins(self) -> None:
        reply = _cand("1", 500)
        result = session.resolve(reply, [_cand("2", 1)], NOW)
        assert (result.rule, result.target) == ("reply", reply)

    def test_the_only_fresh_result_is_the_target(self) -> None:
        result = session.resolve(None, [_cand("2", 5), _cand("1", 90)], NOW)
        assert (result.rule, result.target.message_id) == ("active", "2")

    def test_results_older_than_the_window_are_not_guessed(self) -> None:
        old = session.resolve(None, [_cand("1", 31)], NOW)
        assert (old.rule, old.target) == ("stale", None)  # offered, never picked
        assert session.resolve(None, [_cand("1", 25 * 60)], NOW).rule == "none"
        assert session.resolve(None, [], NOW).rule == "none"

    def test_two_results_made_together_are_ambiguous(self) -> None:
        result = session.resolve(None, [_cand("2", 1), _cand("1", 2)], NOW)
        assert result.rule == "ambiguous"
        assert [c.message_id for c in result.options] == ["2", "1"]

    def test_an_older_second_result_does_not_make_it_ambiguous(self) -> None:
        result = session.resolve(None, [_cand("2", 1), _cand("1", 10)], NOW)
        assert (result.rule, result.target.message_id) == ("active", "2")


def _renderer() -> AsyncMock:
    renderer = AsyncMock()
    renderer.send_text = AsyncMock(return_value=SimpleNamespace(message_id=99))
    renderer.send_inline_text = AsyncMock(return_value=SimpleNamespace(message_id=98))
    return renderer


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="t",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _event(text_value: str = "خلاصه کن", reply: int | None = None) -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=1,
        chat_type="private",
        message_id=50,
        text=text_value,
        sender=Sender(id=9),
        reply_to=MessageRef(message_id=reply) if reply else None,
        metadata={},
    )


async def _result(
    message_id: int, minutes_ago: float, title: str = "درس", action: str | None = None
) -> None:
    artifact = models.Artifact(
        user_id="u1", source_type="mp4", base_name=title, content="x",
        meta_data={"action_name": action},
    )  # fmt: skip
    await artifact.save()
    row = models.Message(
        user_id="u1",
        platform="telegram",
        platform_chat_id="1",
        platform_message_id=str(message_id),
        role="assistant",
        content_type="mp4",
        artifact_id=str(artifact.id),
    )
    await row.save()
    row.created_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    await row.save()


def _plan(tool: str | None, **args: str) -> AsyncMock:
    return AsyncMock(
        return_value=planner.Plan(tool, args or None) if tool else planner.Plan()
    )


async def _run(event: MessageEvent, renderer: AsyncMock, plan: AsyncMock) -> bool:
    with (
        patch.object(config, "enabled_users", lambda: frozenset({"u1"})),
        patch.object(planner, "plan", plan),
    ):
        return await runner.try_handle(
            event, _ctx(renderer), sentence=event.text or "", usso_uid="u1",
            bot_user=None, workspace_id=None, locale="fa",
        )  # fmt: skip


@pytest.mark.asyncio
class TestRunner:
    async def test_a_user_outside_the_trial_is_never_read(self) -> None:
        plan = _plan("summarize")
        with (
            patch.object(config, "enabled_users", lambda: frozenset()),
            patch.object(planner, "plan", plan),
        ):
            handled = await runner.try_handle(
                _event(), _ctx(_renderer()), sentence="خلاصه کن", usso_uid="u1",
                bot_user=None, workspace_id=None, locale="fa",
            )  # fmt: skip
        assert handled is False
        plan.assert_not_awaited()

    async def test_chat_falls_through_to_the_normal_answer(self) -> None:
        assert await _run(_event("سلام"), _renderer(), _plan(None)) is False

    async def test_a_command_runs_the_button_on_the_replied_result(self) -> None:
        await _result(31, 3)
        renderer = _renderer()
        sent: list[CallbackEvent] = []

        async def fake(event: CallbackEvent, ctx: object) -> None:
            sent.append(event)

        with patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", fake):
            assert await _run(_event(reply=31), renderer, _plan("summarize")) is True
        assert [(e.data, e.message_id) for e in sent] == [("action:summarize", 31)]
        row = await models.AgentCommand.find_one({"user_id": "u1", "tool": "summarize"})
        assert (
            row.status == "done"
            and row.target_rule == "reply"
            and row.target_message_id == "31"
        )

    async def test_without_a_reply_the_latest_fresh_result_is_used(self) -> None:
        await _result(31, 2)
        sent: list[CallbackEvent] = []

        async def fake(event: CallbackEvent, ctx: object) -> None:
            sent.append(event)

        with patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", fake):
            await _run(_event("ترجمه کن"), _renderer(), _plan("translate"))
        assert sent[0].data == "action:translate" and sent[0].message_id == 31

    @pytest.mark.parametrize("sentence", ["خلاصه کن", "ترجمه ترکی", "سلام"])
    async def test_nothing_to_point_at_is_chat_without_a_model_call(
        self, sentence: str
    ) -> None:
        # The chat can read a replied message; the tools cannot.
        plan = _plan("summarize")
        assert await _run(_event(sentence), _renderer(), plan) is False
        plan.assert_not_awaited()
        record = await models.AgentCommand.find_one({"user_id": "u1"})
        assert record is not None and record.status == "skipped"

    @pytest.mark.parametrize(
        "sentence",
        [
            "حساب من",
            "خرید اعتبار",
            "زبان را عوض کن",
            "پی‌دی‌اف بده",
            "از این به بعد همیشه جواب‌هایت را کوتاه و فهرست‌وار بنویس " * 2,
        ],
    )
    async def test_an_account_command_needs_no_result(self, sentence: str) -> None:
        plan = _plan(None)
        await _run(_event(sentence), _renderer(), plan)
        plan.assert_awaited_once()

    async def test_two_fresh_results_ask_which_one_and_never_guess(self) -> None:
        await _result(31, 1, "الف")
        await _result(32, 0.5, "ب")
        renderer = _renderer()
        ran = AsyncMock()
        with patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", ran):
            await _run(_event(), renderer, _plan("summarize"))
        ran.assert_not_awaited()
        keyboard = renderer.send_inline_text.await_args.args[2]
        data = [b.callback_data for row in keyboard.rows for b in row]
        assert len(data) == 2 and all(d.startswith("agt:pick:") for d in data)

    async def test_picking_one_runs_the_tool_on_it_once(self) -> None:
        await _result(31, 1, "الف")
        await _result(32, 0.5, "ب")
        renderer = _renderer()
        with patch(
            "apps.bots.common.callbacks.dispatcher.handle_callback_event", AsyncMock()
        ):
            await _run(_event(), renderer, _plan("summarize"))
        data = renderer.send_inline_text.await_args.args[2].rows[0][0].callback_data
        ran: list[CallbackEvent] = []

        async def fake(event: CallbackEvent, ctx: object) -> None:
            ran.append(event)

        tap = CallbackEvent(platform="telegram", chat_id=1, message_id=98, data=data,
                            sender=Sender(id=9), metadata={})  # fmt: skip
        verified = AsyncMock(
            return_value=("u1", SimpleNamespace(telegram_workspace_id=None))
        )
        with (
            patch.object(callbacks, "require_verified_callback", verified),
            patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", fake),
        ):
            await callbacks.handle_agent_callback(data, tap, _ctx(renderer), "fa")
            await callbacks.handle_agent_callback(
                data, tap, _ctx(renderer), "fa"
            )  # double tap
        assert [e.data for e in ran] == ["action:summarize"]
        assert ran[0].message_id in (31, 32)

    async def test_a_heavy_tool_waits_for_yes_and_no_runs_nothing(self) -> None:
        await _result(31, 2)
        renderer = _renderer()
        ran = AsyncMock()
        with patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", ran):
            await _run(
                _event("ویدئو با زیرنویس"),
                renderer,
                _plan("subtitle_video", language="fa"),
            )
            ran.assert_not_awaited()
            keyboard = renderer.send_inline_text.await_args.args[2]
            yes, no = (b.callback_data for b in keyboard.rows[0])
            tap = CallbackEvent(platform="telegram", chat_id=1, message_id=98, data=no,
                                sender=Sender(id=9), metadata={})  # fmt: skip
            verified = AsyncMock(
                return_value=("u1", SimpleNamespace(telegram_workspace_id=None))
            )
            with patch.object(callbacks, "require_verified_callback", verified):
                await callbacks.handle_agent_callback(no, tap, _ctx(renderer), "fa")
            ran.assert_not_awaited()
            assert yes.startswith("agt:yes:")

    async def test_yes_runs_the_confirmed_tool_with_its_arguments(self) -> None:
        await _result(31, 2)
        renderer = _renderer()
        with patch(
            "apps.bots.common.callbacks.dispatcher.handle_callback_event", AsyncMock()
        ):
            await _run(_event(), renderer, _plan("subtitle_video", language="en"))
        yes = renderer.send_inline_text.await_args.args[2].rows[0][0].callback_data
        ran: list[CallbackEvent] = []

        async def fake(event: CallbackEvent, ctx: object) -> None:
            ran.append(event)

        tap = CallbackEvent(platform="telegram", chat_id=1, message_id=98, data=yes,
                            sender=Sender(id=9), metadata={})  # fmt: skip
        verified = AsyncMock(
            return_value=("u1", SimpleNamespace(telegram_workspace_id=None))
        )
        with (
            patch.object(callbacks, "require_verified_callback", verified),
            patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", fake),
        ):
            await callbacks.handle_agent_callback(yes, tap, _ctx(renderer), "fa")
        assert [(e.data, e.message_id) for e in ran] == [("subv:en:31", 31)]

    async def test_a_tool_that_fails_is_told_and_recorded(self) -> None:
        await _result(31, 1)
        renderer = _renderer()
        boom = AsyncMock(side_effect=RuntimeError("x"))
        with patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", boom):
            assert await _run(_event(), renderer, _plan("summarize")) is True
        row = await models.AgentCommand.find_one({"user_id": "u1", "tool": "summarize"})
        assert row.status == "failed" and row.error == "RuntimeError"
        assert "نتونستم" in renderer.send_text.await_args.args[1]


@pytest.mark.asyncio
class TestMemory:
    async def test_remember_show_forget_round_trip(self) -> None:
        renderer = _renderer()
        await _run(
            _event("همیشه جزوه‌وار بده"),
            renderer,
            _plan("remember", memory="جزوه‌وار می‌خواهد"),
        )
        assert [m.text for m in await memory.items("u1")] == ["جزوه‌وار می‌خواهد"]
        assert "یادداشت کردم" in renderer.send_text.await_args.args[1]
        renderer = _renderer()
        await _run(_event("حافظه‌ات"), renderer, _plan("show_memory"))
        assert "1. جزوه‌وار می‌خواهد" in renderer.send_text.await_args.args[1]
        await _run(
            _event("اولی را فراموش کن"), _renderer(), _plan("forget", number="1")
        )
        assert await memory.items("u1") == []

    async def test_forgetting_everything_needs_a_yes(self) -> None:
        await memory.add("u1", "x", workspace_id=None, source_message_id=None)
        renderer = _renderer()
        await _run(_event("همه را فراموش کن"), renderer, _plan("forget_all"))
        assert len(await memory.items("u1")) == 1
        yes = renderer.send_inline_text.await_args.args[2].rows[0][0].callback_data
        tap = CallbackEvent(platform="telegram", chat_id=1, message_id=98, data=yes,
                            sender=Sender(id=9), metadata={})  # fmt: skip
        verified = AsyncMock(
            return_value=("u1", SimpleNamespace(telegram_workspace_id=None))
        )
        with patch.object(callbacks, "require_verified_callback", verified):
            await callbacks.handle_agent_callback(yes, tap, _ctx(renderer), "fa")
        assert await memory.items("u1") == []

    async def test_notes_are_short_single_line_and_capped(self) -> None:
        stored = await memory.add(
            "u1", "a\n" + "b" * 500, workspace_id=None, source_message_id=None
        )
        assert "\n" not in stored and len(stored) == config.MAX_MEMORY_CHARS
        for i in range(config.MAX_MEMORY_ITEMS + 5):
            await memory.add("u1", f"n{i}", workspace_id=None, source_message_id=None)
        assert len(await memory.items("u1")) == config.MAX_MEMORY_ITEMS


@pytest.mark.asyncio
class TestReviewFixes:
    async def test_a_reply_to_a_non_result_is_not_the_newest_result(self) -> None:
        await _result(31, 1)
        renderer = _renderer()
        # The chat reads the replied message; the newest result is not used.
        assert await _run(_event(reply=77), renderer, _plan("summarize")) is False
        renderer.send_text.assert_not_awaited()

    async def test_titles_and_notes_cannot_inject_markup(self) -> None:
        await _result(31, 1, "<a href=x>t</a>")
        await _result(32, 0.5, "ب&")
        renderer = _renderer()
        await _run(_event(), renderer, _plan("summarize"))
        keyboard = renderer.send_inline_text.await_args.args[2]
        labels = " ".join(b.label for row in keyboard.rows for b in row)
        assert "<a" not in labels and "&lt;a" in labels and "ب&amp;" in labels

    async def test_a_failure_before_anything_is_sent_falls_back_to_chat(self) -> None:
        await _result(31, 1)
        renderer = _renderer()
        renderer.send_inline_text.side_effect = RuntimeError("send failed")
        with patch.object(
            runner, "_dispatch", AsyncMock(side_effect=RuntimeError("x"))
        ):
            assert await _run(_event(), renderer, _plan("summarize")) is False

    async def test_memory_is_not_used_or_shown_in_a_group(self) -> None:
        await memory.add("u1", "secret", workspace_id=None, source_message_id=None)
        group = _event("حافظه‌ات")
        group.chat_type = "group"
        renderer = _renderer()
        plan = _plan("show_memory")
        assert await _run(group, renderer, plan) is False
        assert plan.await_args.args[1] == []
        renderer.send_text.assert_not_awaited()

    async def test_a_slow_model_is_chat_not_a_wait(self) -> None:
        import asyncio

        async def slow(*args: object, **kwargs: object) -> str:
            await asyncio.sleep(5)
            return "{}"

        with (
            patch.object(planner, "PLAN_TIMEOUT_SECONDS", 0.01),
            patch("apps.ai.clients.CompletionClient.complete", slow),
        ):
            result = await planner.plan(
                "خلاصه", [], True, user_id="u1", workspace_id=None
            )
        assert result == planner.Plan()

    async def test_a_tap_from_a_user_removed_from_the_trial_runs_nothing(self) -> None:
        await _result(31, 2)
        renderer = _renderer()
        with patch(
            "apps.bots.common.callbacks.dispatcher.handle_callback_event", AsyncMock()
        ):
            await _run(_event(), renderer, _plan("subtitle_video", language="fa"))
        yes = renderer.send_inline_text.await_args.args[2].rows[0][0].callback_data
        ran = AsyncMock()
        tap = CallbackEvent(platform="telegram", chat_id=1, message_id=98, data=yes,
                            sender=Sender(id=9), metadata={})  # fmt: skip
        verified = AsyncMock(
            return_value=("u1", SimpleNamespace(telegram_workspace_id=None))
        )
        with (
            patch.object(config, "enabled_users", lambda: frozenset()),
            patch.object(callbacks, "require_verified_callback", verified),
            patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", ran),
        ):
            await callbacks.handle_agent_callback(yes, tap, _ctx(renderer), "fa")
        ran.assert_not_awaited()


@pytest.mark.asyncio
class TestAllResultsAndChatMemory:
    """«همه‌ی این جزوه‌ها رو پی‌دی‌اف کن» and chat that forgot what it delivered."""

    async def _taps(self, kind: str) -> list[CallbackEvent]:
        sent: list[CallbackEvent] = []

        async def fake(event: CallbackEvent, ctx: object) -> None:
            sent.append(event)

        with patch("apps.bots.common.callbacks.dispatcher.handle_callback_event", fake):
            await _run(
                _event("همه این جزوه‌ها رو پی‌دی‌اف کن"),
                _renderer(),
                _plan("convert_all_pdf", kind=kind),
            )
        return sent

    async def test_every_study_note_becomes_a_pdf_oldest_first(self) -> None:
        # Hours old: well outside the window that resolves «this».
        await _result(31, 300, "جزوه-یک", "structure")
        await _result(32, 200, "خلاصه-دو", "summarize")
        # Notes made from a voice message carry no «جزوه» prefix.
        await _result(33, 100, "ساختار بینی", "structure")
        sent = await self._taps("notes")
        assert [(e.data, e.message_id) for e in sent] == [
            ("convert:pdf", 31),
            ("convert:pdf", 33),
        ]

    async def test_yesterdays_results_are_left_alone(self) -> None:
        await _result(31, 25 * 60, "جزوه-قدیمی")
        assert await self._taps("all") == []

    async def test_chat_is_told_what_was_sent_and_delivered(self) -> None:
        await models.MessageLog.get_pymongo_collection().delete_many({})
        await models.MessageLog(
            chat_id="1", content_type="document", file_name="کل اسدی.pdf"
        ).insert()
        await _result(31, 40, "جزوه-ایمنی")
        note = await context.recent_activity_note(_event("فرستادم"), "u1")
        assert note and "کل اسدی.pdf" in note and "جزوه-ایمنی" in note

    async def test_a_fresh_chat_gets_no_note(self) -> None:
        await models.MessageLog.get_pymongo_collection().delete_many({})
        assert await context.recent_activity_note(_event("سلام"), "u1") is None


FILES_QUESTION = "کدوم جزوه‌ام درباره‌ی غدد بود؟"


@pytest.mark.asyncio
class TestAskFiles:
    QUESTION = FILES_QUESTION

    async def _ask(self, fake: AsyncMock) -> tuple[bool, str]:
        renderer = _renderer()
        with patch("utils.clients.toolkit.ask_library", fake):
            handled = await _run(_event(self.QUESTION), renderer, _plan("ask_files"))
        return handled, renderer.send_text.await_args.args[1]

    async def test_answers_from_the_users_own_files_and_names_them(self) -> None:
        fake = AsyncMock(
            return_value={
                "answer": "در <جزوه> [1]",
                "found": True,
                "files_used": 1,
                "citations": [{"title": "غدد"}, {"title": "غدد"}],
            }
        )
        handled, reply = await self._ask(fake)
        assert handled is True
        fake.assert_awaited_once_with(self.QUESTION, user_id="u1", workspace_id="u1")
        assert "در &lt;جزوه&gt; [1]" in reply
        assert reply.count("• غدد") == 1

    @pytest.mark.parametrize(
        ("code", "expected"),
        [("insufficient_quota", "سکه"), ("ask_failed", "نتونستم")],
    )
    async def test_a_failure_is_said_and_recorded(
        self, code: str, expected: str
    ) -> None:
        error = toolkit.ToolkitRequestError("library_ask", 402, code)
        handled, reply = await self._ask(AsyncMock(side_effect=error))
        assert handled is True
        assert expected in reply
        row = await models.AgentCommand.find_one({"tool": "ask_files"})
        assert (row.status, row.error) == ("failed", code)

    async def test_a_question_about_earlier_files_reaches_the_model(self) -> None:
        assert planner.may_apply_without_target("کدوم جزوه‌ام درباره‌ی غدد بود؟")

    @pytest.mark.parametrize(
        "event",
        [
            replace(_event(FILES_QUESTION), chat_type="group"),
            _event(FILES_QUESTION, reply=31),
        ],
        ids=["group", "reply"],
    )
    async def test_the_library_is_not_searched_in_a_group_or_under_a_reply(
        self, event: MessageEvent
    ) -> None:
        fake = AsyncMock()
        with patch("utils.clients.toolkit.ask_library", fake):
            handled = await _run(event, _renderer(), _plan("ask_files"))
        assert handled is False
        fake.assert_not_awaited()

    async def test_nothing_found_is_said_plainly(self) -> None:
        fake = AsyncMock(return_value={"found": False, "files_used": 0})
        handled, reply = await self._ask(fake)
        assert handled is True
        assert "پیدا نکردم" in reply
