"""Tests for the "get audio" button on video results."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import audio_export, keyboards
from apps.bots.common.audio_export import AudioExportError, handle_audio_callback
from apps.bots.common.events import CallbackEvent, Sender
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _event(data: str = "audio:get") -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


def _artifact(source_type: str = "video", **meta: object) -> SimpleNamespace:
    return SimpleNamespace(
        source_type=source_type,
        meta_data={"task_uid": "task-1", **meta},
    )


def _patches(artifact: object | None, *, verified: bool = True):
    bot_user = MagicMock(preferred_language="fa", telegram_workspace_id="ws1")
    return (
        patch.object(
            audio_export,
            "require_verified_callback",
            AsyncMock(return_value=("u1", bot_user) if verified else None),
        ),
        patch.object(
            audio_export,
            "get_artifact_by_platform_message",
            AsyncMock(return_value=artifact),
        ),
    )


class TestWhoGetsTheButton:
    @pytest.mark.parametrize(
        ("content_type", "source_type"),
        [
            ("video", None),
            ("youtube", None),
            ("url", "x_video"),
            ("url", "instagram_video"),
            ("voice", "x_video"),
        ],
    )
    def test_video_origins_get_it(
        self, content_type: str, source_type: str | None
    ) -> None:
        assert audio_export.wants_audio_button(content_type, source_type)

    @pytest.mark.parametrize(
        ("content_type", "source_type"),
        [
            ("voice", None),
            ("audio", None),
            ("document", None),
            ("url", None),
            ("url", "webpage"),
            ("promptic", None),
        ],
    )
    def test_others_do_not(self, content_type: str, source_type: str | None) -> None:
        assert not audio_export.wants_audio_button(content_type, source_type)

    def test_youtube_uses_the_youtube_task_type(self) -> None:
        assert audio_export.toolkit_task_type("youtube") == "youtube"
        assert audio_export.toolkit_task_type("video") == "transcribe"
        assert audio_export.toolkit_task_type("url") == "transcribe"


class TestKeyboard:
    def _callbacks(self, **kwargs: object) -> list[str | None]:
        keyboard = keyboards.md_result_keyboard("video", **kwargs)
        return [button.callback_data for row in keyboard.rows for button in row]

    def test_button_is_added_on_request(self) -> None:
        assert "audio:get" in self._callbacks(audio_button=True)

    def test_button_is_absent_by_default(self) -> None:
        assert "audio:get" not in self._callbacks()

    def test_raw_transcript_button_stays(self) -> None:
        assert "action:raw_transcript" in self._callbacks(audio_button=True)


class TestCallback:
    async def test_other_callbacks_are_ignored(self) -> None:
        assert not await handle_audio_callback(
            "action:summarize", _event("action:summarize"), _ctx(AsyncMock()), "fa"
        )

    async def test_sends_the_audio_as_a_reply_document(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact("video"))
        with (
            verified,
            artifact,
            patch.object(
                audio_export,
                "request_audio",
                AsyncMock(
                    return_value={"url": "http://media/f/1", "filename": "a.mp3"}
                ),
            ) as request,
            patch.object(audio_export, "fetch_audio", AsyncMock(return_value=b"mp3")),
        ):
            assert await handle_audio_callback(
                "audio:get", _event(), _ctx(renderer), "fa"
            )

        request.assert_awaited_once_with("transcribe", "task-1", "u1")
        args = renderer.send_document.await_args
        assert args.args[:3] == (1, b"mp3", "a.mp3")
        assert args.kwargs["reply_to"] == 2

    async def test_youtube_result_asks_for_the_youtube_task(self) -> None:
        verified, artifact = _patches(_artifact("youtube"))
        with (
            verified,
            artifact,
            patch.object(
                audio_export, "request_audio", AsyncMock(return_value={"url": "u"})
            ) as request,
            patch.object(audio_export, "fetch_audio", AsyncMock(return_value=b"x")),
        ):
            await handle_audio_callback("audio:get", _event(), _ctx(AsyncMock()), "fa")

        assert request.await_args.args[0] == "youtube"

    async def test_social_link_result_is_accepted(self) -> None:
        verified, artifact = _patches(_artifact("url", source_kind="x_video"))
        with (
            verified,
            artifact,
            patch.object(
                audio_export, "request_audio", AsyncMock(return_value={"url": "u"})
            ),
            patch.object(audio_export, "fetch_audio", AsyncMock(return_value=b"x")),
        ):
            renderer = AsyncMock()
            await handle_audio_callback("audio:get", _event(), _ctx(renderer), "fa")

        renderer.send_document.assert_awaited_once()

    @pytest.mark.parametrize(
        "artifact",
        [None, _artifact("voice"), SimpleNamespace(source_type="video", meta_data={})],
    )
    async def test_non_video_or_unknown_message_gets_no_audio(self, artifact) -> None:
        renderer = AsyncMock()
        verified, found = _patches(artifact)
        with (
            verified,
            found,
            patch.object(audio_export, "request_audio", AsyncMock()) as request,
        ):
            assert await handle_audio_callback(
                "audio:get", _event(), _ctx(renderer), "fa"
            )

        request.assert_not_awaited()
        renderer.send_document.assert_not_awaited()
        renderer.send_text.assert_awaited_once()

    async def test_unverified_user_gets_nothing(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact(), verified=False)
        with (
            verified,
            artifact,
            patch.object(audio_export, "request_audio", AsyncMock()) as request,
        ):
            assert await handle_audio_callback(
                "audio:get", _event(), _ctx(renderer), "fa"
            )

        request.assert_not_awaited()
        renderer.send_document.assert_not_awaited()

    @pytest.mark.parametrize(
        "key",
        [
            "messages.audio_rate_limited",
            "messages.audio_too_long",
            "messages.audio_failed",
        ],
    )
    async def test_failures_tell_the_user_and_send_no_file(self, key: str) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(
                audio_export,
                "request_audio",
                AsyncMock(side_effect=AudioExportError(key)),
            ),
        ):
            await handle_audio_callback("audio:get", _event(), _ctx(renderer), "fa")

        renderer.send_document.assert_not_awaited()
        assert renderer.send_text.await_count == 2  # "preparing", then the failure


class TestToolkitCall:
    def _response(self, status: int) -> httpx.Response:
        return httpx.Response(
            status, request=httpx.Request("POST", "http://t/audio-exports")
        )

    @pytest.mark.parametrize(
        ("status", "key"),
        [
            (429, "messages.audio_rate_limited"),
            (422, "messages.audio_too_long"),
            (502, "messages.audio_failed"),
            (404, "messages.audio_failed"),
        ],
    )
    async def test_status_maps_to_a_message(self, status: int, key: str) -> None:
        client = MagicMock()
        client.post = AsyncMock(return_value=self._response(status))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(audio_export, "toolkit_client", return_value=context),
            pytest.raises(AudioExportError) as error,
        ):
            await audio_export.request_audio("transcribe", "t1", "u1")

        assert error.value.key == key

    async def test_success_returns_the_export(self) -> None:
        client = MagicMock()
        client.post = AsyncMock(
            return_value=httpx.Response(
                200,
                json={"url": "http://media/f/1", "filename": "a.mp3"},
                request=httpx.Request("POST", "http://t/audio-exports"),
            )
        )
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock(return_value=False)

        with patch.object(audio_export, "toolkit_client", return_value=context):
            result = await audio_export.request_audio("youtube", "t1", "u1")

        assert result["url"] == "http://media/f/1"
        assert client.post.await_args.kwargs["json"] == {
            "task_type": "youtube",
            "task_uid": "t1",
            "user_id": "u1",
        }

    async def test_network_error_becomes_a_failure(self) -> None:
        client = MagicMock()
        client.post = AsyncMock(side_effect=httpx.ConnectError("down"))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(audio_export, "toolkit_client", return_value=context),
            pytest.raises(AudioExportError),
        ):
            await audio_export.request_audio("transcribe", "t1", "u1")

    async def test_fetch_failure_becomes_a_failure(self) -> None:
        with (
            patch.object(
                httpx.AsyncClient, "get", AsyncMock(side_effect=httpx.ConnectError("x"))
            ),
            pytest.raises(AudioExportError),
        ):
            await audio_export.fetch_audio("http://media/f/1")

    async def test_fetch_returns_the_bytes(self) -> None:
        response = httpx.Response(
            200, content=b"mp3", request=httpx.Request("GET", "http://media/f/1")
        )
        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=response)):
            assert await audio_export.fetch_audio("http://media/f/1") == b"mp3"
