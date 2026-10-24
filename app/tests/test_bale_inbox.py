"""
Restart-safe Bale intake: a fetched update is never lost and never answered twice.

``FakeBale`` keeps Bale's getUpdates contract: an update is dropped for good
once a later call carries a higher offset. A "restart" is a new bot object
(the offset lives in memory) plus a new process' empty in-flight set; a
"crash" abandons running work without any cleanup.

The scenario tests only drive ``poller._poll_once`` and the real handler
entry point, so they also run against the pre-inbox poller, where they fail.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.runtime import poller
from utils import background

try:
    from apps.bots.runtime import bale_inbox
except ImportError:  # pre-inbox code: let the scenarios fail on behaviour
    bale_inbox = None  # type: ignore[assignment]

BOT = "mirza_test_bale_bot"


class FakeBale:
    """Bale getUpdates semantics: updates below the offset are confirmed."""

    def __init__(self, queue: list[object]) -> None:
        self.queue = queue
        self.me = BOT
        self.last_update_id: int | None = None
        self.process_new_updates = MagicMock()

    async def get_updates(
        self,
        offset: int | None = None,
        timeout: int | None = None,  # ruff: ignore[async-function-with-timeout]
        limit: int | None = None,
    ) -> list[object]:
        self.queue[:] = [u for u in self.queue if u.update_id >= (offset or 0)]
        return list(self.queue)


def make_update(update_id: int, text: str = "hi") -> SimpleNamespace:
    return SimpleNamespace(
        update_id=update_id,
        message=SimpleNamespace(
            message_id=update_id,
            date=0,
            chat=SimpleNamespace(id=42, type="private"),
            from_user=SimpleNamespace(id=42),
            text=text,
        ),
        callback_query=None,
    )


def restart(queue: list[object]) -> FakeBale:
    """Simulate a new process: fresh offset, nothing running."""
    if bale_inbox is not None:
        bale_inbox._running.clear()
    return FakeBale(queue)


async def settle() -> None:
    """Let every dispatched update finish (or hang) for one turn."""
    for _ in range(5):
        await asyncio.sleep(0)
        tasks = [t for t in poller._background_tasks if not t.done()]
        if not tasks:
            return
        await asyncio.wait(tasks, timeout=0.05)


async def row(update_id: int) -> dict | None:
    if bale_inbox is None:
        return None
    return await bale_inbox.collection().find_one({
        "bot_name": BOT,
        "update_id": update_id,
    })


@pytest.fixture(autouse=True)
def fresh_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(poller, "_background_tasks", set())
    if bale_inbox is not None:
        monkeypatch.setattr(bale_inbox, "_running", set())
        monkeypatch.setattr(bale_inbox, "RETRY_DELAYS", (0.0, 0.0, 0.0))


@pytest.fixture
def expire_leases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leases taken from now on are already over (a crashed owner's lease)."""
    if bale_inbox is not None:
        monkeypatch.setattr(bale_inbox, "LEASE_SECONDS", -1.0)


class Recorder:
    """Stands in for the shared handler; can hang, fail, or reply first."""

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.hang_first = False
        self.fail_with: Exception | None = None
        self.reply_first = False
        self.release = asyncio.Event()

    async def __call__(self, payload: dict, bot_name: str) -> None:
        self.calls.append(payload["message"]["message_id"])
        if self.reply_first:
            from apps.bots.bale.bot import BaleBot

            bot = BaleBot.__new__(BaleBot)
            bot._client = AsyncMock()
            await bot.send_message(42, "answer")
        if self.hang_first and len(self.calls) == 1:
            await self.release.wait()
        if self.fail_with is not None:
            raise self.fail_with


# --------------------------------------------------------------- scenarios


async def test_crash_between_fetch_and_processing_is_processed_once_after_restart(
    expire_leases: None,
) -> None:
    queue: list[object] = [make_update(7)]
    handler = Recorder()
    handler.hang_first = True  # the process dies while update 7 is running
    with patch("apps.bots.bale.handler.handle_bale_update", handler):
        bot = FakeBale(queue)
        await poller._poll_once(bot)
        await settle()
        await poller._poll_once(bot)  # next long-poll confirms 7 to Bale
        assert queue == []
        crashed = set(poller._background_tasks)

        bot = restart(queue)  # crash: no cleanup ran
        await poller._poll_once(bot)
        await settle()
        await poller._poll_once(bot)
        await settle()

    assert handler.calls == [7, 7]  # cut once, then handled once after restart
    stored = await row(7)
    assert stored is not None
    assert stored["state"] == "done"
    for task in crashed:
        task.cancel()


async def test_refetched_update_is_handled_once() -> None:
    queue: list[object] = [make_update(8)]
    handler = Recorder()
    with patch("apps.bots.bale.handler.handle_bale_update", handler):
        await poller._poll_once(FakeBale(queue))
        await settle()
        # Restart before any getUpdates confirmed 8: Bale sends it again.
        bot = restart(queue)
        await poller._poll_once(bot)
        await settle()

    assert bot.last_update_id == 8
    assert handler.calls == [8]


