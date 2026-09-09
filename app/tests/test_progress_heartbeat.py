"""Tests for pre-submit status heartbeats."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.progress_heartbeat import await_with_status_heartbeat


@pytest.mark.asyncio
async def test_heartbeat_edits_status_while_waiting() -> None:
    renderer = AsyncMock()
    edits: list[str] = []

    async def edit_message(_chat_id, _message_id, text_value):
        edits.append(text_value)

    renderer.edit_message = AsyncMock(side_effect=edit_message)

    async def slow_work():
        await asyncio.sleep(0.08)
        return "ok"

    with (
        patch("apps.bots.common.progress_heartbeat.Settings") as settings,
        patch(
            "apps.bots.common.progress_heartbeat.text",
            side_effect=lambda key, **kwargs: f"{key}:{kwargs.get('seconds', '')}",
        ),
    ):
        settings.status_heartbeat_seconds = 0.03
        settings.file_download_timeout_seconds = 2
        result = await await_with_status_heartbeat(
            slow_work,
            renderer=renderer,
            chat_id=1,
            message_id=2,
            locale="fa",
        )

    assert result == "ok"
    assert renderer.edit_message.await_count >= 1
    assert any("receiving_file" in e for e in edits)


@pytest.mark.asyncio
async def test_heartbeat_times_out_and_edits_timeout_message() -> None:
    renderer = AsyncMock()

    async def never_finishes():
        await asyncio.sleep(10)

    with (
        patch("apps.bots.common.progress_heartbeat.Settings") as settings,
        patch(
            "apps.bots.common.progress_heartbeat.text",
            side_effect=lambda key, **kwargs: key,
        ),
    ):
        settings.status_heartbeat_seconds = 0.02
        settings.file_download_timeout_seconds = 0.05
        with pytest.raises(TimeoutError, match="file_receive_timeout"):
            await await_with_status_heartbeat(
                never_finishes,
                renderer=renderer,
                chat_id=1,
                message_id=2,
                locale="fa",
            )

    assert renderer.edit_message.await_count >= 1
    assert (
        renderer.edit_message.await_args.args[2]
        == "messages.receiving_file_timeout"
    )
