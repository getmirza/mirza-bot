from __future__ import annotations

import json
import logging
from datetime import datetime
from unittest.mock import ANY, AsyncMock, patch

import httpx
import pytest
import sentry_sdk

from apps.ai.clients import InsufficientCreditsError
from apps.bots import blog_automation
from apps.bots.blog_image_prompt import BlogImageError
from server.config import Settings


class StopDailyLoopError(Exception):
    pass


def _tehran(day: str, hour: int) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00").replace(
        tzinfo=blog_automation.TEHRAN
    )


# Before 08:00 Tehran, so the loop does not catch up and waits for its schedule.
_BEFORE_RUN_TIME = _tehran("2026-10-22", 7)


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


def test_audio_and_ocr_calendar_covers_thirty_days_from_2026_12_09() -> None:
    from datetime import date, timedelta

    start = date(2026, 12, 9)
    dates = [(start + timedelta(days=offset)).isoformat() for offset in range(30)]
    plans = [blog_automation.EDITORIAL_CALENDAR[day] for day in dates]

    assert all(
        plan.get(field) for plan in plans for field in ("pillar", "title", "deliverable", "audience")
    )
    pillars = " ".join(plan["pillar"] for plan in plans)
    # The owner asked for the new STT models, the TTS models and OCR explicitly.
    assert "STT" in pillars and "TTS" in pillars and "OCR" in pillars
    assert sum(plan["pillar"].startswith("TTS") for plan in plans) >= 6
    assert len({plan["title"] for plan in plans}) == 30