async def test_failing_update_is_retried_then_failed_with_reason(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        logging.getLogger("apps.bots.runtime.bale_inbox"), "disabled", False
    )
    queue: list[object] = [make_update(9)]
    handler = Recorder()
    handler.fail_with = RuntimeError("toolkit down")
    bot = FakeBale(queue)
    with (
        patch("apps.bots.bale.handler.handle_bale_update", handler),
        caplog.at_level(logging.WARNING),
    ):
        for _ in range(6):
            await poller._poll_once(bot)
            await settle()

    assert handler.calls == [9, 9, 9, 9]
    stored = await row(9)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["attempts"] == 4
    assert stored["failure_reason"] == "RuntimeError: toolkit down"
    assert stored["expire_at"] is not None
    assert "update failed for good" in caplog.text


async def test_failure_after_a_reply_is_not_retried() -> None:
    queue: list[object] = [make_update(10)]
    handler = Recorder()
    handler.reply_first = True
    handler.fail_with = RuntimeError("after the answer")
    bot = FakeBale(queue)
    with patch("apps.bots.bale.handler.handle_bale_update", handler):
        for _ in range(3):
            await poller._poll_once(bot)
            await settle()

    assert handler.calls == [10]
    stored = await row(10)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["side_effect"] == "reply"
    assert stored["failure_reason"].startswith("after_reply: RuntimeError")


async def test_shutdown_mid_processing_is_resumed_after_restart() -> None:
    queue: list[object] = [make_update(11)]
    handler = Recorder()
    handler.hang_first = True
    with patch("apps.bots.bale.handler.handle_bale_update", handler):
        bot = FakeBale(queue)
        await poller._poll_once(bot)
        await settle()
        await poller._poll_once(bot)  # 11 confirmed to Bale
        cut = await background.drain_tasks(
            set(poller._background_tasks), within=0.0, label="in-flight Bale updates"
        )
        assert len(cut) == 1

        bot = restart(queue)
        await poller._poll_once(bot)
        await settle()

    assert handler.calls == [11, 11]
    stored = await row(11)
    assert stored is not None
    assert stored["state"] == "done"


async def test_update_cut_after_its_reply_is_reported_not_replayed(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        logging.getLogger("apps.bots.runtime.bale_inbox"), "disabled", False
    )
    queue: list[object] = [make_update(12)]
    handler = Recorder()
    handler.reply_first = True
    handler.hang_first = True
    with (
        patch("apps.bots.bale.handler.handle_bale_update", handler),
        caplog.at_level(logging.ERROR),
    ):
        bot = FakeBale(queue)
        await poller._poll_once(bot)
        await settle()
        await background.drain_tasks(
            set(poller._background_tasks), within=0.0, label="in-flight Bale updates"
        )
        bot = restart(queue)
        await poller._poll_once(bot)
        await settle()

    assert handler.calls == [12]  # never a second answer
    stored = await row(12)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["failure_reason"] == "interrupted_after_reply (shutdown)"
    assert "cut after the user got a reply" in caplog.text


async def test_crash_after_a_task_submission_is_not_replayed(
    expire_leases: None,
) -> None:
    from apps.ai import task_lifecycle

    queue: list[object] = [make_update(13)]
    calls: list[int] = []
    gate = asyncio.Event()

    async def submit_then_hang(payload: dict, bot_name: str) -> None:
        calls.append(1)
        async with task_lifecycle.timed_submit("transcribe"):
            pass
        await gate.wait()

    with patch("apps.bots.bale.handler.handle_bale_update", submit_then_hang):
        bot = FakeBale(queue)
        await poller._poll_once(bot)
        await settle()
        crashed = set(poller._background_tasks)
        bot = restart(queue)
        await poller._poll_once(bot)
        await settle()

    assert calls == [1]
    stored = await row(13)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["failure_reason"] == "interrupted_after_submit (lease_expired)"
    for task in crashed:
        task.cancel()


async def test_store_failure_keeps_the_offset_so_bale_sends_again() -> None:
    queue: list[object] = [make_update(14)]
    handler = Recorder()
    bot = FakeBale(queue)
    with (
        patch("apps.bots.bale.handler.handle_bale_update", handler),
        patch.object(bale_inbox, "accept", AsyncMock(side_effect=OSError("mongo"))),
    ):
        await poller._poll_once(bot)
    assert bot.last_update_id is None
    assert handler.calls == []

    with patch("apps.bots.bale.handler.handle_bale_update", handler):
        await poller._poll_once(bot)
        await settle()
    assert bot.last_update_id == 14
    assert handler.calls == [14]


# ------------------------------------------------------------------ units


async def test_running_update_keeps_its_lease_and_is_not_reclaimed(
    expire_leases: None,
) -> None:
    await bale_inbox.accept(BOT, [(20, {"message": {"message_id": 20}})])
    (claim,) = await bale_inbox.claim_ready(BOT)
    bale_inbox._running.add(claim.key)
    assert await bale_inbox.claim_ready(BOT) == []
    stored = await row(20)
    assert stored is not None
    assert stored["state"] == "processing"


