"""Unit tests for long-voice auto-structure (جزوه) delivery."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.auto_structure import (
    AUTO_STRUCTURE_MIN_SECONDS,
    AUTO_STRUCTURE_VOICE_MIN_SECONDS,
    AUTO_STRUCTURE_YOUTUBE_MIN_SECONDS,
    audio_duration_seconds,
    should_auto_structure_voice,
    structured_notes_text,
)
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.events import FileRef, MessageEvent, Sender
from server.config import Settings


@pytest.fixture(autouse=True)
def _auto_structure_on():
    """Enable the feature for these tests independently of deployment settings."""
    with patch.object(Settings, "auto_structure_enabled", True):
        yield


class TestDisabledByDefault:
    @pytest.mark.parametrize("content_type", ["voice", "audio", "video", "youtube"])
    def test_nothing_is_structured_when_off(self, content_type: str) -> None:
        with patch.object(Settings, "auto_structure_enabled", False):
            assert not should_auto_structure_voice(
                content_type=content_type,
                duration_seconds=7200,
                user_prompt="",
                structured_notes="notes from toolkit",
            )


class TestAutoStructureHelpers:
    def test_duration_prefers_provider_usage(self) -> None:
        seconds = audio_duration_seconds(
            provider_meta={"usage": {"audio_duration_seconds": 412}},
            meta={"audio_duration_seconds": 10},
        )
        assert seconds == pytest.approx(412)

    def test_duration_falls_back_to_task_meta(self) -> None:
        seconds = audio_duration_seconds(
            provider_meta={},
            meta={"audio_duration_seconds": 301},
        )
        assert seconds == pytest.approx(301)

    def test_structured_notes_requires_nonempty_string(self) -> None:
        assert structured_notes_text({"structured_notes": "  "}) == ""
        assert structured_notes_text({"structured_notes": "## جزوه"}) == "## جزوه"

    def test_should_auto_structure_long_voice(self) -> None:
        assert AUTO_STRUCTURE_MIN_SECONDS == AUTO_STRUCTURE_VOICE_MIN_SECONDS == 600
        assert (
            should_auto_structure_voice(
                content_type="voice",
                duration_seconds=AUTO_STRUCTURE_VOICE_MIN_SECONDS + 1,
                user_prompt="",
            )
            is True
        )

    def test_should_not_auto_structure_short_or_captioned(self) -> None:
        assert (
            should_auto_structure_voice(
                content_type="voice",
                duration_seconds=AUTO_STRUCTURE_VOICE_MIN_SECONDS - 1,
                user_prompt="",
            )
            is False
        )
        assert (
            should_auto_structure_voice(
                content_type="voice",
                duration_seconds=700,
                user_prompt="خلاصه کن",
            )
            is False
        )
        assert (
            should_auto_structure_voice(
                content_type="document",
                duration_seconds=700,
                user_prompt="",
            )
            is False
        )

    def test_should_auto_structure_long_youtube(self) -> None:
        assert AUTO_STRUCTURE_YOUTUBE_MIN_SECONDS == 600
        assert (
            should_auto_structure_voice(
                content_type="youtube",
                duration_seconds=AUTO_STRUCTURE_YOUTUBE_MIN_SECONDS + 1,
                user_prompt="",
            )
            is True
        )
        assert (
            should_auto_structure_voice(
                content_type="youtube",
                duration_seconds=AUTO_STRUCTURE_YOUTUBE_MIN_SECONDS - 1,
                user_prompt="",
            )
            is False
        )
        assert (
            should_auto_structure_voice(
                content_type="youtube",
                duration_seconds=400,
                user_prompt="خلاصه کن",
            )
            is False
        )

    def test_unknown_duration_does_not_trigger_auto_structure(self) -> None:
        assert (
            should_auto_structure_voice(
                content_type="voice",
                duration_seconds=0,
                user_prompt="",
                structured_notes="## جزوه",
            )
            is False
        )


@pytest.mark.asyncio
async def test_deliver_long_voice_uses_toolkit_structured_notes() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.actions import action_file_name_hint
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-voice-notes", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-voice-notes",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
        "file_name_hint": "lecture.ogg",
        "reply_to_message_id": 1,
    }
    payload = TaskWebhookPayload(
        uid="voice-long-1",
        task_status="completed",
        result="raw transcript text",
        provider_meta={
            "structured_notes": "## Notes\npoint one",
            "usage": {"audio_duration_seconds": 700},
        },
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=9)),
        ) as md_result,
        patch(
            "apps.bots.common.actions.run_promptic_action",
            AsyncMock(),
        ) as promptic,
    ):
        await _deliver_result_inner(payload, "voice")

    promptic.assert_not_awaited()
    md_result.assert_awaited_once()
    sent = md_result.await_args.kwargs
    assert sent["result"] == "## Notes\npoint one"
    assert sent["file_name_hint"] == action_file_name_hint(
        "structure", "lecture.ogg", "fa"
    )


@pytest.mark.asyncio
async def test_deliver_long_voice_chains_structure_when_notes_missing() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-voice-chain", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-voice-chain",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
        "file_name_hint": "lecture.ogg",
        "audio_duration_seconds": 720,
        "reply_to_message_id": 1,
        "workspace_id": "ws-1",
    }
    payload = TaskWebhookPayload(
        uid="voice-long-2",
        task_status="completed",
        result="raw transcript text",
        provider_meta={"usage": {"audio_duration_seconds": 720}},
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=9)),
        ) as md_result,
        patch(
            "apps.bots.common.actions.run_promptic_action",
            AsyncMock(return_value={"uid": "pr-9"}),
        ) as promptic,
    ):
        await _deliver_result_inner(payload, "voice")

    promptic.assert_awaited_once()
    assert promptic.await_args.kwargs["prompt_name"] == "structure"
    assert promptic.await_args.kwargs["content"] == "raw transcript text"
    assert promptic.await_args.kwargs["meta_data"]["chat_id"] == 1
    assert promptic.await_args.kwargs["meta_data"]["message_id"] == 2
    assert promptic.await_args.kwargs["meta_data"]["action_name"] == "structure"
    md_result.assert_not_awaited()
    remove.assert_awaited_once_with("voice-long-2")


@pytest.mark.asyncio
async def test_deliver_short_voice_sends_transcript() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-voice-short", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-voice-short",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
        "file_name_hint": "clip.ogg",
        "reply_to_message_id": 1,
    }
    payload = TaskWebhookPayload(
        uid="voice-short-1",
        task_status="completed",
        result="short transcript",
        provider_meta={"usage": {"audio_duration_seconds": 40}},
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=9)),
        ) as md_result,
        patch(
            "apps.bots.common.actions.run_promptic_action",
            AsyncMock(),
        ) as promptic,
    ):
        await _deliver_result_inner(payload, "voice")

    promptic.assert_not_awaited()
    assert md_result.await_args.kwargs["result"] == "short transcript"


@pytest.mark.asyncio
async def test_deliver_long_voice_caption_prompt_skips_auto_structure() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-voice-caption", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-voice-caption",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
        "user_prompt": "فقط لیست کارها را بده",
        "file_name_hint": "lecture.ogg",
        "reply_to_message_id": 1,
    }
    payload = TaskWebhookPayload(
        uid="voice-caption-1",
        task_status="completed",
        result="raw transcript",
        provider_meta={"usage": {"audio_duration_seconds": 700}},
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes._apply_user_prompt",
            AsyncMock(return_value="لیست کارها"),
        ) as apply_prompt,
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=9)),
        ) as md_result,
        patch(
            "apps.bots.common.actions.run_promptic_action",
            AsyncMock(),
        ) as promptic,
    ):
        await _deliver_result_inner(payload, "voice")

    apply_prompt.assert_awaited_once()
    promptic.assert_not_awaited()
    assert md_result.await_args.kwargs["result"] == "لیست کارها"


def test_toolkit_task_meta_copies_file_duration() -> None:
    from apps.bots.common import media_flow

    event = MessageEvent(
        chat_id=1,
        message_id=2,
        sender=Sender(id=3),
        file=FileRef(
            file_id="v1",
            file_name="voice.ogg",
            metadata={"audio_duration_seconds": 333},
        ),
    )
    meta = media_flow.toolkit_task_meta(
        event=event,
        bot_name="bot",
        response_message_id=2,
        content_type="voice",
        user_id="u1",
    )
    assert meta["audio_duration_seconds"] == pytest.approx(333)
