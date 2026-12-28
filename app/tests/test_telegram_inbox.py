"""
Telegram catch-up after downtime: each update handled once, never answered twice.

After start, the gateway catches up (``recover_gaps`` in a guarded task) and
replays the updates missed while the bot was down through the normal handlers
(and may replay ones already handled). These tests drive ``KurigramGateway``
dispatch with a fake client; a "restart" is a new gateway and nothing running.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.storage import UpdateState

from apps.bots.common import handler_context
from apps.bots.common.auth_gate import VerifiedUserStatus
from apps.bots.common.events import MessageEvent, Sender
from apps.bots.common.models import BotUser, MessageLog
from apps.bots.runtime import inbox, telegram_inbox
from apps.bots.telegram import gateway as gateway_module
from apps.bots.telegram.gateway import KurigramGateway
from server.config import Settings
from utils.prom import REGISTRY

BOT = "mirza_test_tg_bot"
CHAT = 501


def raw_call(name: str) -> object:
    """Build a stand-in for a pyrogram raw function (module + class name)."""
    cls = type(name, (), {"__module__": f"pyrogram.raw.functions.messages.{name}"})
    return cls()


def make_message(message_id: int, *, age: float = 0.0, chat: int = CHAT) -> object:
    return SimpleNamespace(
        id=message_id,
        chat=SimpleNamespace(id=chat),
        date=datetime.fromtimestamp(time.time() - age),
        from_user=SimpleNamespace(id=7, is_bot=False),
        outgoing=False,
        contact=None,
    )


def make_callback(callback_id: str) -> object:
    return SimpleNamespace(
        id=callback_id,
        data="action:summarize",
        from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(id=1, chat=SimpleNamespace(id=CHAT)),
    )


class FakeClient:
    """Pyrogram client surface the gateway uses; sends are recorded."""

    def __init__(self, messages: dict[int, object] | None = None) -> None:
        self.messages = messages or {}
        self.sent: list[str] = []
        self.get_messages_error: Exception | None = None
        gateway_module._mark_visible_sends(self)  # type: ignore[arg-type]

    async def invoke(self, query: object, *args: object, **kwargs: object) -> object:
        self.sent.append(type(query).__name__)
        return SimpleNamespace(id=999)

    async def get_messages(self, chat_id: int, message_id: int) -> object:
        if self.get_messages_error is not None:
            raise self.get_messages_error
        return self.messages.get(message_id, SimpleNamespace(empty=True))


class Recorder:
    """The shared message handler: records, can reply first, hang or fail."""

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.reply_first = False
        self.hang_first = False
        self.fail_with: Exception | None = None
        self.started = asyncio.Event()
        self.replied = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, event: MessageEvent, client: FakeClient) -> None:
        self.calls.append(int(event.message_id))
        self.started.set()
        if self.reply_first:
            await client.invoke(raw_call("SetTyping"))
            await client.invoke(raw_call("SendMessage"))
            self.replied.set()
        if self.hang_first and len(self.calls) == 1:
            await self.release.wait()
        if self.fail_with is not None:
            raise self.fail_with


def make_gateway(
    handler: Recorder, client: FakeClient, *, started_at: float | None = None
) -> KurigramGateway:
    gw = KurigramGateway(bot_name=BOT, api_id=1, api_hash="h", bot_token="t")
    gw._client = client  # type: ignore[assignment]
    gw._bot_user_id = 1
    gw.on_message(handler)  # type: ignore[arg-type]
    if started_at is not None:
        gw._started_at = started_at
    return gw


def restart(
    handler: Recorder, client: FakeClient, *, started_at: float | None = None
) -> KurigramGateway:
    """Simulate a new process: nothing of the old one runs any more."""
    inbox._running.clear()
    return make_gateway(handler, client, started_at=started_at)


async def row_of(message_id: int, chat: int = CHAT) -> dict | None:
    return await telegram_inbox.collection().find_one(
        telegram_inbox.message_ident(BOT, chat, message_id)
    )


async def resume(gw: KurigramGateway) -> None:
    await gw._resume_once()
    if gw.resume_tasks:
        await asyncio.wait(set(gw.resume_tasks), timeout=1.0)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbox, "_running", set())
    monkeypatch.setattr(inbox, "RETRY_DELAYS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(inbox, "_last_error_log", {})
    telegram_inbox._stale.reset()

    def normalize(message: object, bot_name: str) -> MessageEvent:
        return MessageEvent(
            platform="telegram",
            chat_id=message.chat.id,  # type: ignore[attr-defined]
            message_id=message.id,  # type: ignore[attr-defined]
            text="hi",
            sender=Sender(id=7),
        )

    monkeypatch.setattr(gateway_module, "normalize_kurigram_message", normalize)
    monkeypatch.setattr(gateway_module, "enrich_reply_metadata", MagicMock())


@pytest.fixture
def logs(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Iterator[pytest.LogCaptureFixture]:
    for name in (inbox.__name__, telegram_inbox.__name__, gateway_module.__name__):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
    with caplog.at_level(logging.INFO):
        yield caplog


# --------------------------------------------------------------- scenarios


async def test_message_sent_during_downtime_is_caught_up_once() -> None:
    handler = Recorder()
    client = FakeClient()
    gw = make_gateway(handler, client, started_at=time.time())
    missed = make_message(40, age=600)  # sent while the bot was down
    await gw._dispatch_message(client, missed)  # Kurigram's catch-up replay
    await gw._dispatch_message(client, missed)  # replayed again
    restarted = restart(handler, client, started_at=time.time())
    await restarted._dispatch_message(client, missed)  # and after a crash

    assert handler.calls == [40]
    stored = await row_of(40)
    assert stored is not None
    assert stored["state"] == "done"


async def test_live_message_replayed_by_catch_up_is_not_handled_again() -> None:
    handler = Recorder()
    handler.reply_first = True
    client = FakeClient()
    gw = make_gateway(handler, client)
    message = make_message(41)
    await gw._dispatch_message(client, message)
    await restart(handler, client)._dispatch_message(client, message)

    assert handler.calls == [41]
    assert client.sent.count("SendMessage") == 1


async def test_catch_up_of_a_message_handled_before_the_inbox_is_skipped(
    logs: pytest.LogCaptureFixture,
) -> None:
    # Handled by 0.2.51 (inbound MessageLog row), replayed after the deploy.
    await MessageLog(
        direction="inbound",
        platform="telegram",
        bot_name=BOT,
        chat_id=str(CHAT),
        message_id="42",
    ).save()
    handler = Recorder()
    client = FakeClient()
    gw = make_gateway(handler, client, started_at=time.time())
    await gw._dispatch_message(client, make_message(42, age=300))

    assert handler.calls == []
    stored = await row_of(42)
    assert stored is not None
    assert stored["failure_reason"] == "handled_before_inbox"
    assert "catch-up message already handled" in logs.text


async def test_stale_catch_up_message_is_skipped_with_a_log_line(
    logs: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = Recorder()
    client = FakeClient()
    gw = make_gateway(handler, client, started_at=time.time())
    await gw._dispatch_message(client, make_message(43, age=7 * 3600))
    await gw._dispatch_message(client, make_message(45, age=9 * 3600))
    assert handler.calls == []
    assert await row_of(43) is None
    telegram_inbox.flush_stale_summary()  # burst still growing: wait
    assert "skipped 2 catch-up" not in logs.text
    telegram_inbox.flush_stale_summary()  # no new skips: one summary line
    telegram_inbox.flush_stale_summary()  # and only one
    summary = "skipped 2 catch-up message(s) older than the 6.0h limit"
    assert logs.text.count(summary) == 1
    assert "(oldest 9.0h ago, newest 7.0h ago)" in logs.text

    monkeypatch.setattr(Settings, "telegram_catchup_max_age_hours", 8.0)
    await gw._dispatch_message(client, make_message(44, age=7 * 3600))
    assert handler.calls == [44]


async def test_message_cut_after_its_reply_is_not_re_run(
    logs: pytest.LogCaptureFixture,
) -> None:
    handler = Recorder()
    handler.reply_first = True
    handler.hang_first = True
    client = FakeClient()
    message = make_message(45)
    client.messages[45] = message
    gw = make_gateway(handler, client)
    task = asyncio.create_task(gw._dispatch_message(client, message))
    await handler.replied.wait()  # the reply (and its mark) went out
    task.cancel()  # shutdown budget over
    with suppress(asyncio.CancelledError):
        await task

    restarted = restart(handler, client)
    await resume(restarted)
    await restarted._dispatch_message(client, message)  # catch-up replay

    assert handler.calls == [45]
    assert client.sent.count("SendMessage") == 1
    stored = await row_of(45)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["failure_reason"] == "interrupted_after_reply (shutdown)"
    assert "cut after the user got a reply" in logs.text


async def test_message_cut_before_any_reply_is_resumed_after_restart() -> None:
    handler = Recorder()
    handler.hang_first = True
    message = make_message(46)
    client = FakeClient({46: message})
    gw = make_gateway(handler, client)
    task = asyncio.create_task(gw._dispatch_message(client, message))
    await handler.started.wait()
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    stored = await row_of(46)
    assert stored is not None
    assert stored["state"] == "received"

    await resume(restart(handler, client))

    assert handler.calls == [46, 46]
    stored = await row_of(46)
    assert stored is not None
    assert stored["state"] == "done"


async def test_crashed_message_is_resumed_once_its_lease_is_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(inbox, "LEASE_SECONDS", -1.0)
    handler = Recorder()
    handler.hang_first = True
    message = make_message(47)
    client = FakeClient({47: message})
    gw = make_gateway(handler, client)
    crashed = asyncio.create_task(gw._dispatch_message(client, message))
    await handler.started.wait()

    restarted = restart(handler, client)  # the old process died, no cleanup
    await resume(restarted)
    await resume(restarted)

    assert handler.calls == [47, 47]
    stored = await row_of(47)
    assert stored is not None
    assert stored["state"] == "done"
    crashed.cancel()


async def test_failing_message_is_retried_then_failed_with_reason() -> None:
    handler = Recorder()
    handler.fail_with = RuntimeError("toolkit down")
    message = make_message(48)
    client = FakeClient({48: message})
    gw = make_gateway(handler, client)
    await gw._dispatch_message(client, message)
    for _ in range(4):
        await resume(gw)

    assert handler.calls == [48, 48, 48, 48]
    stored = await row_of(48)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["failure_reason"] == "RuntimeError: toolkit down"


async def test_queued_message_that_is_gone_or_unreadable() -> None:
    handler = Recorder()
    handler.hang_first = True
    client = FakeClient()
    for message_id in (49, 50):
        handler.calls.clear()
        handler.started.clear()
        gw = make_gateway(handler, client)
        task = asyncio.create_task(
            gw._dispatch_message(client, make_message(message_id))
        )
        await handler.started.wait()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    client.get_messages_error = OSError("network")
    await resume(restart(handler, client))
    stored = await row_of(49)
    assert stored is not None
    assert stored["state"] == "received"  # retried later
    assert stored["failure_reason"] == "OSError: network"

    client.get_messages_error = None  # Telegram answers: the message is gone
    await resume(restart(handler, client))
    for message_id in (49, 50):
        stored = await row_of(message_id)
        assert stored is not None
        assert stored["state"] == "failed"
        assert stored["failure_reason"] == "message_unavailable"
    assert handler.calls == [50]  # only the original runs


async def test_stale_queued_message_is_not_resumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = Recorder()
    handler.hang_first = True
    message = make_message(51, age=3600)
    client = FakeClient({51: message})
    gw = make_gateway(handler, client)
    task = asyncio.create_task(gw._dispatch_message(client, message))
    await handler.started.wait()
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    monkeypatch.setattr(Settings, "telegram_catchup_max_age_hours", 0.5)
    await resume(restart(handler, client))
    assert handler.calls == [51]
    stored = await row_of(51)
    assert stored is not None
    assert stored["failure_reason"] == "stale"


async def test_callback_is_handled_once_and_never_replayed() -> None:
    calls: list[str] = []
    started = asyncio.Event()

    async def on_callback(event: object, client: object) -> None:
        calls.append("cb")
        started.set()
        if len(calls) == 1:
            return
        await asyncio.Event().wait()

    client = FakeClient()
    gw = make_gateway(Recorder(), client)
    gw.on_callback(on_callback)  # type: ignore[arg-type]
    with patch.object(
        gateway_module, "normalize_kurigram_callback", return_value=MagicMock()
    ):
        await gw._dispatch_callback(client, make_callback("9001"))
        await gw._dispatch_callback(client, make_callback("9001"))  # replay
        assert calls == ["cb"]

        started.clear()
        task = asyncio.create_task(gw._dispatch_callback(client, make_callback("9002")))
        await started.wait()
        task.cancel()  # cut by shutdown
        with suppress(asyncio.CancelledError):
            await task
        restarted = restart(Recorder(), client)
        restarted.on_callback(on_callback)  # type: ignore[arg-type]
        await resume(restarted)
        await restarted._dispatch_callback(client, make_callback("9002"))

    assert calls == ["cb", "cb"]
    stored = await telegram_inbox.collection().find_one(
        telegram_inbox.callback_ident(BOT, "9002")
    )
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["failure_reason"] == "expired (shutdown)"


async def test_failing_callback_is_not_retried() -> None:
    client = FakeClient()
    gw = make_gateway(Recorder(), client)
    gw.on_callback(AsyncMock(side_effect=RuntimeError("boom")))  # type: ignore[arg-type]
    with patch.object(
        gateway_module, "normalize_kurigram_callback", return_value=MagicMock()
    ):
        await gw._dispatch_callback(client, make_callback("9003"))
    stored = await telegram_inbox.collection().find_one(
        telegram_inbox.callback_ident(BOT, "9003")
    )
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["attempts"] == 1


# ------------------------------------------------------------------ units


async def test_only_user_visible_calls_mark_the_update() -> None:
    assert gateway_module._is_user_visible(raw_call("SendMessage"))
    assert gateway_module._is_user_visible(raw_call("EditMessage"))
    assert not gateway_module._is_user_visible(raw_call("SetTyping"))
    assert not gateway_module._is_user_visible(raw_call("SetBotCallbackAnswer"))
    other = type("SendCode", (), {"__module__": "pyrogram.raw.functions.auth"})()
    assert not gateway_module._is_user_visible(other)

    client = FakeClient()
    await client.invoke(raw_call("SendMessage"))  # outside an update: no-op
    assert await telegram_inbox.collection().count_documents({}) == 0


async def test_admission_error_still_handles_the_message(
    logs: pytest.LogCaptureFixture,
) -> None:
    handler = Recorder()
    client = FakeClient()
    gw = make_gateway(handler, client)
    with patch.object(
        telegram_inbox, "admit_message", AsyncMock(side_effect=OSError("mongo"))
    ):
        await gw._dispatch_message(client, make_message(52))
    assert handler.calls == [52]
    assert "admission failed; handling without it" in logs.text


async def test_callback_admission_error_still_handles_the_callback() -> None:
    on_callback = AsyncMock()
    client = FakeClient()
    gw = make_gateway(Recorder(), client)
    gw.on_callback(on_callback)  # type: ignore[arg-type]
    with (
        patch.object(
            telegram_inbox, "admit_callback", AsyncMock(side_effect=OSError("mongo"))
        ),
        patch.object(
            gateway_module, "normalize_kurigram_callback", return_value=MagicMock()
        ),
    ):
        await gw._dispatch_callback(client, make_callback("9004"))
    on_callback.assert_awaited_once()


async def test_resume_loop_survives_errors_and_refreshes_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_module, "RESUME_INTERVAL_SECONDS", 0.0)
    gw = make_gateway(Recorder(), FakeClient())
    rounds = {"n": 0}

    async def once() -> None:
        rounds["n"] += 1
        if rounds["n"] == 1:
            raise RuntimeError("mongo blip")
        if rounds["n"] >= 3:
            raise asyncio.CancelledError

    refresh = AsyncMock()
    with (
        patch.object(gw, "_resume_once", once),
        patch.object(telegram_inbox, "refresh_metrics", refresh),
        pytest.raises(asyncio.CancelledError),
    ):
        await gw._resume_loop()
    refresh.assert_awaited_once()

    gw._client = None
    await gw._resume_once()  # not connected: nothing to resume


async def test_telegram_inbox_metrics() -> None:
    gw = make_gateway(Recorder(), FakeClient())
    await gw._dispatch_message(gw._client, make_message(53))  # type: ignore[arg-type]
    await telegram_inbox.refresh_metrics()
    text = REGISTRY.render()
    assert 'mirza_bot_inbox_updates{platform="telegram",state="done"} 1' in text
    assert 'mirza_bot_inbox_outcomes_total{platform="telegram",outcome="accepted"}' in (
        text
    )


def test_shutdown_drains_resumed_telegram_messages() -> None:
    from apps.bots.runtime.handlers import _resume_tasks_of

    task = MagicMock()
    gw = SimpleNamespace(resume_tasks={task})
    assert _resume_tasks_of([gw, MagicMock()]) == {task}  # type: ignore[list-item]


BOT_STATE = UpdateState(0, 100, 0, 1700000000, 5)  # the bot's own position


def fake_storage(states: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        get_update_states=AsyncMock(return_value=states or []),
        set_update_state=AsyncMock(),
        save=AsyncMock(),
    )


async def test_gateway_starts_without_inline_catch_up_and_stops_it() -> None:
    client = MagicMock()
    client.start = AsyncMock()
    client.stop = AsyncMock()
    client.invoke = AsyncMock()
    client.get_me = AsyncMock(return_value=SimpleNamespace(id=1, username="b"))
    client.storage = fake_storage([BOT_STATE])
    commit = client.storage.save
    in_recovery = asyncio.Event()

    async def recover_gaps(ids: object = None) -> tuple[int, int]:
        in_recovery.set()
        await asyncio.Event().wait()
        return (0, 0)

    client.recover_gaps = recover_gaps
    gw = KurigramGateway(bot_name=BOT, api_id=1, api_hash="h", bot_token="t")
    with (
        patch.object(gateway_module, "Client", return_value=client) as client_cls,
        patch("apps.bots.common.renderer_registry.register_renderer"),
    ):
        run = asyncio.create_task(gw.start())
        await asyncio.wait_for(in_recovery.wait(), timeout=1.0)
        # Kurigram's own catch-up would run inside start(), unguarded.
        assert client_cls.call_args.kwargs["skip_updates"] is True
        assert gw._bot_user_id == 1  # set before the catch-up replays
        client.storage.set_update_state.assert_awaited_once_with([BOT_STATE])
        assert client.storage.save is not commit  # commit deferred meanwhile
        resume_task, catchup = gw._resume_task, gw._catchup_task
        assert resume_task is not None
        assert catchup is not None
        await gw.stop()
        await asyncio.wait_for(run, timeout=1.0)
    assert catchup.cancelled()
    assert client.storage.save is commit  # Client.stop() commits again
    await asyncio.sleep(0)
    assert resume_task.cancelled() or resume_task.done()


async def test_catch_up_retries_with_backoff_and_never_fails_the_bot(
    monkeypatch: pytest.MonkeyPatch, logs: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(gateway_module, "CATCHUP_RETRY_DELAYS", (0.0, 0.0, 0.0))
    flood = type("FloodWait", (Exception,), {})("wait")
    flood.value = 0.2  # type: ignore[attr-defined]
    client = MagicMock()
    client.storage = fake_storage([BOT_STATE])
    client.recover_gaps = AsyncMock(side_effect=[flood, (5, 1)])
    gw = make_gateway(Recorder(), FakeClient())
    await gw._catch_up(client, [BOT_STATE])
    assert "retrying in 0.2s" in logs.text  # at least what FloodWait asked
    assert client.storage.set_update_state.await_count == 2
    assert "recovered (5, 1)" in logs.text

    client.recover_gaps = AsyncMock(side_effect=OSError("-503"))
    await gw._catch_up(client, None)  # returns; the bot keeps running
    assert client.recover_gaps.await_count == 4
    assert "catch-up failed for" in logs.text


async def test_catch_up_that_hangs_is_timed_out(
    monkeypatch: pytest.MonkeyPatch, logs: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(gateway_module, "CATCHUP_RETRY_DELAYS", (0.0,))
    monkeypatch.setattr(gateway_module, "CATCHUP_TIMEOUT_SECONDS", 0.01)
    client = MagicMock()
    client.storage = fake_storage([BOT_STATE])

    # PersistentTimestampOutdated loop
    async def loop_forever(ids: object = None) -> None:
        await asyncio.Event().wait()

    client.recover_gaps = loop_forever
    gw = make_gateway(Recorder(), FakeClient())
    await gw._catch_up(client, [])
    assert "TimeoutError" in logs.text
    assert "catch-up failed for" in logs.text


async def test_unreadable_saved_state_does_not_stop_the_start() -> None:
    client = MagicMock()
    client.storage.get_update_states = AsyncMock(side_effect=OSError("locked"))
    assert await gateway_module._update_state_snapshot(client) is None


async def test_pin_and_channel_delete_count_as_visible() -> None:
    assert gateway_module._is_user_visible(raw_call("UpdatePinnedMessage"))
    channel_delete = type(
        "DeleteMessages",
        (),
        {"__module__": "pyrogram.raw.functions.channels.delete_messages"},
    )()
    assert gateway_module._is_user_visible(channel_delete)
    edit_title = type(
        "EditTitle", (), {"__module__": "pyrogram.raw.functions.channels.edit_title"}
    )()
    assert not gateway_module._is_user_visible(edit_title)


async def test_blocked_send_swallowed_by_the_handler_is_retried() -> None:
    message = make_message(54)
    client = FakeClient({54: message})
    calls: list[int] = []

    async def swallowing(event: MessageEvent, c: FakeClient) -> None:
        calls.append(1)
        try:
            await c.invoke(raw_call("SendMessage"))
        except Exception:  # handlers often log send errors and go on
            return

    gw = make_gateway(Recorder(), client)
    gw.on_message(swallowing)  # type: ignore[arg-type]
    real_collection = inbox.Store.collection

    def flaky(store: inbox.Store) -> object:
        coll = real_collection(store)
        if len(calls) != 1:
            return coll
        proxy = MagicMock(wraps=coll)

        async def update_one(
            filt: dict, update: dict, *a: object, **k: object
        ) -> object:
            if "side_effect" in update.get("$set", {}):
                raise OSError("mongo")  # only the reached-user mark fails
            return await coll.update_one(filt, update, *a, **k)

        proxy.update_one = update_one
        return proxy

    with patch.object(inbox.Store, "collection", flaky):
        await gw._dispatch_message(client, message)
    stored = await row_of(54)
    assert stored is not None
    assert stored["state"] == "received"  # retry, not "done" with no reply
    assert client.sent == []

    await resume(gw)
    assert len(calls) == 2
    assert client.sent == ["SendMessage"]
    stored = await row_of(54)
    assert stored is not None
    assert stored["state"] == "done"


def make_session(path: Path, rows: list[tuple]) -> None:
    import sqlite3

    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE update_state (id INTEGER PRIMARY KEY, pts INTEGER, "
        "qts INTEGER, date INTEGER, seq INTEGER)"
    )
    conn.executemany("INSERT INTO update_state VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def test_saved_update_state_is_read_from_the_session_file(tmp_path: Path) -> None:
    session = tmp_path / "kurigram_bot.session"
    make_session(session, [(0, 100, 0, 1700000000, 5)])
    (state,) = gateway_module._read_session_update_state(str(session)) or []
    assert (state.id, state.pts, state.qts, state.date, state.seq) == (
        0,
        100,
        0,
        1700000000,
        5,
    )
    missing = tmp_path / "none.session"
    assert gateway_module._read_session_update_state(str(missing)) is None
    broken = tmp_path / "broken.session"
    broken.write_bytes(b"not a database at all" * 100)
    assert gateway_module._read_session_update_state(str(broken)) is None


async def test_start_snapshots_the_session_before_connecting(tmp_path: Path) -> None:
    make_session(
        tmp_path / f"kurigram_{BOT}.session",
        [(0, 100, 0, 1700000000, 5)],
    )
    client = MagicMock()
    client.start = AsyncMock()
    client.stop = AsyncMock()
    client.invoke = AsyncMock()
    client.get_me = AsyncMock(return_value=SimpleNamespace(id=1, username="b"))
    client.storage = fake_storage([BOT_STATE])
    done = asyncio.Event()

    async def recover_gaps(ids: object = None) -> tuple[int, int]:
        done.set()
        return (0, 0)

    client.recover_gaps = recover_gaps
    gw = KurigramGateway(
        bot_name=BOT,
        api_id=1,
        api_hash="h",
        bot_token="t",
        session_dir=str(tmp_path),
    )
    with (
        patch.object(gateway_module, "Client", return_value=client),
        patch("apps.bots.common.renderer_registry.register_renderer"),
    ):
        run = asyncio.create_task(gw.start())
        await asyncio.wait_for(done.wait(), timeout=1.0)
        await gw.stop()
        await asyncio.wait_for(run, timeout=1.0)
    # Only the recovery reads the storage (to pick the rows it can
    # recover); the snapshot itself came from the file.
    client.storage.get_update_states.assert_awaited_once_with()
    ((restored,), _) = client.storage.set_update_state.await_args
    assert [s.pts for s in restored] == [100]  # the file, not the live state


async def test_catch_up_skips_a_channel_position_without_pts() -> None:
    """
    A channel row with only ``qts`` (MIRZA-BOT-1M) must not break catch-up.

    Kurigram saves (channel_id, pts=None, qts) for a qts-only channel update
    (e.g. the bot added to a channel); its ``recover_gaps`` then builds
    ``GetChannelDifference(pts=None)``, which fails to serialize on every
    attempt, so the bot's own missed messages were never recovered either.
    """
    from pyrogram import Client, raw

    client = Client("t", api_id=1, api_hash="h", bot_token="t", in_memory=True)
    await client.storage.open()
    snapshot = [
        UpdateState(-1003011431904, None, 1022902737, None, None),
        UpdateState(0, 21142, 1022902736, 1795188757, 0),
    ]
    sent: list[str] = []

    async def invoke(query: object) -> object:
        query.write()  # type: ignore[attr-defined]  # serialized like the session does
        sent.append(type(query).__name__)
        return raw.types.updates.DifferenceEmpty(date=1795188800, seq=0)

    client.invoke = invoke  # type: ignore[method-assign]
    client.resolve_peer = AsyncMock(  # type: ignore[method-assign]
        return_value=raw.types.InputPeerChannel(channel_id=3011431904, access_hash=1)
    )
    gw = make_gateway(Recorder(), FakeClient())
    assert await gw._recover_once(client, snapshot) == (0, 0)
    assert sent == ["GetDifference"]  # the bot's own position is recovered
    await client.storage.close()


# --------------------------------------- a new user's first message is a file


class SignupHandler:
    """The real signup gate, then the work the first message asked for."""

    def __init__(self, *, answer_follows: bool = True) -> None:
        self.answer_follows = answer_follows
        self.accounts = 0
        self.answers = 0
        self.runs = 0
        self.sent_at_cut = 0
        self.welcomed = asyncio.Event()

    async def resolve(self, _event: object) -> tuple:
        if not self.accounts:
            return VerifiedUserStatus.needs_contact, None
        user = BotUser(user_id="u", usso_user_id="u")
        return VerifiedUserStatus.ok, SimpleNamespace(usso_uid="u", bot_user=user)

    async def create(self, _event: object, referrer_code: object = None) -> tuple:
        self.accounts += 1
        return BotUser(user_id="u", usso_user_id="u"), True

    async def __call__(self, event: MessageEvent, client: FakeClient) -> None:
        async def send(*_args: object, **_kwargs: object) -> object:
            return await client.invoke(raw_call("SendMessage"))

        self.runs += 1
        renderer = SimpleNamespace(
            send_text=send, send_rich_html=send, send_voice=send, send_inline_text=send
        )
        ctx = SimpleNamespace(platform="telegram", renderer=renderer, bot_name=BOT)
        event.chat_type = "private"
        if self.answer_follows:
            assert await handler_context.require_verified_user(event, ctx, "fa")
        else:  # /start: the welcome is the whole answer
            await handler_context.onboard_or_prompt(ctx, event, "fa")
        self.welcomed.set()
        if self.runs == 1:
            await asyncio.Event().wait()  # cut here by the restart
        await send()
        self.answers += 1


async def _cut_after_welcome(handler: SignupHandler, message_id: int) -> FakeClient:
    """Sign up on the first message, restart right after the welcome."""
    message = make_message(message_id)
    client = FakeClient({message_id: message})
    with (
        patch.object(handler_context, "resolve_verified_user", handler.resolve),
        patch(
            "apps.bots.common.onboarding.get_or_create_bot_user_from_messenger",
            handler.create,
        ),
        patch("apps.bots.common.onboarding.get_bot_user", AsyncMock(return_value=None)),
        patch("apps.bots.common.admin_notify.notify_admin_new_signup", AsyncMock()),
    ):
        gw = make_gateway(handler, client)  # type: ignore[arg-type]
        task = asyncio.create_task(gw._dispatch_message(client, message))
        await asyncio.wait_for(handler.welcomed.wait(), timeout=5)
        handler.sent_at_cut = len(client.sent)
        assert handler.sent_at_cut  # the welcome really went out
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await resume(restart(handler, client))  # type: ignore[arg-type]
    return client


async def test_first_message_cut_after_the_welcome_is_resumed() -> None:
    """The welcome is not the answer: a new user's first file must still run."""
    handler = SignupHandler()
    client = await _cut_after_welcome(handler, 70)

    assert handler.answers == 1
    assert handler.accounts == 1
    # After the restart only the answer goes out: no second welcome.
    assert len(client.sent) == handler.sent_at_cut + 1
    stored = await row_of(70)
    assert stored is not None
    assert stored["state"] == "done"
    assert stored["side_effect"] == "reply"


async def test_start_cut_after_the_welcome_is_not_welcomed_twice() -> None:
    handler = SignupHandler(answer_follows=False)
    await _cut_after_welcome(handler, 71)

    assert handler.runs == 1
    stored = await row_of(71)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["failure_reason"] == "interrupted_after_reply (shutdown)"
