"""Long audio/video returns notes while preserving the original transcript."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from apps.ai import delivery_ledger, pending_tasks
from apps.ai.routes import (
    TaskWebhookPayload,
    _deliver_result,
    _transform_completed_result,
)
from apps.bots.common.auto_structure import should_auto_structure_voice
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.renderer_registry import register_renderer
from server.config import Settings


@pytest.mark.parametrize("seconds", [float("inf"), float("nan"), -1, True])
def test_invalid_duration_does_not_trigger_notes(seconds):
    with patch.object(Settings, "auto_structure_enabled", True):
        assert not should_auto_structure_voice(
            content_type="voice", duration_seconds=seconds, user_prompt=""
        )


@pytest.mark.parametrize("reject", [True, False])
async def test_submission_failure_keeps_raw_content_and_original_name(reject):
    meta = {"file_name_hint": "recording.ogg", "audio_duration_seconds": 601}
    renderer = AsyncMock()
    submit = (
        AsyncMock(side_effect=TimeoutError) if reject else AsyncMock(return_value={})
    )
    with (
        patch.object(Settings, "auto_structure_enabled", True),
        patch("apps.bots.common.actions.run_promptic_action", submit),
    ):
        result = await _transform_completed_result(
            payload=TaskWebhookPayload(uid="submission-test", task_status="completed"),
            content_type="voice",
            meta=meta,
            result="original",
            user_prompt="",
            locale="fa",
            renderer=renderer,
            chat_id=1,
            user_id=str(uuid4()),
        )
    assert result == ("original", "original")
    assert meta["file_name_hint"] == "recording.ogg"
    assert meta["auto_structured"] is False
    renderer.send_text.assert_awaited_once()


@pytest.mark.parametrize("kind", ["voice", "audio", "video"])
@pytest.mark.parametrize(
    "seconds,expected", [(299, False), (300, False), (300.1, True)]
)
def test_only_voice_over_five_minutes_is_structured(kind, seconds, expected):
    with patch.object(Settings, "auto_structure_enabled", True):
        assert (
            should_auto_structure_voice(
                content_type=kind, duration_seconds=seconds, user_prompt=""
            )
            is expected
        )


@pytest.mark.parametrize(
    "seconds,expected", [(599, False), (600, False), (600.1, True)]
)
def test_only_youtube_over_ten_minutes_is_structured(seconds, expected):
    kind = "youtube"
    with patch.object(Settings, "auto_structure_enabled", True):
        assert (
            should_auto_structure_voice(
                content_type=kind, duration_seconds=seconds, user_prompt=""
            )
            is expected
        )


async def test_provider_notes_do_not_replace_original_artifact_content():
    payload = TaskWebhookPayload(
        uid="notes",
        task_status="completed",
        result="raw",
        provider_meta={
            "structured_notes": "notes",
            "usage": {"audio_duration_seconds": 601},
        },
    )
    with patch.object(Settings, "auto_structure_enabled", True):
        result = await _transform_completed_result(
            payload=payload,
            content_type="voice",
            meta={},
            result="raw",
            user_prompt="",
            locale="fa",
            renderer=AsyncMock(),
            chat_id=1,
            user_id="owner",
        )
    assert result == ("notes", "raw")


async def test_async_notes_chain_preserves_transcript_and_does_not_escalate_parent():
    user = str(uuid4())
    parent = "voice-" + user
    child = "notes-" + user
    name = "bot-" + user
    renderer = AsyncMock()
    register_renderer(name, renderer)
    meta = {
        "chat_id": 1,
        "message_id": 2,
        "reply_to_message_id": 1,
        "bot_name": name,
        "user_id": user,
        "workspace_id": user,
        "locale": "fa",
        "audio_duration_seconds": 601,
    }
    await pending_tasks.add(parent, "transcribe", user, meta)

    async def submit(**kwargs):
        await pending_tasks.add(child, "promptic", user, kwargs["meta_data"])
        return {"uid": child}

    with (
        patch.object(Settings, "auto_structure_enabled", True),
        patch("apps.bots.common.actions.run_promptic_action", side_effect=submit),
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=9)),
        ) as send,
        patch("apps.ai.insights.emit_job_event", AsyncMock()),
    ):
        await _deliver_result(
            TaskWebhookPayload(
                uid=parent, task_status="completed", result="original transcript"
            ),
            "voice",
        )
        row = await delivery_ledger.get(parent)
        assert row["delivery_state"] == "chained"
        send.assert_not_awaited()
        await _deliver_result(
            TaskWebhookPayload(
                uid=child, task_status="completed", result="structured notes"
            ),
            "promptic",
        )
    # The bot puts the action's title line first (owner request, 2026-11-22).
    assert send.await_args.kwargs["result"].endswith("structured notes")
    assert send.await_args.kwargs["result"].startswith("# ")
    from apps.bots.common.context import get_artifact_by_platform_message

    artifact = await get_artifact_by_platform_message(
        "telegram", "1", "9", user_id=user, workspace_id=user
    )
    assert artifact and artifact.content == "original transcript"


async def test_failed_notes_delivers_original_instead_of_generic_error():
    from apps.bots.common.models import Artifact

    user = str(uuid4())
    child = "notes-failed-" + user
    name = "bot-" + user
    renderer = AsyncMock()
    register_renderer(name, renderer)
    raw = Artifact(user_id=user, workspace_id=user, content="full original")
    await raw.save()
    meta = {
        "chat_id": 1,
        "message_id": 2,
        "reply_to_message_id": 1,
        "bot_name": name,
        "user_id": user,
        "workspace_id": user,
        "locale": "fa",
        "auto_structure_source_uid": "parent",
        "raw_transcript_artifact_id": str(raw.id),
    }
    await pending_tasks.add(child, "promptic", user, meta)
    with (
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=9)),
        ) as send,
        patch("apps.ai.recovery.recover_failed_task", AsyncMock()) as retry,
        patch("apps.ai.insights.emit_job_event", AsyncMock()),
    ):
        await _deliver_result(
            TaskWebhookPayload(
                uid=child, task_status="error", task_report="provider_unavailable"
            ),
            "promptic",
        )
    assert send.await_args.kwargs["result"] == "full original"
    retry.assert_not_awaited()
    row = await delivery_ledger.get(child)
    assert row["delivery_state"] == "delivered"
    assert row["meta_data"]["auto_structure_failed"] is True
