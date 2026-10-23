"""The upfront duration/cost estimate must survive every later status edit."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import task_poller
from apps.bots.common.events import FileRef, MessageEvent, Sender
from apps.bots.common.media_flow import toolkit_task_meta
from apps.bots.common.pricing import processing_estimate_line, with_estimate
from apps.bots.common.progress_heartbeat import await_with_status_heartbeat

LINE = "⏱ مدت فایل: ۱۸ دقیقه | 💳 برآورد هزینه: ۲۲ سکه"


def test_with_estimate_appends_line_under_the_status() -> None:
    assert with_estimate("در حال انجام...", LINE) == f"در حال انجام...\n{LINE}"


@pytest.mark.parametrize("line", [None, "", "   ", 5])
def test_with_estimate_ignores_missing_or_blank_line(line: object) -> None:
    assert with_estimate("در حال انجام...", line) == "در حال انجام..."


def _event(file: FileRef | None) -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=1,
        message_id=7,
        content_type="voice",
        sender=Sender(id="tg1", first_name="Ali"),
        file=file,
    )


def test_task_meta_carries_the_estimate_for_audio_with_duration() -> None:
    ref = FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 18 * 60})
    meta = toolkit_task_meta(
        event=_event(ref), bot_name="b", response_message_id=9,
        content_type="voice", user_id="u1",
    )
    assert meta["estimate_line"] == processing_estimate_line(ref, "fa") == LINE


def test_task_meta_preserves_the_original_approximate_eta() -> None:
    ref = FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 60})
    meta = toolkit_task_meta(
        event=_event(ref), bot_name="b", response_message_id=9,
        content_type="voice", user_id="u1", eta_line="ETA: about 1 min",
    )
    assert meta["eta_line"] == "ETA: about 1 min"


@pytest.mark.asyncio
async def test_unknown_audio_duration_has_no_time_eta() -> None:
    from apps.bots.common.pricing import processing_eta_line

    ref = FileRef("f", "unknown.ogg")
    with patch("apps.ai.clients.TranscribeClient.estimate_seconds", AsyncMock()) as estimate:
        assert await processing_eta_line(ref, "en") is None
    estimate.assert_not_awaited()


def test_task_meta_has_no_estimate_key_without_a_duration() -> None:
    meta = toolkit_task_meta(
        event=_event(FileRef("f", "a.pdf")), bot_name="b", response_message_id=9,
        content_type="document", user_id="u1",
    )
    assert "estimate_line" not in meta
    meta = toolkit_task_meta(
        event=_event(None), bot_name="b", response_message_id=9,
        content_type="text", user_id="u1",
    )
    assert "estimate_line" not in meta


@pytest.mark.asyncio
async def test_poller_progress_keeps_the_estimate() -> None:
    renderer = AsyncMock()
    task = {
        "task_uid": "t",
        "submitted_at": time.time() - 200,
        "meta_data": {
            "chat_id": 1, "message_id": 2, "bot_name": "b", "locale": "fa",
            "estimate_line": LINE,
            "eta_line": "⏳ زمان تقریبی: حدود ۲ دقیقه",
        },
    }
    with (
        patch("apps.bots.common.renderer_registry.get_renderer", return_value=renderer),
        patch("apps.ai.pending_tasks.mark_progress_notified", AsyncMock()),
    ):
        await task_poller._notify_progress(task, time.time())
    edited = renderer.edit_message.await_args.args[2]
    assert edited.endswith(f"\n{LINE}\n⏳ زمان تقریبی: حدود ۲ دقیقه")
    assert "دقیقه گذشته" in edited


@pytest.mark.asyncio
async def test_poller_progress_without_estimate_is_unchanged() -> None:
    renderer = AsyncMock()
    task = {
        "task_uid": "t",
        "submitted_at": time.time() - 200,
        "meta_data": {"chat_id": 1, "message_id": 2, "bot_name": "b", "locale": "fa"},
    }
    with (
        patch("apps.bots.common.renderer_registry.get_renderer", return_value=renderer),
        patch("apps.ai.pending_tasks.mark_progress_notified", AsyncMock()),
    ):
        await task_poller._notify_progress(task, time.time())
    assert "⏱" not in renderer.edit_message.await_args.args[2]


@pytest.mark.asyncio
async def test_download_heartbeat_keeps_the_estimate_line() -> None:
    renderer = AsyncMock()

    async def slow_work():
        await asyncio.sleep(0.08)
        return "ok"

    with patch("apps.bots.common.progress_heartbeat.Settings") as settings:
        settings.status_heartbeat_seconds = 0.03
        settings.file_download_timeout_seconds = 2
        await await_with_status_heartbeat(
            slow_work, renderer=renderer, chat_id=1, message_id=2,
            locale="fa", keep_line=LINE,
        )
    edits = [c.args[2] for c in renderer.edit_message.await_args_list]
    assert edits and all(e.endswith(f"\n{LINE}") for e in edits)


@pytest.mark.asyncio
async def test_webhook_progress_keeps_the_estimate() -> None:
    from apps.ai import routes
    from apps.ai.schemas import TaskWebhookPayload

    renderer = AsyncMock()
    payload = TaskWebhookPayload(uid="t", task_status="processing", task_progress=40)
    meta = {
        "chat_id": 1, "message_id": 2, "bot_name": "b", "locale": "fa",
        "estimate_line": LINE,
    }
    with (
        patch.object(routes, "_resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch.object(routes, "get_renderer", return_value=renderer),
        patch("apps.ai.pending_tasks.touch", AsyncMock()),
    ):
        await routes._notify_task_progress(payload)
    edited = renderer.edit_message.await_args.args[2]
    assert "40" in edited and edited.endswith(f"\n{LINE}")
