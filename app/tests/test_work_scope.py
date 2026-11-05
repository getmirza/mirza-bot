"""One trace ID and one Sentry scope per update, callback, webhook and job."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sentry_sdk

from apps.bots.common.events import MessageEvent, Sender
from apps.bots.telegram import gateway as gateway_module
from apps.bots.telegram.gateway import KurigramGateway, callback_action
from utils.tracing import get_trace_id, trace_scope
from utils.work_scope import (
    current_unit,
    detach,
    ensure_work_scope,
    unit_of_work,
    work_scope,
)

STALE = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"
STORED = "01a15e8a-d92d-76f2-b1fa-1ecb3c7af88a"


@pytest.fixture
def gateway_logs(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[pytest.LogCaptureFixture]:
    log = logging.getLogger(gateway_module.__name__)
    disabled = log.disabled
    log.disabled = False
    with caplog.at_level(logging.INFO, logger=gateway_module.__name__):
        yield caplog
    log.disabled = disabled


def _gateway() -> KurigramGateway:
    gw = KurigramGateway("tg_bot", 1, "hash", "token")
    gw._client = MagicMock()
    gw._bot_user_id = 99
    return gw


def _message() -> SimpleNamespace:
    return SimpleNamespace(
        id=10,
        text="hello",
        outgoing=False,
        from_user=SimpleNamespace(id=1, is_bot=False),
        chat=SimpleNamespace(id=5),
        contact=None,
    )


def _inside_a_unit() -> str:
    with work_scope("telegram.message") as trace_id:
        assert get_trace_id() == trace_id
        assert current_unit() == "telegram.message"
        return trace_id


def test_work_scope_mints_a_new_id_even_inside_a_leaked_context() -> None:
    with trace_scope(STALE):
        assert _inside_a_unit() != STALE
        assert get_trace_id() == STALE  # restored when the unit ends
        assert current_unit() is None


def test_work_scope_continues_a_stored_or_inherited_id() -> None:
    with work_scope("job.task_poll", STORED) as stored:
        assert stored == STORED
    with trace_scope(STALE), work_scope("bale.webhook", inherit=True) as inherited:
        assert inherited == STALE
    with work_scope("job.task_poll", "not-a-uuid") as minted:
        assert minted not in {STORED, STALE}


def test_ensure_work_scope_joins_the_enclosing_unit() -> None:
    with (
        work_scope("telegram.message") as outer,
        ensure_work_scope("bot.handle_message_event") as inner,
    ):
        assert inner == outer
        assert current_unit() == "telegram.message"
    with trace_scope(STALE), ensure_work_scope("ai.delivery") as request_trace:
        assert request_trace == STALE
        assert current_unit() == "ai.delivery"


async def test_each_decorated_call_is_its_own_unit() -> None:
    from utils.tracing import adopt_trace_id

    @unit_of_work("ai.delivery")
    async def deliver(task_trace: str | None = None) -> tuple[str | None, str | None]:
        if task_trace:
            adopt_trace_id(task_trace)  # as _resolve_delivery_meta does
        return get_trace_id(), current_unit()

    trace_id, unit = await deliver()
    assert trace_id is not None
    assert unit == "ai.delivery"
    with work_scope("job.delivery_recovery") as tick:
        assert await deliver(STORED) == (STORED, "ai.delivery")
        # The next row of the batch does not start under the adopted ID.
        assert await deliver() == (tick, "ai.delivery")
        assert current_unit() == "job.delivery_recovery"


async def test_detached_work_does_not_inherit_the_request_trace() -> None:
    """Pyrogram session tasks kept an OCR request's trace for hours."""
    seen: dict[str, object] = {}

    async def start_session() -> None:
        async def recv_worker() -> None:
            seen["trace"] = get_trace_id()
            seen["unit"] = current_unit()
            seen["tag"] = sentry_sdk.get_isolation_scope()._tags.get("app_trace_id")

        await asyncio.create_task(recv_worker())

    detached = detach(start_session)
    assert detach(detached) is detached
    with work_scope("telegram.message"):
        await detached()
        assert get_trace_id() is not None  # the handler keeps its own trace
    assert seen == {"trace": None, "unit": None, "tag": None}


def test_pyrogram_session_start_is_detached() -> None:
    from pyrogram.session import Session

    assert getattr(Session.start, "_mirza_detached", False) is True
    gateway_module.detach_pyrogram_sessions()  # idempotent
    assert getattr(Session.start, "_mirza_detached", False) is True


async def test_received_line_is_logged_inside_a_fresh_trace(
    gateway_logs: pytest.LogCaptureFixture,
) -> None:
    gw = _gateway()
    seen: dict[str, str | None] = {}

    async def handler(_event: MessageEvent, _client: object) -> None:
        seen["trace"] = get_trace_id()

    gw.on_message(handler)
    event = MessageEvent(
        platform="telegram", chat_id=5, message_id=10, text="hello", sender=Sender(id=1)
    )
    with (
        trace_scope(STALE),  # a handler worker that inherited someone's trace
        patch.object(gateway_module, "normalize_kurigram_message", return_value=event),
        patch.object(gateway_module, "enrich_reply_metadata"),
    ):
        await gw._dispatch_message(MagicMock(), _message())

    (received,) = [
        r
        for r in gateway_logs.records
        if r.getMessage().startswith("Kurigram message received")
    ]
    assert seen["trace"] not in {None, STALE}
    assert received.trace_id == seen["trace"]


