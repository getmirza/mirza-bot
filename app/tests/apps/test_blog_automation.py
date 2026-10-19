from __future__ import annotations

import json
from unittest.mock import ANY, AsyncMock, patch

import pytest

from apps.ai.clients import InsufficientCreditsError
from apps.bots import blog_automation
from server.config import Settings


class StopDailyLoopError(Exception):
    pass


def test_daily_topic_prompt_uses_calendar() -> None:
    prompt = blog_automation._daily_topic_prompt("2026-09-21")
    assert "دقیق‌ترین مدل فارسی یا سریع‌ترین" in prompt
    assert "گزارش آماری بنچمارک" in prompt
    assert "DeepSeek" not in prompt


def test_daily_topic_prompt_rejects_dates_missing_from_calendar() -> None:
    with pytest.raises(blog_automation.MissingEditorialPlanError):
        blog_automation._daily_topic_prompt("2099-01-01")


def test_editorial_calendar_covers_the_twelve_requested_content_paths() -> None:
    plans = [blog_automation.EDITORIAL_CALENDAR[f"2026-10-{day:02d}"] for day in range(5, 17)]
    assert [plan["pillar"] for plan in plans] == [
        "STT quality", "STT comparison", "STT self-host", "STT fine-tuning",
        "TTS quality", "TTS comparison", "TTS self-host", "TTS fine-tuning",
        "OCR quality", "OCR comparison", "OCR self-host", "OCR fine-tuning",
    ]
    assert all(plan["title"] and plan["deliverable"] and plan["audience"] for plan in plans)


def test_new_editorial_calendar_covers_the_next_thirty_daily_proposals() -> None:
    from datetime import date, timedelta

    start = date(2026, 10, 19)
    dates = [(start + timedelta(days=offset)).isoformat() for offset in range(30)]

    assert all(day in blog_automation.EDITORIAL_CALENDAR for day in dates)
    assert all(
        blog_automation.EDITORIAL_CALENDAR[day].get(field)
        for day in dates
        for field in ("title", "deliverable", "audience")
    )


