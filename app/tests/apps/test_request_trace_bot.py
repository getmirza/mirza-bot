"""The bot's steps reach the event log, and /trace prints a request's file."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import request_events as ev
from apps.bots.common import trace_view
from server.config import Settings
from utils.tracing import new_trace_id, trace_scope


@pytest.fixture(autouse=True)
def events_on(monkeypatch):
    monkeypatch.setattr(Settings, "mirza_events_api_key", "k")
    ev._queue.clear()
    yield
    ev._queue.clear()


def test_emit_queues_under_active_trace_without_content():
    trace = new_trace_id()
    with trace_scope(trace):
        ev.emit(
            "message.in",
            refs=[ev.msg_ref("telegram", "mirzabot", 42, 7), "bad ref with spaces"],
            detail="x" * 400,
        )
    (event,) = ev._queue
    assert event["trace_id"] == trace
    assert event["refs"] == ["msg:mirza://telegram/mirzabot/42/7"]
    assert len(event["detail"]) == 300
    assert event["client"] == "bot"


def test_emit_without_trace_or_key_does_nothing(monkeypatch):
    ev.emit("message.in")
    assert ev._queue == []
    monkeypatch.setattr(Settings, "mirza_events_api_key", None)
    with trace_scope(new_trace_id()):
        ev.emit("message.in")
    assert ev._queue == []


def test_bad_step_is_dropped():
    with trace_scope(new_trace_id()):
        ev.emit("Not a step")
    assert ev._queue == []


async def test_flush_sends_batches_and_drops_after_retries(monkeypatch):
    monkeypatch.setattr(ev.asyncio, "sleep", AsyncMock())
    with trace_scope(new_trace_id()):
        for _ in range(150):
            ev.emit("message.out")
    posted = []

    async def ok(batch):
        posted.append(len(batch))

    monkeypatch.setattr(ev, "_post", ok)
    await ev.flush()
    assert posted == [100, 50]

    with trace_scope(new_trace_id()):
        ev.emit("message.out")
    failing = AsyncMock(side_effect=RuntimeError)
    monkeypatch.setattr(ev, "_post", failing)
    await ev.flush()  # never raises
    assert failing.await_count == ev.MAX_TRIES
    assert ev._queue == []


def test_msg_ref_round_trip():
    ref = ev.msg_ref("bale", "mirzabot", "-100", "9")
    assert ev.parse_msg_ref(ref) == ("bale", "mirzabot", "-100", "9")
    assert ev.parse_msg_ref("task:x") is None


@pytest.mark.parametrize(
    ("text", "handle"),
    [
        ("هنوز نتونستم...\nکد پیگیری: 5ae3419a", "5ae3419a"),
        ("⚠️ خطای تسک AI\nuid: 01a17eb5-6ee4-7328-aee8-30c258f7ad5d",
         "01a17eb5-6ee4-7328-aee8-30c258f7ad5d"),
        ("Reference: ABCDEF12", "ABCDEF12"),
        ("سلام، کمک می‌خوام", None),
    ],
)  # fmt: skip
def test_handle_from_text(text, handle):
    assert trace_view.handle_from_text(text) == handle


def _rows(trace, child):
    return [
        {"trace_id": trace, "ts": "2026-10-29T10:00:00+00:00", "service": "bot",
         "step": "message.in", "status": "info", "detail": "document .srt",
         "refs": ["msg:mirza://telegram/mirzabot/42/7", "chat:telegram:42"]},
        {"trace_id": trace, "ts": "2026-10-29T10:00:01+00:00", "service": "bot",
         "step": "task.submitted.transcribe", "status": "start", "refs": ["task:t1"]},
        {"trace_id": trace, "ts": "2026-10-29T10:00:40+00:00", "service": "ai-toolkit",
         "step": "llm.call", "status": "ok", "model": "m1", "cost": 0.002,
         "duration_ms": 3100},
        {"trace_id": trace, "ts": "2026-10-29T10:00:41+00:00", "service": "ai-toolkit",
         "step": "billing.meter", "status": "ok", "cost": 12.0},
        {"trace_id": trace, "ts": "2026-10-29T10:00:42+00:00", "service": "bot",
         "step": "delivery.done", "status": "ok"},
        {"trace_id": child, "ts": "2026-10-29T10:01:00+00:00", "service": "bot",
         "step": "button.action", "status": "info"},
    ]  # fmt: skip


def test_render_header_and_lines():
    trace, child = new_trace_id(), new_trace_id()
    body = trace_view.render(trace, _rows(trace, child))
    assert trace.replace("-", "")[-8:] in body
    assert "نوع: document .srt" in body
    assert "کاربر: <code>telegram:42</code>" in body
    assert "نتیجه: ✅ نتیجه تحویل شد" in body
    assert "هزینه: 12 سکه" in body and "$0.0020" in body
    assert "مدل: m1×1" in body
    assert "↳ ربات <code>button.action</code>" in body
    assert trace_view.origin_message(_rows(trace, child)) == (
        "telegram", "mirzabot", "42", "7"
    )


def test_render_failed_and_empty():
    trace = new_trace_id()
    rows = [
        {"trace_id": trace, "ts": "2026-10-29T10:00:00+00:00", "service": "bot",
         "step": "task.failed", "status": "fail",
         "detail": "processing_error:completed_without_result"},
    ]  # fmt: skip
    assert "❌ ناموفق (processing_error:completed_without_result)" in trace_view.render(
        trace, rows
    )
    assert "هنوز رویدادی ثبت نشده" in trace_view.render(trace, [])
    assert f"/fail_{trace.replace('-', '')[-8:]}" in trace_view.render(trace, _rows(trace, child))


async def test_uuid_handle_tries_task_first():
    calls = []

    async def fake_get(path, **params):
        calls.append(params["handle"])
        return {"trace_ids": ["t-from-task"] if params["handle"].startswith("task:") else []}

    with patch.object(trace_view, "_get", fake_get):
        uid = "01a17eb5-6ee4-7328-aee8-30c258f7ad5d"
        assert await trace_view.resolve(uid) == ["t-from-task"]
    assert calls == [f"task:{uid}"]


async def test_show_original_only_in_admin_chat():
    renderer = SimpleNamespace(copy_message=AsyncMock(), send_text=AsyncMock())
    ctx = SimpleNamespace(renderer=renderer, bot_name="mirzabot")
    event = SimpleNamespace(
        data="trace:show:t:42:7", platform="telegram", chat_id=555, message_id=1
    )
    with patch("apps.bots.common.support.is_admin_chat", return_value=False):
        assert await trace_view.handle_callback(event, ctx)
    renderer.copy_message.assert_not_awaited()
    with patch("apps.bots.common.support.is_admin_chat", return_value=True):
        assert await trace_view.handle_callback(event, ctx)
    renderer.copy_message.assert_awaited_once_with("42", "7", 555, reply_to=1)


async def test_trace_command_replies_with_file_and_button():
    trace, child = new_trace_id(), new_trace_id()
    renderer = SimpleNamespace(send_inline_text=AsyncMock(), send_text=AsyncMock())
    ctx = SimpleNamespace(renderer=renderer, bot_name="mirzabot")
    event = SimpleNamespace(chat_id=555, message_id=1, reply_to=None)
    with (
        patch.object(trace_view, "resolve", AsyncMock(return_value=[trace])),
        patch.object(trace_view, "events", AsyncMock(return_value=_rows(trace, child))),
    ):
        await trace_view.handle_command(event, ctx, "/trace 5ae3419a")
    body = renderer.send_inline_text.await_args.args[1]
    keyboard = renderer.send_inline_text.await_args.args[2]
    assert "پرونده‌ی درخواست" in body
    assert keyboard.rows[0][0].callback_data == "trace:show:t:42:7"


async def test_trace_command_reports_lookup_failure():
    renderer = SimpleNamespace(send_text=AsyncMock())
    ctx = SimpleNamespace(renderer=renderer, bot_name="mirzabot")
    event = SimpleNamespace(chat_id=555, message_id=1, reply_to=None)
    with patch.object(trace_view, "resolve", AsyncMock(side_effect=TimeoutError)):
        await trace_view.handle_command(event, ctx, "/trace 5ae3419a")
    assert "دفتر رویدادها جواب نداد" in renderer.send_text.await_args.args[1]
