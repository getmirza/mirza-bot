"""Markdown file fallback, protected callbacks, and repeated actions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from apps.bots.common import delivery
from apps.bots.common.callbacks.content import get_content
from apps.bots.common.events import CallbackEvent, Sender


async def test_long_telegram_fallback_is_one_markdown_file():
    renderer = SimpleNamespace(
        platform="telegram", send_inline_text=AsyncMock(return_value=SimpleNamespace(id=90)),
        send_text=AsyncMock(return_value=SimpleNamespace(id=91)),
        send_document=AsyncMock(return_value=SimpleNamespace(id=92)),
    )
    body = "این نتیجه فارسی است و عدد ۱۲۳ دارد.\n" * 500
    with patch.object(delivery.Settings, "telegram_rich_enabled", False), patch(
        "apps.bots.common.titles.suggest_result_title",
        AsyncMock(return_value="نتیجه فارسی"),
    ) as title, patch.object(
        delivery.MediaClient, "upload_with_id", AsyncMock(return_value=("url", "file"))
    ):
        result = await delivery.deliver_result(renderer, chat_id=12, message_id=5,
            result=body, content_type="promptic", user_id="owner")
    renderer.send_document.assert_awaited_once()
    sent = renderer.send_document.call_args.kwargs
    assert sent["file_data"] == body.encode("utf-8")
    # A result with no name of its own is named after its topic (2026-10-31).
    assert sent["file_name"] == "نتیجه فارسی.md"
    assert sent["reply_to"] == 5
    title.assert_awaited_once()
    assert result.message_id == 92
    renderer.send_text.assert_not_awaited()
    renderer.send_inline_text.assert_not_awaited()


async def test_rich_timeout_falls_back_to_the_normal_path():
    # Owner rule (2026-10-28): a duplicate is acceptable, a missing result is not.
    renderer = SimpleNamespace(
        platform="telegram",
        send_rich_text=AsyncMock(side_effect=httpx.ReadTimeout("uncertain")),
        send_text=AsyncMock(return_value=SimpleNamespace(id=91)),
        delete_message=AsyncMock(),
    )
    with patch.object(delivery.Settings, "telegram_rich_enabled", True):
        result = await delivery.deliver_result(
            renderer, chat_id=1, message_id=2, result="hello", content_type="text",
            include_actions=False,
        )
    assert result.message_id == 91


async def test_expired_callback_never_processes_display_text_or_downloads():
    renderer = SimpleNamespace(download_document=AsyncMock(return_value=b"wrong content"))
    event = CallbackEvent(chat_id=12, message_id=5, message_text="preview", sender=Sender(id=42))
    with patch("apps.bots.common.context.get_artifact_by_platform_message", AsyncMock(return_value=None)):
        assert await get_content(event, SimpleNamespace(renderer=renderer), user_id="owner") == ""
    renderer.download_document.assert_not_awaited()
