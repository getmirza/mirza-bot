"""
Product-contract regression pack for previously un-gated bot paths.

These tests assert user-facing behavior. They exist so coverage cannot hide
gateway, Convert, URL routing, onboarding, or task-progress regressions.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import task_poller
from apps.bots.common.callbacks.convert import (
    _viewer_media_url,
    handle_convert_callback,
)
from apps.bots.common.events import (
    CallbackEvent,
    MessageEvent,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.media_flow import submit_url
from apps.bots.common.onboarding import (
    contact_user_id_matches,
    is_typed_phone_rejection,
)
from apps.bots.telegram.normalizer import telethon_chat_type
from utils.clients.media import MediaClient


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _callback(data: str) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


def _message() -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=1,
        message_id=10,
        sender=Sender(id=9),
        text="link",
    )


class TestViewerMediaUrl:
    def test_rejects_signed_s3_query(self) -> None:
        s3 = "https://bucket.s3.amazonaws.com/x?AWSAccessKeyId=AKIA"
        assert _viewer_media_url(s3, None) is None

    def test_rejects_rfs_host(self) -> None:
        assert _viewer_media_url("https://rfs.uln.me/file/1", None) is None

    def test_accepts_media_https(self) -> None:
        url = "https://media.uln.me/v1/f/abc"
        assert _viewer_media_url(url, None) == url

    def test_file_id_builds_media_service_url(self) -> None:
        assert _viewer_media_url(None, "file-1") == MediaClient.media_file_url("file-1")


class TestConvertUsesArtifact:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("callback", "fmt", "magic"),
        [
            ("convert:docx", "docx", b"PK"),
            ("convert:pdf", "pdf", b"%PDF-"),
        ],
    )
    async def test_convert_passes_artifact_id_without_decoding_attachment(
        self, callback: str, fmt: str, magic: bytes
    ) -> None:
        renderer = AsyncMock()
        get_content = AsyncMock()
        convert = AsyncMock(return_value=magic)
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(
                    return_value={
                        "artifact_id": "artifact-1",
                        "file_name_hint": "source.pdf",
                    }
                ),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "utils.clients.toolkit.download_markdown_artifact",
                AsyncMock(side_effect=RuntimeError("no download")),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                get_content,
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                convert,
            ),
        ):
            assert await handle_convert_callback(
                callback, _callback(callback), _ctx(renderer), "fa", "u1"
            )

        get_content.assert_not_awaited()
        convert.assert_awaited_once_with(
            "", fmt, title="source.pdf", artifact_id="artifact-1", user_id="u1"
        )
        renderer.send_document.assert_awaited()


class TestSubmitUrlRouting:
    @pytest.mark.asyncio
    async def test_youtube_goes_to_youtube_submit(self) -> None:
        youtube = AsyncMock(return_value="yt-1")
        with patch("apps.bots.common.media_flow.submit_youtube", youtube):
            uid = await submit_url(
                event=_message(),
                bot_name="test-bot",
                url="https://youtu.be/abcdefghijk",
                response_message_id=11,
                user_id="u1",
            )
        youtube.assert_awaited()
        assert uid == "yt-1"

    @pytest.mark.asyncio
    async def test_gdrive_audio_goes_to_transcribe(self) -> None:
        transcribe = AsyncMock(return_value="tr-1")
        with (
            patch(
                "apps.bots.common.media_flow.probe_gdrive_content_kind",
                AsyncMock(return_value="transcribe"),
            ),
            patch(
                "apps.bots.common.media_flow.submit_transcribe_url",
                transcribe,
            ),
            patch("apps.ai.pending_tasks.add", AsyncMock()),
        ):
            uid = await submit_url(
                event=_message(),
                bot_name="test-bot",
                url="https://drive.google.com/file/d/abc123/view",
                response_message_id=11,
                user_id="u1",
            )
        transcribe.assert_awaited()
        assert uid == "tr-1"

    @pytest.mark.asyncio
    async def test_webpage_goes_to_webpage_submit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("server.config.Settings.library_users", "u1")
        webpage = AsyncMock(return_value="web-1")
        with patch("apps.bots.common.media_flow.submit_webpage", webpage):
            uid = await submit_url(
                event=_message(),
                bot_name="test-bot",
                url="https://example.com/article",
                response_message_id=11,
                user_id="u1",
            )
        webpage.assert_awaited()
        assert webpage.await_args.args[2]["source_url"] == "https://example.com/article"
        assert uid == "web-1"

    @pytest.mark.asyncio
    async def test_youtube_and_x_links_keep_the_original_link_and_ref(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("server.config.Settings.library_users", "u1")
        youtube = AsyncMock(return_value="yt-1")
        transcribe = AsyncMock(return_value="x-1")
        with (
            patch("apps.bots.common.media_flow.submit_youtube", youtube),
            patch("apps.bots.common.media_flow.submit_transcribe_url", transcribe),
            patch("apps.ai.pending_tasks.add", AsyncMock()),
        ):
            await submit_url(
                event=_message(),
                bot_name="test-bot",
                url="https://youtu.be/dQw4w9WgXcQ",
                response_message_id=11,
                user_id="u1",
            )
            await submit_url(
                event=_message(),
                bot_name="test-bot",
                url="https://x.com/a/status/1",
                response_message_id=11,
                user_id="u1",
            )
        for meta in (youtube.await_args.args[2], transcribe.await_args.args[2]):
            assert meta["client_ref"].startswith("telegram:")
            assert "mode" not in meta
        assert youtube.await_args.args[2]["source_url"] == "https://youtu.be/dQw4w9WgXcQ"
        assert transcribe.await_args.args[2]["source_url"] == "https://x.com/a/status/1"
        # Two links of one message are two sources, and the ref names the bot.
        refs = {
            youtube.await_args.args[2]["client_ref"],
            transcribe.await_args.args[2]["client_ref"],
        }
        assert len(refs) == 2
        assert all(r.startswith("telegram:test-bot:") for r in refs)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/posts/user_title-123",
            "https://t.me/channel_name/123",
        ],
    )
    async def test_text_social_post_goes_to_webpage_task(self, url: str) -> None:
        webpage = AsyncMock(return_value="social-1")
        with patch("apps.bots.common.media_flow.submit_webpage", webpage):
            uid = await submit_url(
                event=_message(),
                bot_name="test-bot",
                url=url,
                response_message_id=11,
                user_id="u1",
            )

        webpage.assert_awaited_once()
        assert webpage.await_args.args[2]["social_platform"] in {
            "linkedin",
            "telegram",
        }
        assert uid == "social-1"

    @pytest.mark.parametrize(
        "url",
        [
            "https://x.com/example/status/123456789",
            "https://www.instagram.com/p/ABC123",
        ],
    )
    async def test_media_social_post_goes_to_transcribe_task(self, url: str) -> None:
        transcribe = AsyncMock(return_value="social-1")
        with (
            patch("apps.bots.common.media_flow.submit_transcribe_url", transcribe),
            patch("apps.ai.pending_tasks.add", AsyncMock()),
            patch("apps.bots.common.media_flow._record_job_received", AsyncMock()),
        ):
            uid = await submit_url(
                event=_message(),
                bot_name="test-bot",
                url=url,
                response_message_id=11,
                user_id="u1",
            )

        transcribe.assert_awaited_once()
        assert transcribe.await_args.args[2]["social_platform"] in {"x", "instagram"}
        assert uid == "social-1"

    @pytest.mark.asyncio
    async def test_direct_pdf_goes_to_ocr(self) -> None:
        ocr = AsyncMock(return_value="ocr-1")
        with (
            patch("apps.bots.common.media_flow.submit_ocr_url", ocr),
            patch("apps.ai.pending_tasks.add", AsyncMock()),
        ):
            uid = await submit_url(
                event=_message(),
                bot_name="test-bot",
                url="https://cdn.example.com/scan.pdf",
                response_message_id=11,
                user_id="u1",
            )
        ocr.assert_awaited()
        assert uid == "ocr-1"


class TestOnboardingFailClosed:
    def test_typed_phone_is_rejected_command_is_not(self) -> None:
        assert is_typed_phone_rejection("+989121234567") is True
        assert is_typed_phone_rejection("/start") is False

    def test_contact_must_match_sender(self) -> None:
        event = _message()
        sender = event.sender
        assert sender is not None
        assert contact_user_id_matches(event, None) is False
        assert contact_user_id_matches(event, 0) is False
        assert contact_user_id_matches(event, sender.id) is True


class TestTelegramGroupChatType:
    def test_titled_chat_is_group_not_private(self) -> None:
        chat = SimpleNamespace(title="Friends")
        assert telethon_chat_type(chat) == "group"


class TestTaskPollerProgress:
    @pytest.mark.asyncio
    async def test_notifies_after_progress_interval(self) -> None:
        submitted = 1_000.0
        task = {"task_uid": "t1", "submitted_at": submitted}
        with (
            patch("apps.ai.pending_tasks.touch", AsyncMock()) as touch,
            patch(
                "apps.ai.task_poller._notify_progress",
                AsyncMock(),
            ) as notify,
        ):
            await task_poller._handle_still_processing(
                task, submitted, submitted + task_poller.PROGRESS_NOTIFY_INTERVAL + 1
            )
        touch.assert_awaited_once_with("t1")
        notify.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_notify_before_interval(self) -> None:
        submitted = 1_000.0
        task = {"task_uid": "t1", "submitted_at": submitted}
        with (
            patch("apps.ai.pending_tasks.touch", AsyncMock()),
            patch(
                "apps.ai.task_poller._notify_progress",
                AsyncMock(),
            ) as notify,
        ):
            await task_poller._handle_still_processing(task, submitted, submitted + 1)
        notify.assert_not_awaited()
