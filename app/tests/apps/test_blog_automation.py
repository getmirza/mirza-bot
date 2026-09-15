from __future__ import annotations

from unittest.mock import ANY, AsyncMock, patch

import pytest

from apps.bots import blog_automation
from server.config import Settings


class StopDailyLoopError(Exception):
    pass


@pytest.mark.asyncio
async def test_daily_hook_generates_article_proposal_without_user_topic() -> None:
    renderer = AsyncMock()
    proposal = {
        "title": "چطور هوش مصنوعی را بهتر ارزیابی کنیم؟",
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
        patch.object(blog_automation, "_read_state", return_value={}),
        patch.object(blog_automation, "_write_state") as write_state,
        patch.object(blog_automation.asyncio, "sleep", stop_after_first_delivery),
        pytest.raises(StopDailyLoopError),
    ):
        await blog_automation._daily_loop(renderer)

    draft.assert_awaited_once_with(ANY, full=False)
    renderer.send_inline_text.assert_awaited_once()
    message = renderer.send_inline_text.await_args.args[1]
    assert proposal["title"] in message
    assert "یک ایده بفرستید" not in message
    keyboard = renderer.send_inline_text.await_args.args[2]
    callbacks = {button.callback_data for row in keyboard.rows for button in row}
    assert callbacks == {
        "blog:approve:" + write_state.call_args.args[0]["proposal"]["token"],
        "blog:reject:" + write_state.call_args.args[0]["proposal"]["token"],
    }
    assert write_state.call_args.args[0]["proposal"]["topic"] == proposal["title"]
