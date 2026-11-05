"""A task lost in the Toolkit is resubmitted; typing never runs for ever."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from apps.ai import task_poller
from apps.bots.common import keyboards as kb
from apps.bots.common import typing_keepalive as tk


def _task(kind="ocr", **meta):
    return {
        "task_uid": "old",
        "task_type": kind,
        "submitted_at": time.time() - 3600,
        "meta_data": {"chat_id": 1, "bot_name": "b", **meta},
    }


def _iso(seconds_ago):
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()


async def test_frozen_task_is_resubmitted_once():
    outcome = SimpleNamespace(new_uid="new")
    with (
        patch("apps.ai.replay.replay_task", AsyncMock(return_value=outcome)) as replay,
        patch("apps.ai.delivery_ledger.mark_replaced", AsyncMock()) as replaced,
        patch.object(task_poller.pending_tasks, "remove", AsyncMock()) as remove,
    ):
        done = await task_poller._resubmit_if_lost(
            _task(), {"task_status": "draft", "updated_at": _iso(2 * 3600)}, time.time()
        )
    assert done
    replay.assert_awaited_once_with("old", "ocr", force=True)
    replaced.assert_awaited_once_with("old", "new")
    remove.assert_awaited_once_with("old")


async def test_running_or_retried_or_provider_tasks_are_left_alone():
    replay = AsyncMock()
    with patch("apps.ai.replay.replay_task", replay):
        fresh = {"task_status": "processing", "updated_at": _iso(60)}
        assert not await task_poller._resubmit_if_lost(_task(), fresh, time.time())
        frozen = {"task_status": "processing", "updated_at": _iso(5 * 3600)}
        assert not await task_poller._resubmit_if_lost(
            _task(retry_of="x"), frozen, time.time()
        )
        assert not await task_poller._resubmit_if_lost(
            _task("transcribe"), frozen, time.time()
        )
        assert not await task_poller._resubmit_if_lost(_task(), {}, time.time())
    replay.assert_not_awaited()


async def test_task_typing_stops_by_itself(monkeypatch):
    tk.reset_for_tests()
    monkeypatch.setattr(tk, "TASK_TYPING_MAX_SECONDS", 0.05)
    renderer = SimpleNamespace(send_typing=AsyncMock())
    monkeypatch.setattr(tk, "get_renderer", lambda _name: renderer)
    await tk.acquire_for_task("t1", {"bot_name": "b", "chat_id": 9})
    assert "t1" in tk._task_keys
    await asyncio.sleep(0.15)
    assert "t1" not in tk._task_keys
    assert not tk._sessions
    tk.reset_for_tests()


async def test_typing_released_for_tasks_no_longer_pending(monkeypatch):
    tk.reset_for_tests()
    renderer = SimpleNamespace(send_typing=AsyncMock())
    monkeypatch.setattr(tk, "get_renderer", lambda _name: renderer)
    await tk.acquire_for_task("gone", {"bot_name": "b", "chat_id": 9})
    await tk.acquire_for_task("live", {"bot_name": "b", "chat_id": 8})
    await tk.release_stale_tasks({"live"})
    assert set(tk._task_keys) == {"live"}
    tk.reset_for_tests()


def test_subtitle_button_on_every_result_keyboard():
    keyboard = kb.md_result_keyboard("video", subtitle_button=True)
    datas = [b.callback_data for row in keyboard.rows for b in row]
    assert "subtitle:menu" in datas


async def test_rich_result_keeps_subtitle_and_audio_buttons():
    from apps.bots.common import delivery

    sent = SimpleNamespace(message_id=5)
    renderer = SimpleNamespace(send_rich_text=AsyncMock(return_value=sent))
    with patch.object(delivery, "_result_keyboard", side_effect=lambda k, *_: k):
        await delivery._deliver_rich(
            renderer,
            chat_id=1, message_id=2, result="# t", content_type="video",
            user_id=None, workspace_id=None, file_name_hint=None,
            include_actions=True, processing_message_id=None, artifact_id=None,
            audio_button=True, subtitle_button=True,
        )  # fmt: skip
    keyboard = renderer.send_rich_text.await_args.kwargs.get("inline_keyboard") or next(
        a for a in renderer.send_rich_text.await_args.args if hasattr(a, "rows")
    )
    datas = [b.callback_data for row in keyboard.rows for b in row]
    assert "subtitle:menu" in datas and "audio:get" in datas
