"""No-file fallback, protected callbacks, and repeated actions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apps.bots.common import delivery
from apps.bots.common.callbacks.content import get_content
from apps.bots.common.events import CallbackEvent, Sender


async def test_long_telegram_fallback_is_chat_text_without_llm_title_or_file():
    renderer = SimpleNamespace(
        platform="telegram", send_inline_text=AsyncMock(return_value=SimpleNamespace(id=90)),
        send_text=AsyncMock(return_value=SimpleNamespace(id=91)), send_document=AsyncMock(),
    )
    body = "این نتیجه فارسی است و عدد ۱۲۳ دارد.\n" * 500
    with patch.object(delivery.Settings, "telegram_rich_enabled", False), patch(
        "apps.bots.common.titles.suggest_result_title", AsyncMock(return_value="عنوان")
    ) as title:
        result = await delivery.deliver_result(renderer, chat_id=12, message_id=5,
            result=body, content_type="promptic", user_id="owner")
    renderer.send_document.assert_not_awaited()
    title.assert_not_awaited()
    assert len(result.message_ids) > 1
    assert renderer.send_text.await_count + renderer.send_inline_text.await_count > 1


async def test_rich_timeout_does_not_fall_back_and_duplicate_message():
    renderer = SimpleNamespace(platform="telegram", send_rich_text=AsyncMock(side_effect=httpx.ReadTimeout("uncertain")))
    with patch.object(delivery.Settings, "telegram_rich_enabled", True):
        with pytest.raises(httpx.ReadTimeout):
            await delivery.deliver_result(renderer, chat_id=1, message_id=2, result="hello", content_type="text")


async def test_expired_callback_never_processes_display_text_or_downloads():
    renderer = SimpleNamespace(download_document=AsyncMock(return_value=b"wrong content"))
    event = CallbackEvent(chat_id=12, message_id=5, message_text="preview", sender=Sender(id=42))
    with patch("apps.bots.common.context.get_artifact_by_platform_message", AsyncMock(return_value=None)):
        assert await get_content(event, SimpleNamespace(renderer=renderer), user_id="owner") == ""
    renderer.download_document.assert_not_awaited()