async def test_handler_failure_is_logged_inside_the_scope(
    gateway_logs: pytest.LogCaptureFixture,
) -> None:
    gw = _gateway()
    seen: dict[str, str | None] = {}

    async def crash(_event: object, _client: object) -> None:
        seen["trace"] = get_trace_id()
        raise RuntimeError("MESSAGE_TOO_LONG")

    gw.on_callback(crash)
    callback = SimpleNamespace(
        id="cb",
        data="action:raw_transcript",
        from_user=SimpleNamespace(id=1),
        message=SimpleNamespace(id=8751, chat=SimpleNamespace(id=284582551)),
    )
    with patch.object(
        gateway_module, "normalize_kurigram_callback", return_value=MagicMock()
    ):
        await gw._dispatch_callback(MagicMock(), callback)  # does not raise

    received = next(
        r
        for r in gateway_logs.records
        if r.getMessage().startswith("Kurigram callback received")
    )
    assert "action=action:raw_transcript" in received.getMessage()
    failed = next(
        r
        for r in gateway_logs.records
        if r.levelno == logging.ERROR and r.name == gateway_module.__name__
    )
    assert "action=action:raw_transcript" in failed.getMessage()
    assert failed.exc_info is not None
    assert failed.trace_id == received.trace_id == seen["trace"]


async def test_message_and_inline_query_failures_are_logged(
    gateway_logs: pytest.LogCaptureFixture,
) -> None:
    gw = _gateway()
    gw.on_message(AsyncMock(side_effect=RuntimeError("boom")))
    gw.on_inline_query(AsyncMock(side_effect=RuntimeError("boom")))
    event = MessageEvent(
        platform="telegram", chat_id=5, message_id=10, sender=Sender(id=1)
    )
    with (
        patch.object(gateway_module, "normalize_kurigram_message", return_value=event),
        patch.object(gateway_module, "enrich_reply_metadata"),
    ):
        await gw._dispatch_message(MagicMock(), _message())
    await gw._dispatch_inline_query(
        MagicMock(), SimpleNamespace(id="q", query="x", from_user=SimpleNamespace(id=3))
    )
    failures = [
        r.getMessage()
        for r in gateway_logs.records
        if r.levelno == logging.ERROR and r.name == gateway_module.__name__
    ]
    assert any(m.startswith("Kurigram message handler failed") for m in failures)
    assert any(m.startswith("Kurigram inline query handler failed") for m in failures)


@pytest.mark.parametrize(
    ("data", "action"),
    [
        ("action:raw_transcript", "action:raw_transcript"),
        ("blog:approve:Zm9vYmFyYmF6", "blog:approve"),
        (b"note:open:01a1", "note:open"),
        ("", "-"),
        (None, "-"),
    ],
)
def test_callback_action_never_logs_arguments(data: object, action: str) -> None:
    assert callback_action(data) == action


async def test_bale_webhook_update_keeps_the_request_trace(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from apps.bots.bale import routes

    seen: dict[str, str | None] = {}

    async def crash(payload: dict, bot_name: str) -> None:
        seen["trace"] = get_trace_id()
        raise RuntimeError("boom")

    log = logging.getLogger(routes.__name__)
    log.disabled = False
    with (
        trace_scope(STORED),
        patch.object(routes, "handle_bale_update", crash),
        caplog.at_level(logging.ERROR, logger=routes.__name__),
    ):
        await routes._handle_webhook_update({"message": {}}, "bale_bot")
    assert seen["trace"] == STORED
    assert "failed to process webhook update" in caplog.text


async def test_bale_poll_updates_get_their_own_trace() -> None:
    from apps.bots.runtime import poller

    seen: list[str | None] = []

    async def record(payload: dict, bot_name: str) -> None:
        seen.append(get_trace_id())

    with (
        patch("apps.bots.bale.handler.handle_bale_update", record),
        work_scope("bale.poll") as poll_trace,
    ):
        await poller._handle_update_safely({"message": {}}, "b")
        await poller._handle_update_safely({"message": {}}, "b")
    assert len(set(seen)) == 2
    assert poll_trace not in seen


async def test_an_update_cut_by_shutdown_is_named_and_logged_in_its_trace(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.bots.runtime import poller
    from utils import background

    started = asyncio.Event()
    seen: dict[str, str | None] = {}

    async def slow(payload: dict, bot_name: str) -> None:
        seen["trace"] = get_trace_id()
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(poller, "_background_tasks", set())
    monkeypatch.setattr(logging.getLogger(poller.__name__), "disabled", False)
    from apps.bots.runtime import bale_inbox, inbox

    claim = inbox.Claim(
        store=bale_inbox.STORE,
        ident=bale_inbox.ident("mirzabenevis_bot", 4242),
        token="t",
        payload={"message": {"message_id": 1}},
        attempts=1,
    )
    with (
        patch("apps.bots.bale.handler.handle_bale_update", slow),
        caplog.at_level(logging.WARNING, logger=poller.__name__),
    ):
        poller._dispatch([claim])
        (task,) = poller._background_tasks
        await started.wait()
        cut = await background.drain_tasks({task}, within=0.0, label="updates")

    assert cut == {task}
    assert task.get_name() == "bale-update-mirzabenevis_bot-4242"
    (record,) = [
        r for r in caplog.records if r.getMessage().startswith("Bale: update cut")
    ]
    assert "bale-update-mirzabenevis_bot-4242" in record.getMessage()
    assert seen["trace"] is not None
    assert record.trace_id == seen["trace"]
