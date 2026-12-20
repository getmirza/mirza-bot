"""Tests for the "subtitles" button on video results."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import keyboards, subtitle_export
from apps.bots.common.events import CallbackEvent, Sender
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities
from apps.bots.common.subtitle_export import (
    SubtitleExportError,
    handle_subtitle_callback,
)


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _event(data: str = "subtitle:menu", message_id: int = 2) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=message_id,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


def _artifact(source_type: str = "promptic", **meta: object) -> SimpleNamespace:
    return SimpleNamespace(
        source_type=source_type,
        meta_data={
            "task_uid": "promptic-1",
            "source_task_uid": "yt-1",
            "source_kind": "youtube",
            **meta,
        },
    )


def _patches(artifact: object | None, export: AsyncMock | None = None):
    bot_user = MagicMock(preferred_language="fa", telegram_workspace_id="ws1")
    return (
        patch.object(
            subtitle_export,
            "require_verified_callback",
            AsyncMock(return_value=("u1", bot_user)),
        ),
        patch.object(
            subtitle_export,
            "get_artifact_by_platform_message",
            AsyncMock(return_value=artifact),
        ),
        patch.object(
            subtitle_export,
            "request_subtitles",
            export
            or AsyncMock(
                return_value={"filename": "lesson.fa.srt", "content": "1\n00:00..."}
            ),
        ),
    )


class TestWhoGetsTheButton:
    @pytest.mark.parametrize(
        ("content_type", "source_kind"),
        [
            ("video", None),
            ("youtube", "youtube"),
            ("promptic", "youtube"),
            ("voice", "mp4"),
            ("voice", "x_video"),
            ("voice", "instagram_video"),
        ],
    )
    def test_videos_get_it(self, content_type: str, source_kind: str | None) -> None:
        assert subtitle_export.wants_subtitle_button(content_type, source_kind)

    @pytest.mark.parametrize(
        ("content_type", "source_kind"),
        [("voice", "ogg"), ("voice", "m4a"), ("document", "pdf"), ("url", "webpage")],
    )
    def test_audio_and_documents_do_not(
        self, content_type: str, source_kind: str | None
    ) -> None:
        assert not subtitle_export.wants_subtitle_button(content_type, source_kind)

    def test_keyboard_adds_it_only_on_request(self) -> None:
        def callbacks(**kwargs: object) -> list[str]:
            keyboard = keyboards.md_result_keyboard("voice", **kwargs)
            return [b.callback_data for row in keyboard.rows for b in row]

        assert "subtitle:menu" in callbacks(subtitle_button=True)
        assert "subtitle:menu" not in callbacks()

    def test_language_picker_offers_original_first_and_carries_the_result(
        self,
    ) -> None:
        keyboard = subtitle_export.language_keyboard(77, "fa")
        data = [b.callback_data for row in keyboard.rows for b in row]

        assert data[0] == "sub:orig:77"
        assert "sub:fa:77" in data
        assert "sub:en:77" in data
        assert all(len(d.encode()) <= 64 for d in data)


class TestCallback:
    async def test_other_callbacks_are_ignored(self) -> None:
        renderer = AsyncMock()

        assert not await handle_subtitle_callback(
            "audio:get", _event("audio:get"), _ctx(renderer), "fa"
        )
        renderer.send_text.assert_not_awaited()

    async def test_menu_sends_the_language_picker(self) -> None:
        renderer = AsyncMock()
        verified, artifact, export = _patches(_artifact())
        with verified, artifact, export as requested:
            assert await handle_subtitle_callback(
                "subtitle:menu", _event(), _ctx(renderer), "fa"
            )

        renderer.send_inline_text.assert_awaited_once()
        keyboard = renderer.send_inline_text.await_args.args[2]
        assert keyboard.rows[0][0].callback_data == "sub:orig:2"
        requested.assert_not_awaited()

    async def test_translation_uses_the_source_task_and_sends_the_file(self) -> None:
        renderer = AsyncMock()
        verified, artifact, export = _patches(_artifact())
        with verified, artifact as looked_up, export as requested:
            assert await handle_subtitle_callback(
                "sub:fa:2", _event("sub:fa:2", message_id=5), _ctx(renderer), "fa"
            )

        requested.assert_awaited_once_with("youtube", "yt-1", "u1", "fa")
        assert looked_up.await_args.args[2] == "2"
        renderer.send_document.assert_awaited_once()
        args = renderer.send_document.await_args
        assert args.args[1] == b"1\n00:00..."
        assert args.args[2] == "lesson.fa.srt"
        assert args.kwargs["reply_to"] == 2
        assert "فارسی" in args.kwargs["caption"]
        renderer.delete_message.assert_awaited_once_with(1, 5)

    async def test_original_language_asks_for_no_translation(self) -> None:
        renderer = AsyncMock()
        verified, artifact, export = _patches(
            _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        )
        with verified, artifact, export as requested:
            await handle_subtitle_callback(
                "sub:orig:2", _event("sub:orig:2"), _ctx(renderer), "fa"
            )

        requested.assert_awaited_once_with("transcribe", "tr-1", "u1", None)

    async def test_old_result_without_source_task_falls_back_to_task_uid(
        self,
    ) -> None:
        renderer = AsyncMock()
        artifact = SimpleNamespace(
            source_type="youtube",
            meta_data={"task_uid": "yt-9", "source_kind": "youtube"},
        )
        verified, looked_up, export = _patches(artifact)
        with verified, looked_up, export as requested:
            await handle_subtitle_callback(
                "sub:en:2", _event("sub:en:2"), _ctx(renderer), "fa"
            )

        requested.assert_awaited_once_with("youtube", "yt-9", "u1", "en")

    @pytest.mark.parametrize("data", ["sub:xx:2", "sub:fa", "sub:"])
    async def test_bad_language_or_message_is_refused(self, data: str) -> None:
        renderer = AsyncMock()
        verified, artifact, export = _patches(_artifact())
        with verified, artifact, export as requested:
            assert await handle_subtitle_callback(
                data, _event(data), _ctx(renderer), "fa"
            )

        requested.assert_not_awaited()
        renderer.send_text.assert_awaited_once()

    async def test_non_video_result_is_refused(self) -> None:
        renderer = AsyncMock()
        verified, artifact, export = _patches(_artifact("voice", source_kind="ogg"))
        with verified, artifact, export as requested:
            await handle_subtitle_callback(
                "subtitle:menu", _event(), _ctx(renderer), "fa"
            )

        requested.assert_not_awaited()
        renderer.send_inline_text.assert_not_awaited()
        renderer.send_text.assert_awaited_once()

    async def test_toolkit_failure_replaces_the_picker_with_the_reason(self) -> None:
        renderer = AsyncMock()
        failing = AsyncMock(
            side_effect=SubtitleExportError("messages.subtitle_no_credit")
        )
        verified, artifact, export = _patches(_artifact(), failing)
        with verified, artifact, export:
            await handle_subtitle_callback(
                "sub:fa:2", _event("sub:fa:2", message_id=5), _ctx(renderer), "fa"
            )

        renderer.send_document.assert_not_awaited()
        last_edit = renderer.edit_message.await_args
        assert "اعتبار" in last_edit.kwargs["text"]


class TestRequest:
    @pytest.mark.parametrize(
        ("status", "key"),
        [
            (402, "messages.subtitle_no_credit"),
            (404, "messages.subtitle_unavailable"),
            (422, "messages.subtitle_unavailable"),
            (502, "messages.subtitle_failed"),
        ],
    )
    async def test_status_maps_to_message(self, status: int, key: str) -> None:
        response = httpx.Response(status, request=httpx.Request("POST", "http://t"))
        client = AsyncMock()
        client.post = AsyncMock(return_value=response)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(subtitle_export, "toolkit_client", return_value=context),
            pytest.raises(SubtitleExportError) as error,
        ):
            await subtitle_export.request_subtitles("youtube", "t", "u", "fa")

        assert error.value.key == key


class TestSubtitleVideo:
    """The video with its subtitles on it, for a video the user sent as a file."""

    def _video_patches(self, artifact: object | None, export: AsyncMock | None = None):
        verified, looked_up, _ = _patches(artifact)
        return (
            verified,
            looked_up,
            patch.object(
                subtitle_export,
                "request_subtitle_video",
                export
                or AsyncMock(
                    return_value={
                        "url": "http://media/v",
                        "filename": "subtitled_x.orig.mp4",
                        "duration_s": 61.0,
                        "language": "orig",
                        "usage_amount": 1.0,
                    }
                ),
            ),
            patch("apps.bots.common.action_requests.claim", AsyncMock(return_value=True)),
            patch("apps.bots.common.action_requests.release", AsyncMock()),
            patch(
                "apps.bots.common.highlight_clip.download_to_file",
                AsyncMock(side_effect=lambda url, path: path.write_bytes(b"mp4")),
            ),
        )

    @pytest.mark.parametrize(
        ("source_kind", "offered"),
        [
            ("mp4", True), ("mov", True), ("x_video", True), ("instagram_video", True),
            ("youtube", False), ("voice", False), (None, False),
        ],
    )
    def test_a_video_file_or_an_x_or_instagram_post_can_be_burned(
        self, source_kind: str | None, offered: bool
    ) -> None:
        assert subtitle_export.wants_video_option(source_kind) is offered

    def test_picker_offers_the_video_button_only_when_asked_and_not_inside_itself(
        self,
    ) -> None:
        def data(**kwargs: bool) -> list[str]:
            keyboard = subtitle_export.language_keyboard(77, "fa", **kwargs)
            return [b.callback_data for row in keyboard.rows for b in row]

        assert data(video_option=True)[-1] == "subv:menu:77"
        assert "subv:menu:77" not in data()
        video_picker = data(video=True, video_option=True)
        assert video_picker[0] == "subv:orig:77"
        assert "subv:fa:77" in video_picker
        assert "subv:menu:77" not in video_picker
        assert all(len(d.encode()) <= 64 for d in video_picker)

    async def test_the_srt_menu_of_a_file_video_gets_the_video_button(self) -> None:
        renderer = AsyncMock()
        artifact = _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        verified, looked_up, *_ = self._video_patches(artifact)
        with verified, looked_up:
            await handle_subtitle_callback(
                "subtitle:menu", _event(), _ctx(renderer), "fa"
            )

        keyboard = renderer.send_inline_text.await_args.args[2]
        assert keyboard.rows[-1][0].callback_data == "subv:menu:2"

    async def test_a_link_video_gets_no_video_button(self) -> None:
        renderer = AsyncMock()
        verified, looked_up, *_ = self._video_patches(_artifact())
        with verified, looked_up:
            await handle_subtitle_callback(
                "subtitle:menu", _event(), _ctx(renderer), "fa"
            )

        keyboard = renderer.send_inline_text.await_args.args[2]
        data = [b.callback_data for row in keyboard.rows for b in row]
        assert not any(d.startswith("subv:") for d in data)

    async def test_the_video_menu_sends_the_video_language_picker(self) -> None:
        renderer = AsyncMock()
        artifact = _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        verified, looked_up, *_ = self._video_patches(artifact)
        with verified, looked_up:
            await handle_subtitle_callback(
                "subv:menu:2", _event("subv:menu:2"), _ctx(renderer), "fa"
            )

        keyboard = renderer.send_inline_text.await_args.args[2]
        assert keyboard.rows[0][0].callback_data == "subv:orig:2"

    async def test_the_video_is_made_sent_to_the_result_and_the_picker_removed(
        self,
    ) -> None:
        renderer = AsyncMock()
        artifact = _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        verified, looked_up, request, claim, release, download = self._video_patches(
            artifact
        )
        with verified, looked_up, request as requested, claim, release, download:
            await handle_subtitle_callback(
                "subv:orig:2", _event("subv:orig:2", message_id=5), _ctx(renderer), "fa"
            )

        requested.assert_awaited_once_with("tr-1", "u1", None)
        renderer.send_video.assert_awaited_once()
        args = renderer.send_video.await_args
        assert args.args[2] == "subtitled_x.orig.mp4"
        assert args.kwargs["reply_to"] == 2
        assert "1" in args.kwargs["caption"]  # the cost line
        renderer.delete_message.assert_awaited_once_with(1, 5)

    async def test_a_translation_asks_for_its_language(self) -> None:
        renderer = AsyncMock()
        artifact = _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        verified, looked_up, request, claim, release, download = self._video_patches(
            artifact
        )
        with verified, looked_up, request as requested, claim, release, download:
            await handle_subtitle_callback(
                "subv:en:2", _event("subv:en:2"), _ctx(renderer), "fa"
            )

        requested.assert_awaited_once_with("tr-1", "u1", "en")

    async def test_a_link_video_is_refused_even_if_the_button_is_forged(self) -> None:
        renderer = AsyncMock()
        verified, looked_up, request, *_ = self._video_patches(_artifact())
        with verified, looked_up, request as requested:
            await handle_subtitle_callback(
                "subv:orig:2", _event("subv:orig:2"), _ctx(renderer), "fa"
            )

        requested.assert_not_awaited()
        renderer.send_text.assert_awaited_once()

    async def test_a_second_tap_while_it_is_being_made_starts_nothing(self) -> None:
        renderer = AsyncMock()
        artifact = _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        verified, looked_up, request, _, release, download = self._video_patches(
            artifact
        )
        busy = patch(
            "apps.bots.common.action_requests.claim", AsyncMock(return_value=False)
        )
        with verified, looked_up, request as requested, busy, release, download:
            await handle_subtitle_callback(
                "subv:orig:2", _event("subv:orig:2"), _ctx(renderer), "fa"
            )

        requested.assert_not_awaited()
        renderer.send_video.assert_not_awaited()

    async def test_a_refusal_replaces_the_picker_with_the_reason_and_frees_the_slot(
        self,
    ) -> None:
        renderer = AsyncMock()
        artifact = _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        failing = AsyncMock(
            side_effect=SubtitleExportError("messages.subtitle_video_no_credit")
        )
        verified, looked_up, request, claim, release, download = self._video_patches(
            artifact, failing
        )
        with verified, looked_up, request, claim, release as released, download:
            await handle_subtitle_callback(
                "subv:orig:2", _event("subv:orig:2", message_id=5), _ctx(renderer), "fa"
            )

        renderer.send_video.assert_not_awaited()
        assert "اعتبار" in renderer.edit_message.await_args.kwargs["text"]
        released.assert_awaited_once()

    @pytest.mark.parametrize(
        ("status", "key"),
        [
            (402, "messages.subtitle_video_no_credit"),
            (404, "messages.subtitle_video_unavailable"),
            (422, "messages.subtitle_video_unsuitable"),
            (429, "messages.subtitle_video_rate_limited"),
            (502, "messages.subtitle_video_failed"),
        ],
    )
    async def test_status_maps_to_message(self, status: int, key: str) -> None:
        response = httpx.Response(status, request=httpx.Request("POST", "http://t"))
        client = AsyncMock()
        client.post = AsyncMock(return_value=response)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(subtitle_export, "toolkit_client", return_value=context),
            pytest.raises(SubtitleExportError) as error,
        ):
            await subtitle_export.request_subtitle_video("t", "u", "fa")

        assert error.value.key == key


class TestConvertMenu:
    """
    The convert menu offers subtitles, and Back keeps the result's buttons.

    Source: owner report 2026-10-29: after opening «تبدیل» and going back,
    the subtitle button of a video result was gone.
    """

    @staticmethod
    def _callbacks(renderer: AsyncMock) -> list[str]:
        keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
        return [b.callback_data for row in keyboard.rows for b in row]

    async def _run(self, data: str, metadata: dict, artifact: object | None):
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        event = _event(data)
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value=metadata),
            ),
            patch(
                "apps.bots.common.callbacks.convert._ensure_viewer_media_url",
                AsyncMock(return_value=(None, None)),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=artifact),
            ),
            patch(
                "apps.bots.common.context.patch_result_delivery_metadata",
                AsyncMock(),
            ),
        ):
            assert await handle_convert_callback(
                data, event, _ctx(renderer), "fa", "u1"
            )
        return self._callbacks(renderer)

    async def test_menu_of_a_video_lists_subtitles(self) -> None:
        data = await self._run(
            "convert:menu:promptic",
            {"content_type": "promptic", "source_kind": "mp4"},
            None,
        )
        assert "subtitle:menu" in data
        assert data[-1] == "convert:back"

    async def test_menu_of_an_audio_file_does_not(self) -> None:
        data = await self._run(
            "convert:menu:voice", {"content_type": "voice", "source_kind": "ogg"}, None
        )
        assert "subtitle:menu" not in data

    async def test_back_keeps_the_subtitle_button_of_an_uploaded_video(self) -> None:
        data = await self._run(
            "convert:back", {}, _artifact("promptic", source_kind="mp4")
        )
        assert "subtitle:menu" in data

    async def test_back_keeps_audio_and_subtitle_buttons_of_a_social_video(
        self,
    ) -> None:
        data = await self._run(
            "convert:back", {}, _artifact("promptic", source_kind="x_video")
        )
        assert "subtitle:menu" in data
        assert "audio:get" in data

    async def test_back_keeps_chapters_and_key_moments_of_a_voice_transcript(
        self,
    ) -> None:
        data = await self._run(
            "convert:back",
            {},
            _artifact(
                "voice", source_kind=None, origin_content_type="voice", derived=False
            ),
        )
        assert "action:outline" in data
        assert "action:highlights" in data

    async def test_back_keeps_the_listen_button(self) -> None:
        """Owner, 10 Dec: «بشنو» sits beside «تبدیل»; Back must not drop it."""
        artifact = _artifact("promptic", source_kind=None)
        artifact.content = "این خلاصه‌ی جلسه است."
        data = await self._run("convert:back", {}, artifact)
        assert "listen:get" in data

    async def test_back_on_a_summary_does_not_offer_them(self) -> None:
        data = await self._run(
            "convert:back",
            {},
            _artifact(
                "promptic",
                source_kind=None,
                origin_content_type="voice",
                derived=True,
            ),
        )
        assert "action:outline" not in data
        assert "action:highlights" not in data

    async def test_back_on_a_document_adds_neither(self) -> None:
        data = await self._run(
            "convert:back", {}, _artifact("document", source_kind="pdf")
        )
        assert "subtitle:menu" not in data
        assert "audio:get" not in data


def test_delivery_metadata_carries_the_source_kind() -> None:
    from apps.bots.common.context import _delivery_meta_from_artifact

    artifact = SimpleNamespace(
        source_type="promptic",
        media_url=None,
        meta_data={"source_kind": "youtube"},
        original_name=None,
        base_name=None,
    )
    assert _delivery_meta_from_artifact(artifact)["source_kind"] == "youtube"


class TestSubtitleVideoDownloadFailure:
    async def test_a_failed_download_says_the_video_failed_not_the_highlight_clip(
        self,
    ) -> None:
        from apps.bots.common.highlight_clip import HighlightClipError

        renderer = AsyncMock()
        artifact = _artifact("voice", source_kind="mp4", source_task_uid="tr-1")
        verified, looked_up, _ = _patches(artifact)
        made = AsyncMock(return_value={"url": "http://media/v"})
        with (
            verified,
            looked_up,
            patch.object(subtitle_export, "request_subtitle_video", made),
            patch(
                "apps.bots.common.action_requests.claim", AsyncMock(return_value=True)
            ),
            patch("apps.bots.common.action_requests.release", AsyncMock()),
            patch(
                "apps.bots.common.highlight_clip.download_to_file",
                AsyncMock(side_effect=HighlightClipError("messages.clip_failed")),
            ),
        ):
            await handle_subtitle_callback(
                "subv:orig:2", _event("subv:orig:2", message_id=5), _ctx(renderer), "fa"
            )

        shown = renderer.edit_message.await_args.kwargs["text"]
        assert "هایلایت" not in shown and "زیرنویس" in shown