@pytest.mark.asyncio
async def test_daily_hook_generates_article_proposal_without_user_topic() -> None:
    renderer = AsyncMock()
    unrelated_model_title = "مدل یک موضوع نامرتبط پیشنهاد می‌کند"
    proposal = {
        "title": unrelated_model_title,
        "excerpt": "راهنمایی عملی برای سنجش کیفیت خروجی ابزارهای هوش مصنوعی.",
        "slug": "evaluate-ai-tools",
    }
    sleep_calls = 0

    async def stop_after_first_delivery(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            raise StopDailyLoopError

    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(
            blog_automation, "_draft", AsyncMock(return_value=proposal)
        ) as draft,
        patch.object(
            blog_automation,
            "_read_state",
            return_value={"daily_proposal_error": "insufficient_credits"},
        ),
        patch.object(blog_automation, "_write_state") as write_state,
        patch.object(blog_automation.asyncio, "sleep", stop_after_first_delivery),
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    draft.assert_awaited_once_with(ANY, full=False)
    renderer.send_inline_text.assert_awaited_once()
    message = renderer.send_inline_text.await_args.args[1]
    today = blog_automation.datetime.now(blog_automation.TEHRAN).date().isoformat()
    calendar_title = blog_automation.EDITORIAL_CALENDAR[today]["title"]
    assert calendar_title in message
    assert unrelated_model_title != calendar_title
    assert "یک ایده بفرستید" not in message
    keyboard = renderer.send_inline_text.await_args.args[2]
    callbacks = {button.callback_data for row in keyboard.rows for button in row}
    assert callbacks == {
        "blog:approve:" + write_state.call_args.args[0]["proposal"]["token"],
        "blog:reject:" + write_state.call_args.args[0]["proposal"]["token"],
    }
    assert write_state.call_args.args[0]["proposal"]["topic"] == calendar_title
    assert "daily_proposal_error" not in write_state.call_args.args[0]


@pytest.mark.asyncio
async def test_daily_hook_reports_missing_calendar_without_inventing_topic() -> None:
    renderer = AsyncMock()
    sleep_calls = 0

    async def stop_after_missing_plan(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            raise StopDailyLoopError

    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(
            blog_automation,
            "_daily_topic_prompt",
            side_effect=blog_automation.MissingEditorialPlanError("missing"),
        ),
        patch.object(blog_automation, "_draft", AsyncMock()) as draft,
        patch.object(blog_automation, "_read_state", return_value={}),
        patch.object(blog_automation, "_write_state") as write_state,
        patch.object(blog_automation.asyncio, "sleep", stop_after_missing_plan),
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    draft.assert_not_awaited()
    renderer.send_text.assert_awaited_once()
    assert "در تقویم محتوایی موضوعی ثبت نشده" in renderer.send_text.await_args.args[1]
    assert "موضوعی به‌صورت خودکار انتخاب نمی‌کنم" in renderer.send_text.await_args.args[1]
    assert write_state.call_args.args[0]["daily_proposal_error"] == "editorial_plan_missing"


@pytest.mark.asyncio
async def test_daily_hook_explains_quota_failure_and_remembers_alert() -> None:
    renderer = AsyncMock()
    sleep_calls = 0

    async def stop_after_failure(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            raise StopDailyLoopError

    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(
            blog_automation,
            "_draft",
            AsyncMock(side_effect=InsufficientCreditsError()),
        ),
        patch.object(blog_automation, "_read_state", return_value={}),
        patch.object(blog_automation, "_write_state") as write_state,
        patch.object(blog_automation.asyncio, "sleep", stop_after_failure),
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    renderer.send_text.assert_awaited_once_with(
        123,
        "پیشنهاد مقاله ساخته نشد: اعتبار داخلی حساب اتوماسیون وبلاگ کافی نیست. "
        "پس از تأمین اعتبار، پیشنهاد در اجرای روزانه‌ی بعدی ساخته می‌شود.",
    )
    assert write_state.call_args.args[0]["daily_proposal_error"] == "insufficient_credits"


@pytest.mark.asyncio
async def test_approve_queues_full_article_async() -> None:
    from apps.bots.common.events import CallbackEvent, PlatformCapabilities, Sender
    from apps.bots.common.handler_context import BotRuntimeContext

    renderer = AsyncMock()
    ctx = BotRuntimeContext(
        bot_name="mirzabenevisbot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )
    event = CallbackEvent(
        platform="telegram",
        chat_id=123,
        message_id=9,
        callback_id="cb",
        data="blog:approve:tok123",
        sender=Sender(id="1"),
    )
    proposal = {
        "token": "tok123",
        "topic": "OCR فارسی",
        "title": "عنوان",
        "excerpt": "خلاصه",
    }
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(
            blog_automation, "_read_state", return_value={"proposal": proposal}
        ),
        patch.object(
            blog_automation, "_submit_full_article", AsyncMock(return_value="task-1")
        ) as submit,
    ):
        assert await blog_automation.handle_callback(event, ctx) is True

    submit.assert_awaited_once()
    assert submit.await_args.kwargs["proposal_token"] == "tok123"
    assert submit.await_args.kwargs["article_title"] == "عنوان"
    status = renderer.edit_message.await_args.args[2]
    assert "عنوان" in status
    assert renderer.edit_message.await_args.kwargs["inline_keyboard"].rows == []


@pytest.mark.asyncio
async def test_approve_failure_offers_retry_and_stop_with_title() -> None:
    from apps.bots.common.events import CallbackEvent, PlatformCapabilities, Sender
    from apps.bots.common.handler_context import BotRuntimeContext

    renderer = AsyncMock()
    ctx = BotRuntimeContext(
        bot_name="mirzabenevisbot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )
    event = CallbackEvent(
        platform="telegram",
        chat_id=123,
        message_id=9,
        callback_id="cb",
        data="blog:approve:tok123",
        sender=Sender(id="1"),
    )
    proposal = {"token": "tok123", "topic": "موضوع", "title": "عنوان باقی‌مانده"}
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "_read_state", return_value={"proposal": proposal}),
        patch.object(
            blog_automation,
            "_submit_full_article",
            AsyncMock(side_effect=RuntimeError("temporary")),
        ),
    ):
        assert await blog_automation.handle_callback(event, ctx) is True

    message = renderer.edit_message.await_args.args[2]
    keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
    callbacks = {button.callback_data for row in keyboard.rows for button in row}
    assert "عنوان باقی‌مانده" in message
    assert "دوباره تلاش" in message
    assert callbacks == {"blog:retry:tok123", "blog:stop:tok123"}
    renderer.send_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_callback_requeues_saved_proposal() -> None:
    from apps.bots.common.events import CallbackEvent, PlatformCapabilities, Sender
    from apps.bots.common.handler_context import BotRuntimeContext

    renderer = AsyncMock()
    ctx = BotRuntimeContext(
        bot_name="mirzabenevisbot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )
    event = CallbackEvent(
        platform="telegram",
        chat_id=123,
        message_id=9,
        callback_id="cb",
        data="blog:retry:tok123",
        sender=Sender(id="1"),
    )
    proposal = {"token": "tok123", "topic": "موضوع", "title": "عنوان"}
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "_read_state", return_value={"proposal": proposal}),
        patch.object(
            blog_automation, "_submit_full_article", AsyncMock(return_value="task-2")
        ) as submit,
    ):
        assert await blog_automation.handle_callback(event, ctx) is True

    submit.assert_awaited_once()
    assert submit.await_args.args[0] == "موضوع"
    assert "عنوان" in renderer.edit_message.await_args.args[2]


@pytest.mark.asyncio
async def test_stop_retry_keeps_proposal_without_requeueing() -> None:
    from apps.bots.common.events import CallbackEvent, PlatformCapabilities, Sender
    from apps.bots.common.handler_context import BotRuntimeContext

    renderer = AsyncMock()
    ctx = BotRuntimeContext(
        bot_name="mirzabenevisbot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )
    event = CallbackEvent(
        platform="telegram",
        chat_id=123,
        message_id=9,
        callback_id="cb",
        data="blog:stop:tok123",
        sender=Sender(id="1"),
    )
    proposal = {"token": "tok123", "topic": "موضوع", "title": "عنوان"}
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "_read_state", return_value={"proposal": proposal}),
        patch.object(blog_automation, "_write_state") as write_state,
        patch.object(blog_automation, "_submit_full_article", AsyncMock()) as submit,
    ):
        assert await blog_automation.handle_callback(event, ctx) is True

    submit.assert_not_awaited()
    write_state.assert_not_called()
    assert "عنوان" in renderer.edit_message.await_args.args[2]
    assert renderer.edit_message.await_args.kwargs["inline_keyboard"].rows == []


