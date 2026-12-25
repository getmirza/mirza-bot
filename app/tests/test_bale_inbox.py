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
    from apps.bots.runtime import inbox as core
except ImportError:  # pre-inbox code: let the scenarios fail on behaviour
    bale_inbox = core = None  # type: ignore[assignment]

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
        core._running.clear()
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


def make_claim(update_id: int) -> object:
    return core.Claim(
        store=bale_inbox.STORE,
        ident=bale_inbox.ident(BOT, update_id),
        token="t",
        payload={},
        attempts=1,
    )


@pytest.fixture(autouse=True)
def fresh_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(poller, "_background_tasks", set())
    if bale_inbox is not None:
        monkeypatch.setattr(core, "_running", set())
        monkeypatch.setattr(core, "RETRY_DELAYS", (0.0, 0.0, 0.0))
        monkeypatch.setattr(core, "_last_error_log", {})


@pytest.fixture
def expire_leases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leases taken from now on are already over (a crashed owner's lease)."""
    if bale_inbox is not None:
        monkeypatch.setattr(core, "LEASE_SECONDS", -1.0)


class Recorder:
    """Stands in for the shared handler; can hang, fail, or reply first."""

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.hang_first = False
        self.fail_with: Exception | None = None
        self.reply_first = False
        self.release = asyncio.Event()
        self.replied = asyncio.Event()

    async def __call__(self, payload: dict, bot_name: str) -> None:
        self.calls.append(payload["message"]["message_id"])
        if self.reply_first:
            from apps.bots.bale.bot import BaleBot

            bot = BaleBot.__new__(BaleBot)
            bot._client = AsyncMock()
            await bot.send_message(42, "answer")
            self.replied.set()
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
    monkeypatch.setattr(logging.getLogger("apps.bots.runtime.inbox"), "disabled", False)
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
    monkeypatch.setattr(logging.getLogger("apps.bots.runtime.inbox"), "disabled", False)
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
        await handler.replied.wait()  # the reply (and its mark) went out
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
    core._running.add(claim.key)
    assert await bale_inbox.claim_ready(BOT) == []
    stored = await row(20)
    assert stored is not None
    assert stored["state"] == "processing"


async def test_side_effect_mark_is_a_noop_outside_an_update() -> None:
    await core.note_side_effect("reply")  # Telegram, task delivery, ...
    assert await bale_inbox.collection().count_documents({}) == 0


async def test_side_effect_store_error_blocks_the_send() -> None:
    claim = make_claim(21)
    token = core._active.set(claim)
    try:
        with (
            patch.object(
                core.Store,
                "collection",
                return_value=MagicMock(update_one=AsyncMock(side_effect=OSError())),
            ),
            pytest.raises(OSError),
        ):
            await core.note_side_effect("reply")
    finally:
        core._active.reset(token)
    assert claim.side_effect is None


async def test_lease_renewal_extends_and_survives_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core, "RENEW_SECONDS", 0.0)
    update_one = AsyncMock(
        side_effect=[OSError("blip"), None, asyncio.CancelledError()]
    )
    claim = make_claim(22)
    with (
        patch.object(
            core.Store, "collection", return_value=MagicMock(update_one=update_one)
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await core._renew(claim)
    assert update_one.await_count == 3


async def test_unrecorded_outcome_is_logged_and_left_to_recovery(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger("apps.bots.runtime.inbox"), "disabled", False)
    claim = make_claim(23)
    with (
        patch.object(core, "_done", AsyncMock(side_effect=OSError("mongo"))),
        caplog.at_level(logging.ERROR),
    ):
        await core.run(claim, AsyncMock())
    assert "could not record the outcome of bale update" in caplog.text
    assert claim.key not in core._running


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
    assert 'mirza_bot_inbox_updates{platform="bale",state="processing"} 2' in text
    assert 'mirza_bot_inbox_updates{platform="bale",state="received"} 0' in text
    assert 'mirza_bot_inbox_oldest_unprocessed_age_seconds{platform="bale"} 600' in text
    assert "mirza_bot_bale_last_poll_success_timestamp_seconds 1234" in text

    await bale_inbox.collection().delete_many({})
    await bale_inbox.refresh_metrics(now=1600.0)
    zero = 'mirza_bot_inbox_oldest_unprocessed_age_seconds{platform="bale"} 0'
    assert zero in REGISTRY.render()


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


async def test_connection_error_while_storing_keeps_the_offset() -> None:
    from pymongo.errors import AutoReconnect

    from apps.bots.common.models import BaleInboxUpdate

    bot = FakeBale([make_update(60)])
    with patch.object(
        BaleInboxUpdate, "insert", AsyncMock(side_effect=AutoReconnect("down"))
    ):
        await poller._poll_once(bot)
    assert bot.last_update_id is None  # Bale sends it again


async def test_update_that_cannot_be_stored_is_failed_and_skipped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bson.errors import InvalidDocument

    monkeypatch.setattr(logging.getLogger(bale_inbox.__name__), "disabled", False)
    real_insert = bale_inbox.BaleInboxUpdate.insert

    async def insert(self: object, *args: object, **kwargs: object) -> object:
        if self.payload:  # type: ignore[attr-defined]
            raise InvalidDocument("cannot encode object")
        return await real_insert(self, *args, **kwargs)

    handler = Recorder()
    bot = FakeBale([make_update(61), make_update(62)])
    with (
        patch.object(bale_inbox.BaleInboxUpdate, "insert", insert),
        patch("apps.bots.bale.handler.handle_bale_update", handler),
        caplog.at_level(logging.WARNING),
    ):
        await poller._poll_once(bot)
        await settle()
    assert bot.last_update_id == 62  # intake moves on
    assert handler.calls == []
    stored = await row(61)
    assert stored is not None
    assert stored["state"] == "failed"
    assert stored["failure_reason"].startswith("unstorable: InvalidDocument")
    assert "cannot be stored even after sanitizing" in caplog.text


def test_sanitize_makes_payloads_storable() -> None:
    payload = {"text": "a\ud83db", "n": 2**70, "ok": [1, True, None], "\ud800": "k"}
    clean = bale_inbox.sanitize(payload)
    assert clean == {
        "text": "a�b",
        "n": str(2**70),
        "ok": [1, True, None],
        "�": "k",
    }
    assert bale_inbox.sanitize("😀 ok") == "😀 ok"


def test_loop_errors_are_logged_once_a_minute(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log = logging.getLogger("tests.throttle")
    with caplog.at_level(logging.DEBUG, logger="tests.throttle"):
        core.log_error_throttled(log, "k", "mongo down", exc_info=False)
        core.log_error_throttled(log, "k", "mongo down", exc_info=False)
        core._last_error_log["k"] -= core.ERROR_LOG_INTERVAL_SECONDS + 1
        core.log_error_throttled(log, "k", "mongo down", exc_info=False)
    levels = [r.levelno for r in caplog.records if r.name == "tests.throttle"]
    assert levels == [logging.ERROR, logging.DEBUG, logging.ERROR]


# ----------------------------------------- adversarial review repros (PR #19)


async def test_one_unstorable_update_does_not_stall_all_bale_intake() -> None:
    """Skip past an update BSON cannot encode (a lone UTF-16 surrogate)."""
    queue: list[object] = [make_update(30, text="\ud83d"), make_update(31, "hello")]
    handler = Recorder()
    bot = FakeBale(queue)
    with patch("apps.bots.bale.handler.handle_bale_update", handler):
        for _ in range(5):
            await poller._poll_once(bot)
            await settle()
        # A later, perfectly normal message from another user:
        queue.append(make_update(32, "anyone there?"))
        for _ in range(5):
            await poller._poll_once(bot)
            await settle()

    assert 32 in handler.calls, (
        f"intake stalled: offset={bot.last_update_id} handled={handler.calls}"
    )


async def test_reply_document_send_marks_the_update() -> None:
    """Mark the raw sendDocument of send_document(reply_to=...) too."""
    from apps.bots.bale.renderer import BaleEventRenderer

    sent: list[str] = []

    async def fake_request(token: str, url: str, **_kw: object) -> dict:
        sent.append(url)
        return {"message_id": 900, "date": 0, "chat": {"id": 42, "type": "private"}}

    gate = asyncio.Event()
    calls: list[int] = []

    async def convert_callback(payload: dict, bot_name: str) -> None:
        calls.append(1)
        renderer = BaleEventRenderer(SimpleNamespace(token="1" * 46))
        await renderer.send_document(
            42, file_data=b"docx", file_name="r.docx", caption="Word", reply_to=7
        )
        if len(calls) == 1:
            await gate.wait()  # shutdown drain cuts it right after the upload

    queue: list[object] = [make_update(40)]
    with (
        patch("apps.bots.bale.handler.handle_bale_update", convert_callback),
        patch("telebot.asyncio_helper._process_request", fake_request),
    ):
        bot = FakeBale(queue)
        await poller._poll_once(bot)
        await settle()
        await poller._poll_once(bot)
        await background.drain_tasks(
            set(poller._background_tasks), within=0.0, label="in-flight Bale updates"
        )
        bot = restart(queue)
        await poller._poll_once(bot)
        await settle()

    stored = await row(40)
    assert sent == ["sendDocument"], (
        f"sent {len(sent)}x; side_effect={stored and stored.get('side_effect')}"
    )


async def test_update_that_kills_the_process_is_not_replayed_forever(
    expire_leases: None,
) -> None:
    """Stop replaying an update whose every run kills the process."""
    queue: list[object] = [make_update(50)]
    calls: list[int] = []
    never = asyncio.Event()

    async def crashes(payload: dict, bot_name: str) -> None:
        calls.append(1)
        await never.wait()  # the process dies here; nothing is recorded

    abandoned: set[asyncio.Task] = set()
    with patch("apps.bots.bale.handler.handle_bale_update", crashes):
        bot = FakeBale(queue)
        for _ in range(8):  # eight container restarts
            await poller._poll_once(bot)
            await settle()
            abandoned |= set(poller._background_tasks)
            poller._background_tasks.clear()
            bot = restart(queue)
    for task in abandoned:
        task.cancel()

    stored = await row(50)
    assert len(calls) <= core.MAX_ATTEMPTS, (
        f"re-run {len(calls)}x, attempts={stored['attempts']}, state={stored['state']}"
    )


# ------------------------------------------ adversarial review repros, round 2


def _broken_insert(exc: Exception) -> object:
    async def insert(self: object, *args: object, **kwargs: object) -> None:
        raise exc

    return insert


async def _outage_then_recovery(exc: Exception) -> tuple[list[int], int | None]:
    from apps.bots.common.models import BaleInboxUpdate

    queue: list[object] = [make_update(60), make_update(61)]
    handler = Recorder()
    bot = FakeBale(queue)
    with patch("apps.bots.bale.handler.handle_bale_update", handler):
        with patch.object(BaleInboxUpdate, "insert", _broken_insert(exc)):
            await poller._poll_once(bot)  # Mongo refuses every write
            await settle()
        for _ in range(3):  # Mongo is fine again
            await poller._poll_once(bot)
            await settle()
    return handler.calls, bot.last_update_id


async def test_disk_full_does_not_drop_the_batch() -> None:
    from pymongo.errors import WriteError

    calls, offset = await _outage_then_recovery(
        WriteError("No space left on device", code=14031)
    )
    assert sorted(calls) == [60, 61], f"lost: handled={calls} offset={offset}"


async def test_auth_failure_does_not_drop_the_batch() -> None:
    from pymongo.errors import OperationFailure

    calls, offset = await _outage_then_recovery(
        OperationFailure("not authorized on test_db to execute command", code=13)
    )
    assert sorted(calls) == [60, 61], f"lost: handled={calls} offset={offset}"


def test_sanitize_keeps_valid_text_byte_identical() -> None:
    samples = ["سلام دنیا 😀 👨‍👩‍👧 ‌ نیم‌فاصله", "a\x00b", "😀"]
    out = [bale_inbox.sanitize(s) for s in samples]
    assert out[0] == samples[0]
    assert out[1] == samples[1]
    assert out[2] == "😀"  # an escaped pair joins up, not two U+FFFD
    assert bale_inbox.sanitize("x\ud83dy") == "x�y"


async def test_failed_row_that_cannot_be_stored_either_holds_the_offset() -> None:
    from bson.errors import InvalidDocument
    from pymongo.errors import WriteError

    async def insert(self: object, *args: object, **kwargs: object) -> None:
        if self.payload:  # type: ignore[attr-defined]
            raise InvalidDocument("cannot encode object")
        raise WriteError("No space left on device", code=14031)  # Mongo itself

    bot = FakeBale([make_update(63)])
    with patch.object(bale_inbox.BaleInboxUpdate, "insert", insert):
        await poller._poll_once(bot)
    assert bot.last_update_id is None


# ------------------------------------------- progress texts are not a reply


class FileRenderer:
    """Shared-handler renderer over the real Bale send wrapper (its marks)."""

    def __init__(self) -> None:
        from apps.bots.bale.bot import BaleBot

        self.bot = BaleBot.__new__(BaleBot)
        self.bot._client = AsyncMock()
        self.texts: list[str] = []
        self.downloads = 0
        self.edited = asyncio.Event()

    async def send_text(
        self, chat_id: int, body: str, reply_to: int | None = None
    ) -> object:
        await self.bot.send_message(chat_id, body, reply_to_message_id=reply_to)
        self.texts.append(body)
        return SimpleNamespace(message_id=6000)

    async def edit_message(self, chat_id: int, message_id: int, body: str) -> None:
        await self.bot.edit_message_text(body, chat_id, message_id)
        self.texts.append(body)
        self.edited.set()

    async def download_attached_file(self, event: object) -> tuple[bytes, str]:
        self.downloads += 1
        if self.downloads == 1:
            await asyncio.Event().wait()  # still downloading when it is cut
        return b"audio", "lecture.m4a"


def file_handler(renderer: FileRenderer) -> object:
    """Run the real file path (acknowledge, download, submit) for an update."""
    from apps.bots.common.events import FileRef, MessageEvent
    from apps.bots.common.handlers import messages

    async def handle(payload: dict, bot_name: str) -> None:
        event = MessageEvent(
            platform="bale",
            chat_id=42,
            message_id=payload["message"]["message_id"],
            content_type="audio",
            file=FileRef(file_id="f", file_name="lecture.m4a"),
        )
        await messages._handle_inbound_file(
            event,
            SimpleNamespace(renderer=renderer, bot_name=bot_name, bot_username="b"),
            usso_uid="u1",
            locale="fa",
            text_value="",
        )

    return handle


@pytest.fixture
def submissions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fast heartbeats, and a toolkit submission that only records itself."""
    from apps.ai import task_lifecycle
    from apps.bots.common import media_flow, progress_heartbeat

    made: list[str] = []

    async def submit(**kwargs: object) -> str:
        async with task_lifecycle.timed_submit("transcribe"):
            made.append(str(kwargs["file_name"]))
        return "task-1"

    monkeypatch.setattr(media_flow, "submit_file_bytes", submit)
    monkeypatch.setattr(
        progress_heartbeat,
        "Settings",
        SimpleNamespace(
            status_heartbeat_seconds=0.01, file_download_timeout_seconds=60
        ),
    )
    return made


async def test_file_cut_while_downloading_is_resumed_after_restart(
    submissions: list[str],
) -> None:
    """2026-12-25: a deploy cut a new user's first file; they never got a result."""
    queue: list[object] = [make_update(958)]
    renderer = FileRenderer()
    with patch("apps.bots.bale.handler.handle_bale_update", file_handler(renderer)):
        bot = FakeBale(queue)
        await poller._poll_once(bot)
        # Both progress texts went out: the acknowledgement and a heartbeat.
        await asyncio.wait_for(renderer.edited.wait(), timeout=5)
        await background.drain_tasks(
            set(poller._background_tasks), within=0.0, label="in-flight Bale updates"
        )
        assert submissions == []

        bot = restart(queue)
        await poller._poll_once(bot)
        await settle()

    assert renderer.downloads == 2
    assert submissions == ["lecture.m4a"]  # processed, and charged only once
    stored = await row(958)
    assert stored is not None
    assert stored["state"] == "done"
    assert stored["side_effect"] == "submit"


async def test_download_timeout_text_still_counts_as_a_reply(
    submissions: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The "send it again" text is a final answer: a re-run would contradict it."""
    from apps.bots.common import progress_heartbeat

    monkeypatch.setattr(
        progress_heartbeat.Settings, "file_download_timeout_seconds", 0.03
    )
    renderer = FileRenderer()
    with patch("apps.bots.bale.handler.handle_bale_update", file_handler(renderer)):
        await poller._poll_once(FakeBale([make_update(959)]))
        await asyncio.wait(set(poller._background_tasks), timeout=5)

    assert submissions == []
    stored = await row(959)
    assert stored is not None
    assert stored["state"] == "done"
    assert stored["side_effect"] == "reply"


async def test_progress_text_still_marks_work_that_cannot_be_replayed() -> None:
    """A cut button press cannot resume, so it must still be reported."""
    claim = make_claim(960)
    claim.replayable = False
    token = core._active.set(claim)
    try:
        with core.progress_text():
            await core.note_side_effect("reply")
    finally:
        core._active.reset(token)
    assert claim.side_effect == "reply"
