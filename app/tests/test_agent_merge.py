"""Joining several files or results into one, in the order the user taps."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from pypdf import PdfReader, PdfWriter

from apps.bots.agent import callbacks, config, merge, planner, runner
from apps.bots.common import context, models
from apps.bots.common.events import CallbackEvent, MessageEvent, Sender


@pytest.fixture(autouse=True)
def trial_user():
    with patch.object(config, "enabled_users", lambda: frozenset({"u1"})):
        yield


@pytest_asyncio.fixture(autouse=True)
async def clean(db: None):
    for model in (
        models.Message, models.Artifact, models.AgentPending,
        models.AgentCommand, models.MessageLog,
    ):  # fmt: skip
        await model.get_pymongo_collection().delete_many({})
    yield


def _pdf(width: int, password: str | None = None) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    if password:
        writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


async def _upload(
    file_id: str, name: str, minutes_ago: float = 0, bot: str = "bot"
) -> None:
    row = models.MessageLog(
        direction="inbound", platform="telegram", chat_id="5", bot_name=bot,
        content_type="document", file_id=file_id, file_name=name,
    )  # fmt: skip
    row.created_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    await row.insert()


def _ctx(files: dict[str, bytes]) -> SimpleNamespace:
    renderer = AsyncMock()

    async def download(event: CallbackEvent) -> tuple[bytes, str] | None:
        data = files.get(event.file.file_id)
        return (data, event.file.file_name) if data else None

    renderer.download_attached_file.side_effect = download
    renderer.send_document.return_value = SimpleNamespace(message_id=90)
    return SimpleNamespace(renderer=renderer, bot_name="bot")


def _turn(chat_type: str = "private") -> runner.Turn:
    event = MessageEvent(
        platform="telegram", chat_id=5, message_id=7, chat_type=chat_type,
        sender=Sender(id=5),
    )  # fmt: skip
    return runner.Turn(
        platform="telegram", chat_id=5, reply_to=7, sender=event.sender,
        metadata={}, usso_uid="u1", bot_user=None, locale="fa",
        workspace_id=None, platform_user_id="5", event=event,
    )  # fmt: skip


async def _tap(data: str, ctx: SimpleNamespace) -> None:
    event = CallbackEvent(platform="telegram", chat_id=5, message_id=8, data=data)
    verified = AsyncMock(return_value=("u1", SimpleNamespace()))
    with patch.object(callbacks, "require_verified_callback", verified):
        assert await callbacks.handle_agent_callback(data, event, ctx, "fa")


def _buttons(ctx: SimpleNamespace) -> list[str]:
    keyboard = ctx.renderer.send_inline_text.await_args.args[2]
    return [button.label for row in keyboard.rows for button in row]


def _said(ctx: SimpleNamespace) -> str:
    return " ".join(str(c.args[1]) for c in ctx.renderer.send_text.await_args_list)


@pytest.mark.parametrize(
    "sentence",
    [
        "ادغام",
        "این دوتا جزوه رو باهم ادغام کن\nجزوه نبوت رو به انتهای اون اضافه کن",
        "یکی‌شون کن",
        "همه رو تو یه فایل بذار",
    ],
)
def test_a_merge_request_reaches_the_planner(sentence: str) -> None:
    assert planner.may_apply_without_target(sentence)


async def test_pdfs_are_listed_and_the_batch_is_preselected() -> None:
    await _upload("old", "قدیمی.pdf", minutes_ago=300)
    await _upload("a", "نبوت.pdf", minutes_ago=2)
    await _upload("b", "اندیشه.pdf", minutes_ago=1)
    await _upload("c", "عکس.png")
    ctx = _ctx({})

    await merge.ask(_turn(), ctx)

    assert _buttons(ctx)[:3] == ["▫️ قدیمی", "① نبوت", "② اندیشه"]


async def test_the_files_are_joined_in_the_tapped_order() -> None:
    await _upload("a", "نبوت.pdf", minutes_ago=2)
    await _upload("b", "اندیشه.pdf", minutes_ago=1)
    ctx = _ctx({"a": _pdf(100), "b": _pdf(200)})
    await merge.ask(_turn(), ctx)
    pending = await models.AgentPending.find_one({"kind": "merge"})

    # Take the first one out and add it again: it now comes last.
    await _tap(f"agt:mrg:{pending.uid}:0", ctx)
    await _tap(f"agt:mrg:{pending.uid}:0", ctx)
    await _tap(f"agt:mgo:{pending.uid}", ctx)

    data = ctx.renderer.send_document.await_args.args[1]
    assert [int(p.mediabox.width) for p in PdfReader(io.BytesIO(data)).pages] == [
        200,
        100,
    ]
    # A second tap on «یکی کن» runs nothing.
    await _tap(f"agt:mgo:{pending.uid}", ctx)
    assert ctx.renderer.send_document.await_count == 1


async def test_one_selected_item_keeps_the_question_open() -> None:
    await _upload("a", "x.pdf", minutes_ago=2)
    await _upload("b", "y.pdf", minutes_ago=1)
    ctx = _ctx({})
    await merge.ask(_turn(), ctx)
    pending = await models.AgentPending.find_one({"kind": "merge"})

    await _tap(f"agt:mrg:{pending.uid}:1", ctx)
    await _tap(f"agt:mgo:{pending.uid}", ctx)

    assert "دست‌کم دو تا" in _said(ctx)
    assert (await models.AgentPending.find_one({"kind": "merge"})).state == "open"


async def test_cancel_runs_nothing() -> None:
    await _upload("a", "x.pdf")
    await _upload("b", "y.pdf")
    ctx = _ctx({})
    await merge.ask(_turn(), ctx)
    pending = await models.AgentPending.find_one({"kind": "merge"})

    await _tap(f"agt:mno:{pending.uid}", ctx)

    ctx.renderer.download_attached_file.assert_not_awaited()


@pytest.mark.parametrize(
    ("second", "words"),
    [(_pdf(200, password="secret"), "باز نشد"), (b"", "نتوانستم بگیرم")],
)
async def test_a_file_that_cannot_be_used_is_told(second: bytes, words: str) -> None:
    await _upload("a", "x.pdf", minutes_ago=2)
    await _upload("b", "y.pdf", minutes_ago=1)
    ctx = _ctx({"a": _pdf(100), "b": second})
    await merge.ask(_turn(), ctx)
    pending = await models.AgentPending.find_one({"kind": "merge"})

    await _tap(f"agt:mgo:{pending.uid}", ctx)

    assert words in _said(ctx)
    ctx.renderer.send_document.assert_not_awaited()


async def test_without_two_files_or_results_the_user_is_told_what_to_send() -> None:
    await _upload("a", "x.pdf")
    ctx = _ctx({})

    await merge.ask(_turn(), ctx)

    assert "دست‌کم دو فایل" in _said(ctx)
    ctx.renderer.send_inline_text.assert_not_awaited()


async def test_a_group_never_sees_one_persons_files() -> None:
    await _upload("a", "x.pdf")
    await _upload("b", "y.pdf")
    ctx = _ctx({})

    await merge.ask(_turn(chat_type="group"), ctx)

    ctx.renderer.send_inline_text.assert_not_awaited()


async def test_results_are_joined_into_one_result_without_two_pdfs() -> None:
    for message_id, content in (("11", "جزوه‌ی اول"), ("12", "جزوه‌ی دوم")):
        await context.store_artifact_message(
            platform="telegram", platform_chat_id="5",
            platform_message_id=message_id, reply_to_platform_message_id="1",
            user_id="u1", workspace_id=None, source_type="voice",
            artifact_content=content,
        )  # fmt: skip
    ctx = _ctx({})
    await merge.ask(_turn(), ctx)
    pending = await models.AgentPending.find_one({"kind": "merge"})
    delivered = AsyncMock(return_value=SimpleNamespace(message_id=30))

    with patch.object(merge, "deliver_md_result", delivered):
        await _tap(f"agt:mgo:{pending.uid}", ctx)

    combined = delivered.await_args.kwargs["result"]
    assert combined == "جزوه‌ی اول\n\n---\n\nجزوه‌ی دوم"


async def test_a_resent_file_counts_once_and_another_bots_files_never() -> None:
    await _upload("a1", "x.pdf", minutes_ago=9)
    await _upload("a2", "x.pdf", minutes_ago=5)
    await _upload("s1", "scan.pdf", minutes_ago=2)
    await _upload("s2", "scan.pdf", minutes_ago=2)
    await _upload("other", "z.pdf", bot="another")
    ctx = _ctx({})

    await merge.ask(_turn(), ctx)

    pending = await models.AgentPending.find_one({"kind": "merge"})
    assert [item["ref"] for item in pending.options] == ["a2", "s1", "s2"]


async def test_a_failed_download_asks_to_send_the_file_again() -> None:
    await _upload("a", "x.pdf", minutes_ago=2)
    await _upload("b", "y.pdf", minutes_ago=1)
    ctx = _ctx({})
    ctx.renderer.download_attached_file.side_effect = TimeoutError()
    await merge.ask(_turn(), ctx)
    pending = await models.AgentPending.find_one({"kind": "merge"})

    await _tap(f"agt:mgo:{pending.uid}", ctx)

    assert "دوباره بفرست" in _said(ctx)
