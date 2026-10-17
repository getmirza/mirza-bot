"""Links we cannot read must be answered with "not supported", not a fake wait."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.ai.routes import TaskWebhookPayload, _notify_task_error
from apps.bots.common import urls
from apps.bots.common.events import MessageEvent, Sender
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.link_router import (
    LinkKind,
    classify_url,
    is_unsupported_source_error,
)
from utils.i18n import text


@pytest.mark.parametrize(
    "url",
    [
        "https://www.tiktok.com/@a/video/1",
        "https://vm.tiktok.com/ZM123/",
        "https://www.facebook.com/watch/?v=1",
        "https://m.facebook.com/story.php?id=1",
        "https://fb.watch/abc/",
        "https://vimeo.com/123",
        "https://www.aparat.com/v/abcd",
        "https://www.twitch.tv/somebody",
        "https://www.instagram.com/some_profile/",
        "https://www.instagram.com/explore/tags/cats/",
    ],
)
def test_unreadable_sites_and_instagram_non_posts_are_unsupported(url: str) -> None:
    assert classify_url(url) is LinkKind.unsupported


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://www.instagram.com/reel/Dehzy-bSicc/?exln=abc", LinkKind.social_post),
        ("https://instagram.com/p/ABC123", LinkKind.social_post),
        ("https://x.com/example/status/123456789", LinkKind.social_post),
        ("https://youtu.be/abc123", LinkKind.youtube),
        ("https://example.com/article", LinkKind.webpage),
        # Look-alike hosts must not be caught by a suffix match.
        ("https://nottiktok.com/page", LinkKind.webpage),
        ("https://myfacebook.com.example.org/x", LinkKind.webpage),
    ],
)
def test_supported_and_lookalike_links_are_not_flagged(url: str, kind: LinkKind) -> None:
    assert classify_url(url) is kind


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("x_video_unavailable:recovery_exhausted", True),
        ("x_video_unavailable:error.api.fetch.empty", True),
        ("unsupported_url", True),
        ("  X_VIDEO_UNAVAILABLE:media_not_found ", True),
        ("insufficient_quota", False),
        ("Transcription job status is error", False),
        ("", False),
        (None, False),
    ],
)
def test_unsupported_source_error_detection(raw: str | None, expected: bool) -> None:
    assert is_unsupported_source_error(raw) is expected


class _Renderer:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, chat_id, text_value, reply_to=None, reply_keyboard=None):
        self.sent.append(text_value)
        return MagicMock(id=len(self.sent))

    async def edit_message(self, chat_id, message_id, text_value=None, inline_keyboard=None):
        self.sent.append(text_value)


def _event() -> MessageEvent:
    return MessageEvent(
        platform="telegram", chat_id=1, message_id=7, text="x",
        sender=Sender(id="tg1", first_name="Ali"),
    )


@pytest.mark.asyncio
async def test_unsupported_link_is_answered_at_once_without_a_processing_message() -> None:
    renderer = _Renderer()
    ctx = BotRuntimeContext(
        bot_name="b", platform="telegram", renderer=renderer,
        capabilities=MagicMock(), bot_username="bot",
    )
    submit = AsyncMock(return_value="task-1")
    with patch.object(urls.media_flow, "submit_url", submit):
        await urls._submit_async_urls(
            _event(), ctx,
            ["https://www.tiktok.com/@a/video/1"],
            None, None, "u1", "fa",
        )
    submit.assert_not_awaited()
    assert renderer.sent == [text("messages.link_unsupported", locale="fa")]


@pytest.mark.asyncio
async def test_supported_link_next_to_unsupported_one_is_still_processed() -> None:
    renderer = _Renderer()
    ctx = BotRuntimeContext(
        bot_name="b", platform="telegram", renderer=renderer,
        capabilities=MagicMock(), bot_username="bot",
    )
    submit = AsyncMock(return_value="task-1")
    with patch.object(urls.media_flow, "submit_url", submit):
        await urls._submit_async_urls(
            _event(), ctx,
            ["https://vimeo.com/1", "https://youtu.be/abc123"],
            None, None, "u1", "fa",
        )
    assert submit.await_count == 1
    assert renderer.sent[0] == text("messages.link_unsupported", locale="fa")
    assert renderer.sent[1] == text("messages.processing", locale="fa")


async def _run_error(raw: str) -> tuple[AsyncMock, AsyncMock]:
    payload = TaskWebhookPayload(uid="t", task_status="error", task_report=raw)
    meta = {"chat_id": 1, "message_id": 2, "bot_name": "b", "locale": "fa", "user_id": "u"}
    show = AsyncMock()
    recover = AsyncMock(return_value=None)
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=_Renderer()),
        patch("apps.ai.routes._show_task_error", show),
        patch("apps.ai.recovery.recover_failed_task", recover),
        patch("apps.ai.insights.emit_job_event", AsyncMock()),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
    ):
        await _notify_task_error(payload)
    return show, recover


@pytest.mark.asyncio
async def test_failed_social_link_says_unsupported_without_retry_or_admin_alert() -> None:
    show, recover = await _run_error("x_video_unavailable:recovery_exhausted")
    recover.assert_not_awaited()
    kwargs = show.await_args.kwargs
    assert kwargs["error_text"] == text("messages.link_unsupported", locale="fa")
    assert kwargs["notify_admin"] is False


@pytest.mark.asyncio
async def test_other_failures_keep_the_retry_and_admin_alert() -> None:
    show, recover = await _run_error("Transcription job status is error")
    recover.assert_awaited_once()
    show.assert_not_awaited()  # recover returned None: the retry succeeded silently