def test_mlops_series_covers_every_day_with_complete_plans() -> None:
    from datetime import date, timedelta

    start = date(2026, 11, 18)
    dates = [(start + timedelta(days=offset)).isoformat() for offset in range(14)]
    plans = [blog_automation.EDITORIAL_CALENDAR[day] for day in dates]

    assert all(plan["pillar"].startswith("MLOps") for plan in plans)
    assert all(plan["title"] and plan["deliverable"] and plan["audience"] for plan in plans)
    # The owner asked for these three themes explicitly.
    pillars = " ".join(plan["pillar"] for plan in plans)
    assert "parallelism" in pillars and "caching" in pillars and "overload" in pillars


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
        patch.object(blog_automation, "_now", return_value=_BEFORE_RUN_TIME),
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
    today = _BEFORE_RUN_TIME.date().isoformat()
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
        patch.object(blog_automation, "_now", return_value=_BEFORE_RUN_TIME),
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
        patch.object(blog_automation, "_now", return_value=_BEFORE_RUN_TIME),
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
            AsyncMock(
                return_value=blog_automation.PublishedArticle(
                    "https://getmirza.ir/blog/t"
                )
            ),
        ) as publish,
        patch.object(
            blog_automation,
            "_read_state",
            return_value={"proposal": {"token": "tok"}},
        ),
        patch.object(blog_automation, "_write_state") as write_state,
    ):
        published = await blog_automation.finish_async_publish(
            result_text=article_json,
            meta={"blog_token": "tok", "blog_topic": "موضوع"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )

    assert published is True
    publish.assert_awaited_once()
    assert "proposal" not in write_state.call_args.args[0]
    renderer.edit_message.assert_awaited_once()
    assert "https://getmirza.ir/blog/t" in renderer.edit_message.await_args.args[2]
    assert "تصویر پیش‌فرض" not in renderer.edit_message.await_args.args[2]


@pytest.mark.asyncio
async def test_finish_async_publish_accepts_style_written_as_type() -> None:
    # Real draft (2026-12-13): the model wrote {"_type": "h2"} / {"_type":
    # "normal"} instead of {"_type": "block", "style": ...}; the quality gate
    # counted 0 headings and the admin got a needless retry prompt.
    renderer = AsyncMock()
    article_json = json.dumps(
        {
            "title": "T",
            "excerpt": "E",
            "slug": "t",
            "limitations": ["Not suitable for binary input"],
            "sources": [
                {"title": "Docs", "url": "https://example.com/docs"},
                {"title": "Repo", "url": "https://github.com/example/repo"},
                {"title": "Release", "url": "https://example.com/releases"},
            ],
            "content": [
                *[
                    {"_type": "h2", "children": [{"_type": "span", "text": h}]}
                    for h in ["Problem", "Implementation", "Result"]
                ],
                *[
                    {"_type": "normal", "children": [{"_type": "span", "text": p}]}
                    for p in ["one", "two", "three", "four", "five", "six"]
                ],
                {"_type": "code", "language": "python", "code": "print('ok')"},
            ],
        }
    )
    publish = AsyncMock(
        return_value=blog_automation.PublishedArticle(
            url="https://getmirza.ir/blog/t", image_error=None
        )
    )
    with (
        patch.object(blog_automation, "_publish", publish),
        patch.object(blog_automation, "_read_state", return_value={}),
        patch.object(blog_automation, "_write_state"),
    ):
        published = await blog_automation.finish_async_publish(
            result_text=article_json,
            meta={"blog_token": "tok"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )

    assert published is True
    blocks = blog_automation._blocks(publish.await_args.args[0]["content"])
    assert [b["style"] for b in blocks].count("h2") == 3
    assert [b["style"] for b in blocks].count("normal") == 6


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
        published = await blog_automation.finish_async_publish(
            result_text='{"title": "broken"',
            meta={"blog_token": "tok", "blog_title": "عنوان"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )
    assert published is False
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


# --- Daily run: missing plan, look-ahead, catch-up, outcome record ----------

_PLAN = {"title": "عنوان تقویم", "deliverable": "خروجی", "audience": "مخاطب"}


def _calendar(*days: str) -> dict[str, dict[str, str]]:
    return {day: {**_PLAN, "title": f"عنوان {day}"} for day in days}


@pytest.fixture
def state_file(tmp_path):
    path = tmp_path / "blog_automation.json"
    with patch.object(blog_automation, "STATE_PATH", path):
        yield path


def _state(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class _FingerprintHandler(logging.Handler):
    """Record (template, level, Sentry fingerprint active at emit time)."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[tuple[str, int, list[str] | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        # Scope.fingerprint is write-only; _fingerprint is what events receive.
        fingerprint = sentry_sdk.get_current_scope()._fingerprint
        self.records.append((record.msg, record.levelno, fingerprint))


@pytest.fixture
def blog_log():
    handler = _FingerprintHandler()
    blog_logger = logging.getLogger(blog_automation.__name__)
    previous_level, previous_disabled = blog_logger.level, blog_logger.disabled
    blog_logger.addHandler(handler)
    blog_logger.setLevel(logging.DEBUG)
    blog_logger.disabled = False  # dictConfig disables import-time loggers
    yield handler.records
    blog_logger.removeHandler(handler)
    blog_logger.setLevel(previous_level)
    blog_logger.disabled = previous_disabled


@pytest.mark.asyncio
async def test_missing_plan_is_a_grouped_warning_and_admin_hears_every_missing_day(
    state_file, blog_log
) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", AsyncMock()) as draft,
    ):
        with patch.object(blog_automation, "_now", return_value=_tehran("2026-11-18", 8)):
            first = await blog_automation._run_daily_proposal(renderer, trigger="schedule")
            # A restart later the same day must not repeat the notice.
            again = await blog_automation._run_daily_proposal(renderer, trigger="catch_up")
        with patch.object(blog_automation, "_now", return_value=_tehran("2026-11-19", 8)):
            next_day = await blog_automation._run_daily_proposal(renderer, trigger="schedule")

    assert (first, again, next_day) == ("skipped:no_plan",) * 3
    draft.assert_not_awaited()
    renderer.send_inline_text.assert_not_awaited()
    notices = [call.args for call in renderer.send_text.await_args_list]
    assert [args[0] for args in notices] == [123, 123]
    assert "2026-11-18" in notices[0][1]
    assert "2026-11-19" in notices[1][1]
    assert "موضوعی به‌صورت خودکار انتخاب نمی‌کنم" in notices[1][1]

    assert not [rec for rec in blog_log if rec[1] >= logging.ERROR]
    missing = [rec for rec in blog_log if "editorial plan missing" in rec[0]]
    assert len(missing) == 3
    assert {rec[0] for rec in missing} == {missing[0][0]}  # constant template
    assert all(rec[1] == logging.WARNING for rec in missing)
    assert all(rec[2] == ["blog-editorial-plan-missing"] for rec in missing)

    state = _state(state_file)
    assert "last_prompt_date" not in state
    assert [
        (run["date"], run["trigger"], run["outcome"]) for run in state["daily_runs"]
    ] == [
        ("2026-11-18", "schedule", "skipped:no_plan"),
        ("2026-11-18", "catch_up", "skipped:no_plan"),
        ("2026-11-19", "schedule", "skipped:no_plan"),
    ]
    assert all(run["trace_id"] for run in state["daily_runs"])


@pytest.mark.asyncio
async def test_lookahead_warns_each_day_before_the_calendar_runs_out(
    state_file, blog_log
) -> None:
    renderer = AsyncMock()
    days = [f"2026-11-{day:02d}" for day in range(10, 18)]
    proposal = {"title": "x", "excerpt": "خلاصه", "slug": "x"}
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 7),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar(*days)),
        patch.object(blog_automation, "_draft", AsyncMock(return_value=proposal)),
    ):
        with patch.object(blog_automation, "_now", return_value=_tehran("2026-11-10", 8)):
            assert await blog_automation._run_daily_proposal(renderer, trigger="schedule") == "proposed"
        assert renderer.send_text.await_count == 0  # 11-11..11-17 all planned

        with patch.object(blog_automation, "_now", return_value=_tehran("2026-11-11", 8)):
            assert await blog_automation._run_daily_proposal(renderer, trigger="schedule") == "proposed"
            # Same day again (manual trigger already proposed): no second notice.
            assert (
                await blog_automation._run_daily_proposal(renderer, trigger="schedule")
                == "skipped:already_proposed"
            )
        with patch.object(blog_automation, "_now", return_value=_tehran("2026-11-12", 8)):
            assert await blog_automation._run_daily_proposal(renderer, trigger="schedule") == "proposed"

    assert renderer.send_inline_text.await_count == 3
    notices = [call.args[1] for call in renderer.send_text.await_args_list]
    assert len(notices) == 2
    assert "2026-11-18" in notices[0]
    assert "2026-11-17" in notices[0]
    assert "1 روز بدون موضوع" in notices[0]
    assert "2 روز بدون موضوع" in notices[1]
    gap_logs = [rec for rec in blog_log if "calendar gap ahead" in rec[0]]
    assert len(gap_logs) == 2
    assert all(rec[1] == logging.WARNING for rec in gap_logs)
    assert all(rec[2] == ["blog-editorial-calendar-gap-ahead"] for rec in gap_logs)


@pytest.mark.asyncio
async def test_lookahead_notice_failure_keeps_the_proposed_outcome(state_file) -> None:
    renderer = AsyncMock()
    renderer.send_text.side_effect = RuntimeError("telegram down")
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 3),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", AsyncMock(return_value={"excerpt": "e"})),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 8)),
    ):
        outcome = await blog_automation._run_daily_proposal(renderer, trigger="schedule")

    assert outcome == "proposed"
    renderer.send_inline_text.assert_awaited_once()
    assert _state(state_file)["admin_notified"] == {"calendar_gap": "2026-11-17"}


@pytest.mark.asyncio
async def test_lookahead_can_be_disabled(state_file) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 0),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", AsyncMock(return_value={"excerpt": "e"})),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 8)),
    ):
        assert await blog_automation._run_daily_proposal(renderer, trigger="schedule") == "proposed"
    renderer.send_text.assert_not_awaited()


class _Clock:
    """Fake wall clock for the blog module; each ``asyncio.sleep`` advances it."""

    def __init__(self, *moments: datetime) -> None:
        self.moments = list(moments)
        self.sleeps: list[float] = []

    def patches(self) -> tuple[object, object]:
        clock = self

        class _FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.moments[0].astimezone(tz)

        async def sleep(seconds: float) -> None:
            clock.sleeps.append(seconds)
            clock.moments.pop(0)
            if not clock.moments:
                raise StopDailyLoopError

        return (
            patch.object(blog_automation, "datetime", _FakeDatetime),
            patch.object(blog_automation.asyncio, "sleep", sleep),
        )


@pytest.mark.asyncio
async def test_daily_loop_tells_admin_about_every_missing_day(
    state_file, blog_log
) -> None:
    renderer = AsyncMock()
    clock = _Clock(
        _tehran("2026-11-18", 7), _tehran("2026-11-18", 8), _tehran("2026-11-19", 8)
    )
    fake_datetime, fake_sleep = clock.patches()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        fake_datetime,
        fake_sleep,
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    assert clock.sleeps == [3600, 86400, 86400]
    notices = [call.args[1] for call in renderer.send_text.await_args_list]
    assert len(notices) == 2
    assert "2026-11-18" in notices[0]
    assert "2026-11-19" in notices[1]
    assert not [rec for rec in blog_log if rec[1] >= logging.ERROR]


@pytest.mark.asyncio
async def test_restart_after_run_time_catches_up_once_without_duplicates(
    state_file,
) -> None:
    state_file.write_text(json.dumps({"last_prompt_date": "2026-10-21"}), encoding="utf-8")
    renderer = AsyncMock()
    planned = _calendar(*(f"2026-10-{day}" for day in range(22, 31)))
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", planned),
        patch.object(blog_automation, "_draft", AsyncMock(return_value={"excerpt": "e"})) as draft,
    ):
        # The second restart on the same day reuses the last_prompt_date guard.
        for _restart in range(2):
            clock = _Clock(_tehran("2026-10-22", 9))
            fake_datetime, fake_sleep = clock.patches()
            with fake_datetime, fake_sleep, pytest.raises(StopDailyLoopError):
                await blog_automation._daily_loop(renderer)
            assert clock.sleeps == [23 * 3600]  # next run is tomorrow 08:00

    draft.assert_awaited_once()
    renderer.send_inline_text.assert_awaited_once()
    assert "عنوان 2026-10-22" in renderer.send_inline_text.await_args.args[1]
    state = _state(state_file)
    assert state["last_prompt_date"] == "2026-10-22"
    assert [(run["trigger"], run["outcome"]) for run in state["daily_runs"]] == [
        ("catch_up", "proposed")
    ]


def _toolkit_500() -> httpx.HTTPStatusError:
    # MIRZA-BOT-2T: after a server boot ai-toolkit answered 500 for a few seconds.
    request = httpx.Request("POST", "http://ai-toolkit:8000/chat/completions")
    return httpx.HTTPStatusError(
        "Server error '500 Internal Server Error'",
        request=request,
        response=httpx.Response(500, request=request),
    )


@pytest.mark.asyncio
async def test_short_outage_does_not_lose_the_proposal_of_the_day(state_file) -> None:
    renderer = AsyncMock()
    clock = _Clock(
        datetime(2027, 1, 1, 8, 18, tzinfo=blog_automation.TEHRAN),
        datetime(2027, 1, 1, 8, 28, tzinfo=blog_automation.TEHRAN),
    )
    fake_datetime, fake_sleep = clock.patches()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 0),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2027-01-01")),
        patch.object(
            blog_automation,
            "_draft",
            AsyncMock(side_effect=[_toolkit_500(), {"excerpt": "e"}]),
        ),
        fake_datetime,
        fake_sleep,
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    renderer.send_inline_text.assert_awaited_once()
    assert "عنوان 2027-01-01" in renderer.send_inline_text.await_args.args[1]
    assert [
        (run["trigger"], run["outcome"]) for run in _state(state_file)["daily_runs"]
    ] == [("catch_up", "failed:HTTPStatusError"), ("retry", "proposed")]


@pytest.mark.asyncio
async def test_retries_are_limited_and_the_admin_hears_once(state_file) -> None:
    renderer = AsyncMock()
    times = [_tehran("2027-01-01", hour) for hour in (8, 9, 10, 11)]
    clock = _Clock(*times)
    fake_datetime, fake_sleep = clock.patches()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 0),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2027-01-01")),
        patch.object(
            blog_automation, "_draft", AsyncMock(side_effect=_toolkit_500())
        ) as draft,
        fake_datetime,
        fake_sleep,
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    assert draft.await_count == 4
    assert clock.sleeps == [600, 1800, 3600, 21 * 3600]  # then tomorrow 08:00
    renderer.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_stops_when_the_day_is_over(state_file) -> None:
    clock = _Clock(
        datetime(2027, 1, 1, 23, 55, tzinfo=blog_automation.TEHRAN),
        datetime(2027, 1, 2, 0, 5, tzinfo=blog_automation.TEHRAN),
    )
    fake_datetime, fake_sleep = clock.patches()
    planned = _calendar("2027-01-01", "2027-01-02")
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", planned),
        patch.object(
            blog_automation, "_draft", AsyncMock(side_effect=_toolkit_500())
        ) as draft,
        fake_datetime,
        fake_sleep,
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(AsyncMock())

    draft.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_before_run_time_waits_for_the_schedule(state_file) -> None:
    renderer = AsyncMock()
    clock = _Clock(_tehran("2026-10-22", 7))
    fake_datetime, fake_sleep = clock.patches()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "_draft", AsyncMock()) as draft,
        fake_datetime,
        fake_sleep,
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    draft.assert_not_awaited()
    assert clock.sleeps == [3600]


@pytest.mark.asyncio
async def test_failed_missing_plan_notice_is_logged_and_keeps_the_outcome(
    state_file, blog_log
) -> None:
    renderer = AsyncMock()
    renderer.send_text.side_effect = RuntimeError("telegram down")
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", {}),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-18", 8)),
    ):
        outcome = await blog_automation._run_daily_proposal(renderer, trigger="schedule")

    assert outcome == "skipped:no_plan"
    errors = [rec for rec in blog_log if rec[1] == logging.ERROR]
    assert [rec[0] for rec in errors] == [
        "Blog admin notice could not be sent kind=%s date=%s"
    ]
    state = _state(state_file)
    assert state["daily_runs"][-1]["outcome"] == "skipped:no_plan"
    # Claimed before sending: a restart loop cannot spam the admin.
    assert state["admin_notified"] == {"editorial_plan_missing": "2026-11-18"}


@pytest.mark.asyncio
async def test_unexpected_run_failure_is_recorded_and_does_not_raise(
    state_file, blog_log
) -> None:
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", {}),
        patch.object(
            blog_automation,
            "_report_missing_plan",
            AsyncMock(side_effect=OSError("disk full")),
        ),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-18", 8)),
    ):
        outcome = await blog_automation._run_daily_proposal(
            AsyncMock(), trigger="schedule"
        )

    assert outcome == "failed:OSError"
    assert ("Daily blog run failed", logging.ERROR) in [rec[:2] for rec in blog_log]
    assert _state(state_file)["daily_runs"][-1]["outcome"] == "failed:OSError"


@pytest.mark.asyncio
async def test_generic_draft_failure_is_recorded_with_its_reason(state_file) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", AsyncMock(side_effect=TimeoutError())),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 8)),
    ):
        outcome = await blog_automation._run_daily_proposal(renderer, trigger="schedule")

    assert outcome == "failed:TimeoutError"
    notices = [call.args[1] for call in renderer.send_text.await_args_list]
    assert any("خطای موقت" in notice for notice in notices)
    assert _state(state_file)["daily_runs"][-1]["outcome"] == "failed:TimeoutError"


@pytest.mark.asyncio
async def test_failed_day_is_retried_on_restart_but_admin_is_told_once(
    state_file,
) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 0),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(
            blog_automation, "_draft", AsyncMock(side_effect=TimeoutError())
        ) as draft,
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 9)),
    ):
        outcomes = [
            await blog_automation._run_daily_proposal(renderer, trigger=trigger)
            for trigger in ("schedule", "catch_up", "catch_up")
        ]

    assert outcomes == ["failed:TimeoutError"] * 3
    assert draft.await_count == 3  # each restart retries the day
    renderer.send_text.assert_awaited_once()
    notice = renderer.send_text.await_args.args[1]
    assert "در اجرای بعدی دوباره تلاش می‌کنم" in notice
    assert "فردا" not in notice


@pytest.mark.asyncio
async def test_insufficient_credits_notice_is_sent_once_on_every_blocked_day(
    state_file,
) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 0),
        patch.object(
            blog_automation,
            "EDITORIAL_CALENDAR",
            _calendar("2026-11-16", "2026-11-17"),
        ),
        patch.object(
            blog_automation,
            "_draft",
            AsyncMock(side_effect=InsufficientCreditsError()),
        ),
    ):
        for day in ("2026-11-16", "2026-11-16", "2026-11-17"):
            with patch.object(blog_automation, "_now", return_value=_tehran(day, 8)):
                assert (
                    await blog_automation._run_daily_proposal(renderer, trigger="schedule")
                    == "failed:insufficient_credits"
                )

    # One notice per blocked day, not one notice and then silence.
    assert renderer.send_text.await_count == 2
    assert _state(state_file)["daily_proposal_error"] == "insufficient_credits"


@pytest.mark.asyncio
async def test_run_keeps_a_proposal_saved_while_the_model_was_drafting(
    state_file,
) -> None:
    # The admin sends /blog-topic while the daily draft is still running.
    async def draft_while_admin_proposes(*_args: object, **_kwargs: object) -> dict:
        state_file.write_text(
            json.dumps({"proposal": {"token": "from-blog-topic"}}), encoding="utf-8"
        )
        raise TimeoutError

    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", draft_while_admin_proposes),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 8)),
    ):
        outcome = await blog_automation._run_daily_proposal(
            AsyncMock(), trigger="schedule"
        )

    assert outcome == "failed:TimeoutError"
    state = _state(state_file)
    assert state["proposal"] == {"token": "from-blog-topic"}
    assert state["daily_runs"][-1]["outcome"] == "failed:TimeoutError"


@pytest.mark.asyncio
async def test_run_does_not_restore_a_proposal_the_admin_rejected(state_file) -> None:
    renderer = AsyncMock()

    # The admin taps reject as soon as the proposal arrives.
    async def reject_on_arrival(*_args: object) -> None:
        state = _state(state_file)
        state.pop("proposal")
        state_file.write_text(json.dumps(state), encoding="utf-8")

    renderer.send_inline_text.side_effect = reject_on_arrival
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(Settings, "blog_calendar_lookahead_days", 3),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", AsyncMock(return_value={"excerpt": "e"})),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 8)),
    ):
        outcome = await blog_automation._run_daily_proposal(renderer, trigger="schedule")

    assert outcome == "proposed"
    state = _state(state_file)
    assert "proposal" not in state
    assert state["last_prompt_date"] == "2026-11-17"
    assert state["admin_notified"] == {"calendar_gap": "2026-11-17"}
    assert state["daily_runs"][-1]["outcome"] == "proposed"


@pytest.mark.asyncio
async def test_run_without_admin_chat_is_recorded_as_skipped(state_file) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", None),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 8)),
        patch.object(blog_automation, "_draft", AsyncMock()) as draft,
    ):
        outcome = await blog_automation._run_daily_proposal(renderer, trigger="schedule")

    assert outcome == "skipped:no_admin_chat"
    draft.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_run_history_is_capped(state_file) -> None:
    old_runs = [{"date": f"run-{index}"} for index in range(40)]
    state_file.write_text(
        json.dumps({"daily_runs": [*old_runs, "corrupt"]}), encoding="utf-8"
    )
    with (
        patch.object(Settings, "admin_chat_id", None),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 8)),
    ):
        await blog_automation._run_daily_proposal(AsyncMock(), trigger="schedule")

    runs = _state(state_file)["daily_runs"]
    assert len(runs) == blog_automation.DAILY_RUN_HISTORY
    assert runs[-1]["date"] == "2026-11-17"
    assert runs[0] == {"date": "run-11"}


@pytest.mark.asyncio
async def test_manual_trigger_on_missing_plan_warns_and_records(
    state_file, blog_log
) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", {}),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-18", 10)),
    ):
        assert await blog_automation.trigger_daily_proposal(renderer) is False

    assert not [rec for rec in blog_log if rec[1] >= logging.ERROR]
    run = _state(state_file)["daily_runs"][-1]
    assert (run["trigger"], run["outcome"]) == ("manual", "skipped:no_plan")


@pytest.mark.asyncio
async def test_manual_trigger_proposes_and_records(state_file) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", AsyncMock(return_value={"excerpt": "e"})),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 10)),
    ):
        assert await blog_automation.trigger_daily_proposal(renderer) is True

    renderer.send_inline_text.assert_awaited_once()
    assert "عنوان 2026-11-17" in renderer.send_inline_text.await_args.args[1]
    state = _state(state_file)
    assert state["last_prompt_date"] == "2026-11-17"
    assert state["daily_runs"][-1]["outcome"] == "proposed"


@pytest.mark.asyncio
async def test_manual_trigger_failure_is_recorded_and_raised(state_file) -> None:
    renderer = AsyncMock()
    with (
        patch.object(Settings, "admin_chat_id", "123"),
        patch.object(blog_automation, "EDITORIAL_CALENDAR", _calendar("2026-11-17")),
        patch.object(blog_automation, "_draft", AsyncMock(side_effect=RuntimeError("x"))),
        patch.object(blog_automation, "_now", return_value=_tehran("2026-11-17", 10)),
        pytest.raises(RuntimeError),
    ):
        await blog_automation.trigger_daily_proposal(renderer)

    assert _state(state_file)["daily_runs"][-1]["outcome"] == "failed:RuntimeError"


# --- Publish: image fallback is visible ------------------------------------

_ARTICLE = {
    "title": "T",
    "excerpt": "E",
    "slug": "t",
    "content": [
        {"_type": "block", "style": "normal", "children": [{"_type": "span", "text": text}]}
        for text in ("one", "two", "three")
    ],
}


def _blog_endpoint(captured: list[dict]):
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(201, json={"url": "https://getmirza.ir/blog/t"})

    def factory(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    return patch.object(blog_automation.httpx, "AsyncClient", factory)


@pytest.mark.parametrize(
    ("failure", "label"),
    [
        (
            BlogImageError(
                "AI Toolkit rejected image generation status=400 model=m "
                "detail=Unknown or unavailable image model",
                status_code=400,
                model="m",
            ),
            "generate:400",
        ),
        (
            BlogImageError(
                "Image download failed host=s3 status=403",
                status_code=403,
                stage="download",
            ),
            "download:403",
        ),
        (ValueError("Image generation returned no image"), "ValueError"),
    ],
)
@pytest.mark.asyncio
async def test_publish_records_image_failure_cause_and_reports_fallback(
    blog_log, failure: Exception, label: str
) -> None:
    captured: list[dict] = []
    with (
        patch.object(Settings, "blog_automation_token", "token"),
        patch.object(
            blog_automation,
            "generate_and_store_blog_image",
            AsyncMock(side_effect=failure),
        ),
        _blog_endpoint(captured),
    ):
        published = await blog_automation._publish(dict(_ARTICLE))

    assert published == blog_automation.PublishedArticle(
        "https://getmirza.ir/blog/t", image_error=label
    )
    assert published.image_fallback is True
    assert captured[0]["featuredImageUrl"] == blog_automation.FALLBACK_IMAGE_URL
    errors = [rec for rec in blog_log if rec[1] == logging.ERROR]
    assert len(errors) == 1
    assert "fallback image" in errors[0][0]
    # Generation and download failures with the same status do not group.
    assert errors[0][2] == [f"blog-image-fallback:{label}"]


@pytest.mark.asyncio
async def test_publish_uses_generated_image(blog_log) -> None:
    captured: list[dict] = []
    with (
        patch.object(Settings, "blog_automation_token", "token"),
        patch.object(
            blog_automation,
            "generate_and_store_blog_image",
            AsyncMock(return_value="https://media/blog.png"),
        ),
        _blog_endpoint(captured),
    ):
        published = await blog_automation._publish(dict(_ARTICLE))

    assert published.image_fallback is False
    assert published.image_error is None
    assert captured[0]["featuredImageUrl"] == "https://media/blog.png"
    assert all(rec[1] < logging.ERROR for rec in blog_log)


@pytest.mark.parametrize(
    ("image_error", "expected", "hint_expected"),
    [("generate:402", "generate:402", True), ("download:403", "download:403", False)],
)
@pytest.mark.asyncio
async def test_finish_async_publish_tells_admin_why_the_fallback_image_was_used(
    image_error: str, expected: str, hint_expected: bool
) -> None:
    renderer = AsyncMock()
    with (
        patch.object(blog_automation, "article_quality_issues", return_value=[]),
        patch.object(
            blog_automation,
            "_publish",
            AsyncMock(
                return_value=blog_automation.PublishedArticle(
                    "https://getmirza.ir/blog/t", image_error=image_error
                )
            ),
        ),
        patch.object(blog_automation, "_read_state", return_value={}),
    ):
        await blog_automation.finish_async_publish(
            result_text=json.dumps(_ARTICLE),
            meta={"blog_token": "tok", "blog_title": "عنوان"},
            renderer=renderer,
            chat_id=1,
            message_id=2,
        )

    message = renderer.edit_message.await_args.args[2]
    assert "https://getmirza.ir/blog/t" in message
    assert "تصویر پیش‌فرض استفاده شد" in message
    assert expected in message
    # A 402 is filtered out of Sentry, so the admin note is where it shows up.
    assert ("اعتبار حساب ساخت تصویر کافی نیست" in message) is hint_expected
