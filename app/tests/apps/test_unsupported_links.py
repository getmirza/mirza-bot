"""Unsupported sites are explained before any processing task is submitted."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.events import MessageEvent
from apps.bots.common.link_router import LinkKind, classify_url
from apps.bots.common.urls import handle_urls_message


@pytest.mark.parametrize("url", [
    "https://github.com/AgriciDaniel/claude-seo",
    "https://www.GitHub.com/org/repo/blob/main/README.md",
    "https://github.com:443/org/repo?url=https://youtu.be/abc",
    "https://github.com/org/repo?next=youtube.com",
])
def test_github_links_are_explicitly_unsupported(url):
    assert classify_url(url) == LinkKind.unsupported


@pytest.mark.parametrize("url", [
    "https://example.com/article?ref=github.com",
    "https://github.com.example.org/article",
])
def test_github_text_does_not_block_unrelated_hosts(url):
    assert classify_url(url) == LinkKind.webpage


@pytest.mark.parametrize("locale", ["fa", "en"])
async def test_github_notice_replies_without_processing_or_caption_inference(locale):
    renderer = SimpleNamespace(send_text=AsyncMock())
    ctx = SimpleNamespace(renderer=renderer, bot_name="bot")
    event = MessageEvent(chat_id=12, message_id=34)
    with (
        patch("apps.bots.common.urls.classify_attachment_caption", AsyncMock()) as caption,
        patch("apps.bots.common.urls._submit_async_urls", AsyncMock()) as submit,
    ):
        await handle_urls_message(
            event, ctx, "https://github.com/AgriciDaniel/claude-seo", "owner", locale
        )
    caption.assert_not_awaited()
    submit.assert_not_awaited()
    renderer.send_text.assert_awaited_once()
    args, kwargs = renderer.send_text.await_args
    assert args[0] == 12 and kwargs["reply_to"] == 34
    assert ("گیت‌هاب" if locale == "fa" else "GitHub") in args[1]
    assert "تیم فنی" not in args[1]