@pytest.mark.asyncio
async def test_finish_async_publish_publishes_and_clears_proposal() -> None:
    renderer = AsyncMock()
    article_json = json.dumps(
        {
            "title": "T",
            "excerpt": "E",
            "slug": "t",
            "visual_metaphor": "m",
            "limitations": ["Not suitable for binary input"],
            "sources": [
                {"title": "Docs", "url": "https://example.com/docs"},
                {"title": "Repo", "url": "https://github.com/example/repo"},
                {"title": "Release", "url": "https://example.com/releases"},
            ],
            "content": [
                *[
                    {
                        "_type": "block",
                        "style": "h2",
                        "children": [{"_type": "span", "text": heading}],
                    }
                    for heading in ["Problem", "Implementation", "Result"]
                ],
                *[
                    {
                        "_type": "block",
                        "style": "normal",
                        "children": [{"_type": "span", "text": paragraph}],
                    }
                    for paragraph in ["one", "two", "three", "four", "five", "six"]
                ],
                {"_type": "code", "language": "python", "code": "print('ok')"},
            ],
        }
    )
    with (
        patch.object(
            blog_automation,
            "_publish",
            AsyncMock(return_value="https://getmirza.ir/blog/t"),
        ) as publish,
        patch.object(
            blog_automation,
            "_read_state",
            return_value={"proposal": {"token": "tok"}},
        ),
        patch.object(blog_automation, "_write_state") as write_state,
    ):
        await blog_automation.finish_async_publish(
            result_text=article_json,
            meta={"blog_token": "tok", "blog_topic": "موضوع"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )

    publish.assert_awaited_once()
    assert "proposal" not in write_state.call_args.args[0]
    renderer.edit_message.assert_awaited_once()
    assert "https://getmirza.ir/blog/t" in renderer.edit_message.await_args.args[2]


def test_blocks_converts_code_to_blockquote() -> None:
    blocks = blog_automation._blocks(
        [
            {
                "_type": "block",
                "style": "h2",
                "children": [{"_type": "span", "text": "عنوان"}],
            },
            {
                "_type": "block",
                "style": "normal",
                "children": [{"_type": "span", "text": "پاراگراف یک"}],
            },
            {"_type": "code", "language": "python", "code": "print(1)"},
            {
                "_type": "block",
                "style": "weird",
                "children": "پاراگراف دو به صورت رشته",
            },
        ]
    )
    assert len(blocks) == 4
    assert blocks[2]["style"] == "blockquote"
    assert "print(1)" in blocks[2]["children"][0]["text"]
    assert blocks[3]["style"] == "normal"
    assert blocks[3]["children"][0]["text"] == "پاراگراف دو به صورت رشته"


@pytest.mark.asyncio
async def test_finish_async_publish_soft_fails_on_bad_json() -> None:
    renderer = AsyncMock()
    with patch.object(blog_automation, "_publish", AsyncMock()) as publish:
        await blog_automation.finish_async_publish(
            result_text='{"title": "broken"',
            meta={"blog_token": "tok", "blog_title": "عنوان"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )
    publish.assert_not_awaited()
    renderer.edit_message.assert_awaited_once()
    assert "قابل‌خواندن" in renderer.edit_message.await_args.args[2]
    assert "عنوان" in renderer.edit_message.await_args.args[2]
    callbacks = {
        button.callback_data
        for row in renderer.edit_message.await_args.kwargs["inline_keyboard"].rows
        for button in row
    }
    assert callbacks == {"blog:retry:tok", "blog:stop:tok"}


@pytest.mark.asyncio
async def test_finish_async_publish_error_offers_retry_with_approved_title() -> None:
    renderer = AsyncMock()
    with (
        patch.object(blog_automation, "article_quality_issues", return_value=[]),
        patch.object(
            blog_automation, "_publish", AsyncMock(side_effect=RuntimeError("temporary"))
        ),
    ):
        await blog_automation.finish_async_publish(
            result_text='{"title":"Generated title","excerpt":"E","content":[]}',
            meta={"blog_token": "tok", "blog_title": "عنوان مصوب"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )

    message = renderer.edit_message.await_args.args[2]
    keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
    callbacks = {button.callback_data for row in keyboard.rows for button in row}
    assert "عنوان مصوب" in message
    assert callbacks == {"blog:retry:tok", "blog:stop:tok"}


@pytest.mark.asyncio
async def test_task_error_offers_retry_with_article_title() -> None:
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error

    payload = TaskWebhookPayload(uid="task-1", task_status="error", task_report="failed")
    meta = {
        "chat_id": 1,
        "message_id": 2,
        "bot_name": "mirzabenevisbot",
        "blog_publish": True,
        "blog_title": "عنوان مصوب",
        "blog_topic": "موضوع",
        "blog_token": "tok",
    }
    renderer = AsyncMock()
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
    ):
        await _notify_task_error(payload)

    message = renderer.edit_message.await_args.args[2]
    keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
    callbacks = {button.callback_data for row in keyboard.rows for button in row}
    assert "عنوان مصوب" in message
    assert callbacks == {"blog:retry:tok", "blog:stop:tok"}
    remove.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_retry_prompt_is_sent_with_buttons_when_original_message_is_missing() -> None:
    renderer = AsyncMock()
    await blog_automation.notify_async_publish_failure(
        renderer=renderer,
        chat_id=1,
        message_id=None,
        title="عنوان مصوب",
        token="tok",
    )

    renderer.send_inline_text.assert_awaited_once()
    assert "عنوان مصوب" in renderer.send_inline_text.await_args.args[1]
    assert renderer.send_inline_text.await_args.args[2].rows


@pytest.mark.asyncio
async def test_full_article_submission_enables_one_transient_retry() -> None:
    with (
        patch(
            "apps.ai.clients.PrompticClient.execute",
            AsyncMock(return_value={"uid": "task-1"}),
        ) as execute,
        patch("apps.bots.common.media_flow.webhook_url_for", return_value="https://bot/webhook"),
        patch("apps.ai.pending_tasks.add", AsyncMock()) as add,
    ):
        task_uid = await blog_automation._submit_full_article(
            "موضوع",
            article_title="عنوان مصوب",
            chat_id=1,
            message_id=2,
            bot_name="mirzabenevisbot",
            platform="telegram",
            proposal_token="tok",
        )

    assert task_uid == "task-1"
    assert execute.await_args.kwargs["retry_once"] is True
    assert execute.await_args.kwargs["meta_data"]["blog_title"] == "عنوان مصوب"
    add.assert_awaited_once()
    renderer = AsyncMock()
    article_json = json.dumps(
        {
            "title": "Generic AI",
            "excerpt": "AI improves productivity.",
            "content": [],
        }
    )
    with patch.object(blog_automation, "_publish", AsyncMock()) as publish:
        await blog_automation.finish_async_publish(
            result_text=article_json,
            meta={"blog_token": "tok", "blog_topic": "موضوع"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )

    publish.assert_not_awaited()
    renderer.edit_message.assert_awaited_once()
