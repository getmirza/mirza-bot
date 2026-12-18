from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.urls import _submit_async_urls


@pytest.mark.parametrize(("url", "expected"), [
    ("https://youtu.be/dQw4w9WgXcQ", "۲۰ ثانیه"),
    ("https://x.com/user/status/12345", "۱ دقیقه"),
    ("https://www.instagram.com/reel/ABC123/", "اینستاگرام"),
])
async def test_link_wait_and_failure(url, expected):
    event = SimpleNamespace(chat_id=1, message_id=2)
    renderer = AsyncMock()
    renderer.send_text.return_value = SimpleNamespace(message_id=3)
    ctx = SimpleNamespace(renderer=renderer, bot_name="test")
    with patch("apps.bots.common.urls.media_flow.submit_url", AsyncMock(return_value=None)):
        await _submit_async_urls(event, ctx, [url], None, None, "u", "fa")
    assert expected in renderer.send_text.await_args.args[1]
    if "instagram" in url:
        assert "فایل" in renderer.edit_message.await_args.args[2]
