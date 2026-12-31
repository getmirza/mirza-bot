"""A user without credit reads that first, never "I am working on it" (2026-12-31)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import files
from apps.bots.common.events import FileRef, MessageEvent, Sender
from apps.bots.common.handlers import messages
from apps.bots.common.media_flow import toolkit_task_meta


def _video(seconds: float | None = 99) -> MessageEvent:
    meta = {} if seconds is None else {"audio_duration_seconds": seconds}
    return MessageEvent(
        platform="telegram", chat_id=1, message_id=7, content_type="video",
        sender=Sender(id="tg1", first_name="Ali"),
        file=FileRef("f", "a.mp4", metadata=meta),
    )


async def _first_message(
    event: MessageEvent, quota: object, engine: str = "standard"
) -> str:
    ctx = SimpleNamespace(
        renderer=SimpleNamespace(
            send_text=AsyncMock(return_value=SimpleNamespace(message_id=8))
        )
    )
    get_quota = AsyncMock(side_effect=quota if isinstance(quota, Exception) else [quota])
    with (
        patch("utils.clients.finance.SaasClient.get_quota", get_quota),
        patch("apps.bots.common.settings.get_stt_engine", AsyncMock(return_value=engine)),
        patch("apps.ai.clients.TranscribeClient.estimate_seconds", AsyncMock(return_value=60)),
    ):
        await messages._acknowledge_file(
            event, ctx, "fa", "mp4", user_id="u1", workspace_id=None
        )
    return ctx.renderer.send_text.await_args.args[1]


@pytest.mark.asyncio
async def test_short_credit_is_the_first_message_without_a_promise() -> None:
    event = _video()
    body = await _first_message(event, {"available": 0.5})
    assert body.startswith("اعتبارت برای این فایل کافی نیست")
    assert "۲ سکه" in body and "۰.۵ سکه" in body
    assert "دارم" not in body and "زمان تقریبی" not in body
    meta = toolkit_task_meta(
        event=event, bot_name="b", response_message_id=8, content_type="video", user_id="u1"
    )
    assert "estimate_line" not in meta  # the free model has no price


@pytest.mark.asyncio
async def test_a_slow_download_does_not_turn_it_into_a_promise() -> None:
    event = _video()
    first = await _first_message(event, {"available": 0.5})

    async def slow(_: MessageEvent) -> tuple[bytes, str]:
        await asyncio.sleep(0.05)
        return b"x", "a.mp4"

    edit = AsyncMock()
    ctx = SimpleNamespace(
        renderer=SimpleNamespace(download_attached_file=slow, edit_message=edit)
    )
    with patch(
        "apps.bots.common.progress_heartbeat.Settings.status_heartbeat_seconds", 0.01
    ):
        await files._download_attached(
            event=event, ctx=ctx, locale="fa", status_message_id=8
        )
    assert edit.await_count
    for call in edit.await_args_list:
        assert first in call.args[2]
        assert "دارم" not in call.args[2] and "هزینه" not in call.args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seconds", "quota", "engine"),
    [
        (99, {"available": 1.98}, "standard"),  # exactly enough
        (99, {"available": 0.5}, "economy"),  # a tenth of the price
        (99, RuntimeError("saas down"), "standard"),  # unknown: never claim it
        (99, {}, "standard"),
        (None, {"available": 0}, "standard"),  # unknown length
    ],
)
async def test_otherwise_the_usual_receipt(
    seconds: float | None, quota: object, engine: str
) -> None:
    event = _video(seconds)
    body = await _first_message(event, quota, engine)
    assert body.startswith("دارم فایلت رو دریافت می‌کنم")
    assert "credit_short" not in event.metadata
