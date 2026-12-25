"""A user short of coins may have the first pages, once, and only their own."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import first_pages
from apps.bots.common.events import CallbackEvent, Sender

META = {
    "file_name_hint": "جزوه.PDF",
    "chat_id": "1",
    "bot_name": "t",
    "message_id": 5,
    "client_ref": "telegram:t:1:5",
}
REPORT = "insufficient_quota:35.9:273.6"


def test_the_button_offers_exactly_the_pages_the_coins_cover() -> None:
    board = first_pages.keyboard(REPORT, "task-1", META, "fa")
    assert board.rows[0][0].callback_data == "part:task-1:29"
    assert "29" in board.rows[0][0].label
    assert board.rows[1][0].callback_data == "menu:purchase"


@pytest.mark.parametrize(
    ("report", "meta"),
    [
        ("insufficient_quota:5.9:228", META),
        ("insufficient_quota:300:273.6", META),
        (REPORT, {**META, "file_name_hint": "voice.ogg"}),
        (REPORT, {**META, "first_pages_of": "task-0"}),
        ("processing_error", META),
    ],
)
def test_no_offer_when_it_cannot_help(report: str, meta: dict) -> None:
    assert first_pages.keyboard(report, "task-1", meta, "fa") is None


async def _tap(owner: str) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    renderer = AsyncMock()
    renderer.send_text = AsyncMock(return_value=SimpleNamespace(id=77))
    ctx = SimpleNamespace(renderer=renderer)
    event = CallbackEvent(
        platform="telegram", chat_id=1, message_id=5, data="part:task-1:35",
        sender=Sender(id=9), metadata={},
    )  # fmt: skip
    task = {"user_id": "u1", "file_url": "https://x/a.pdf", "meta_data": dict(META)}
    submit = AsyncMock(return_value="task-2")
    pending = AsyncMock()
    with (
        patch.object(
            first_pages, "require_verified_callback",
            AsyncMock(return_value=("u1", None)),
        ),
        patch.object(
            first_pages.delivery_ledger, "get",
            AsyncMock(return_value={"user_id": owner}),
        ),
        patch.object(first_pages, "get_redis", lambda: None),
        patch("apps.ai.replay.fetch_task", AsyncMock(return_value=("ocr", task))),
        patch("apps.bots.common.media_flow.submit_ocr_url", submit),
        patch("apps.ai.pending_tasks.add", pending),
    ):  # fmt: skip
        assert await first_pages.handle_callback(event, ctx, "fa") is True
    return submit, pending, renderer


@pytest.mark.asyncio
async def test_a_tap_submits_only_those_pages_under_a_new_status_message() -> None:
    submit, pending, _ = await _tap("u1")
    assert submit.await_args.kwargs["max_pages"] == 35
    meta = submit.await_args.args[2]
    assert meta["message_id"] == 77 and meta["first_pages_of"] == "task-1"
    assert "retry_of" not in meta and "client_ref" not in meta
    assert pending.await_args.kwargs["task_uid"] == "task-2"


@pytest.mark.asyncio
async def test_someone_elses_file_is_never_started() -> None:
    submit, _, _ = await _tap("u2")
    submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeating_a_partial_run_keeps_its_page_limit() -> None:
    from apps.ai import replay

    submit = AsyncMock(return_value="task-3")
    task = {"user_id": "u1", "file_url": "https://x/a.pdf", "max_pages": 35}
    with patch("apps.bots.common.media_flow.submit_ocr_url", submit):
        await replay._submit("ocr", task, {})
    assert submit.await_args.kwargs["max_pages"] == 35


def test_the_cost_is_said_before_the_tap() -> None:
    assert "29" in first_pages.note(REPORT, META, "fa")
    assert first_pages.note("processing_error", META, "fa") == ""