async def test_side_effect_mark_is_a_noop_outside_an_update() -> None:
    await bale_inbox.note_side_effect("reply")  # Telegram, task delivery, ...
    assert await bale_inbox.collection().count_documents({}) == 0


async def test_side_effect_store_error_blocks_the_send() -> None:
    claim = bale_inbox.Claim(
        bot_name=BOT, update_id=21, token="t", payload={}, attempts=1
    )
    token = bale_inbox._active.set(claim)
    try:
        with (
            patch.object(
                bale_inbox,
                "collection",
                return_value=MagicMock(update_one=AsyncMock(side_effect=OSError())),
            ),
            pytest.raises(OSError),
        ):
            await bale_inbox.note_side_effect("reply")
    finally:
        bale_inbox._active.reset(token)
    assert claim.side_effect is None


async def test_lease_renewal_extends_and_survives_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bale_inbox, "RENEW_SECONDS", 0.0)
    update_one = AsyncMock(
        side_effect=[OSError("blip"), None, asyncio.CancelledError()]
    )
    claim = bale_inbox.Claim(
        bot_name=BOT, update_id=22, token="t", payload={}, attempts=1
    )
    with (
        patch.object(
            bale_inbox, "collection", return_value=MagicMock(update_one=update_one)
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await bale_inbox._renew(claim)
    assert update_one.await_count == 3


async def test_unrecorded_outcome_is_logged_and_left_to_recovery(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        logging.getLogger("apps.bots.runtime.bale_inbox"), "disabled", False
    )
    claim = bale_inbox.Claim(
        bot_name=BOT, update_id=23, token="t", payload={}, attempts=1
    )
    with (
        patch.object(bale_inbox, "_done", AsyncMock(side_effect=OSError("mongo"))),
        caplog.at_level(logging.ERROR),
    ):
        await bale_inbox.run(claim, AsyncMock())
    assert "could not record the outcome of update 23" in caplog.text
    assert claim.key not in bale_inbox._running


async def test_metrics_report_backlog_age_and_last_poll() -> None:
    from utils.prom import REGISTRY

    await bale_inbox.accept(BOT, [(30, {"message": {}}), (31, {"message": {}})])
    await bale_inbox.collection().update_one(
        {"update_id": 30}, {"$set": {"received_at": 1000.0}}
    )
    await bale_inbox.claim_ready(BOT)  # both processing
    await bale_inbox.refresh_metrics(now=1600.0)
    bale_inbox.note_poll_success(now=1234.0)
    text = REGISTRY.render()
    assert 'mirza_bot_bale_inbox_updates{state="processing"} 2' in text
    assert 'mirza_bot_bale_inbox_updates{state="received"} 0' in text
    assert "mirza_bot_bale_inbox_oldest_unprocessed_age_seconds 600" in text
    assert "mirza_bot_bale_last_poll_success_timestamp_seconds 1234" in text

    await bale_inbox.collection().delete_many({})
    await bale_inbox.refresh_metrics(now=1600.0)
    assert "mirza_bot_bale_inbox_oldest_unprocessed_age_seconds 0" in REGISTRY.render()


async def test_poll_success_is_recorded_only_after_storing() -> None:
    bot = FakeBale([make_update(40)])
    with (
        patch.object(bale_inbox, "accept", AsyncMock(side_effect=OSError("mongo"))),
        patch.object(bale_inbox, "note_poll_success") as noted,
    ):
        await poller._poll_once(bot)
    noted.assert_not_called()
    with (
        patch("apps.bots.bale.handler.handle_bale_update", Recorder()),
        patch.object(bale_inbox, "note_poll_success") as noted,
    ):
        await poller._poll_once(bot)
        await settle()
    noted.assert_called_once()


async def test_polling_loop_survives_a_failing_iteration_and_a_hung_poll(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(logging.getLogger(poller.__name__), "disabled", False)
    monkeypatch.setattr(poller, "POLL_CYCLE_TIMEOUT_SECONDS", 0.01)
    rounds = {"n": 0}

    def bots() -> list[object]:
        rounds["n"] += 1
        if rounds["n"] == 1:
            raise RuntimeError("registry broke")
        if rounds["n"] >= 4:
            raise asyncio.CancelledError
        return [SimpleNamespace(me=BOT)]

    async def hang(_bot: object) -> None:
        await asyncio.sleep(3600)

    with (
        patch.object(poller, "_bale_bots", bots),
        patch.object(poller, "_poll_once", hang),
        patch.object(bale_inbox, "refresh_metrics", AsyncMock(side_effect=OSError())),
        caplog.at_level(logging.WARNING, logger=poller.__name__),
        pytest.raises(asyncio.CancelledError),
    ):
        await poller._polling_loop(0.0)

    assert "loop iteration failed; continuing" in caplog.text
    assert "took over" in caplog.text
