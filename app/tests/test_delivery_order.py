"""A voice reply waits for the earlier voice tasks of the same chat."""

from __future__ import annotations

import pytest

from apps.ai import delivery_order


def _record(task_type="transcribe", submitted_at=100.0, chat_id="c1"):
    return {
        "task_type": task_type,
        "submitted_at": submitted_at,
        "meta_data": {"chat_id": chat_id},
    }


@pytest.mark.asyncio
async def test_waits_until_earlier_task_is_done(monkeypatch):
    counts = iter([2, 1, 0])
    calls = []

    async def fake(task_uid, record):
        calls.append(task_uid)
        return next(counts)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(delivery_order, "_earlier_pending", fake)
    monkeypatch.setattr(delivery_order.asyncio, "sleep", no_sleep)
    await delivery_order.wait_for_earlier("t2", _record())
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_other_task_types_do_not_wait(monkeypatch):
    async def fake(task_uid, record):
        raise AssertionError("must not check")

    monkeypatch.setattr(delivery_order, "_earlier_pending", fake)
    await delivery_order.wait_for_earlier("t", _record(task_type="ocr"))


@pytest.mark.asyncio
async def test_wait_is_capped(monkeypatch):
    async def fake(task_uid, record):
        return 1

    async def no_sleep(_):
        return None

    ticks = iter([0.0, 1.0, 999.0])

    class Clock:
        monotonic = staticmethod(lambda: next(ticks))

    monkeypatch.setattr(delivery_order, "_earlier_pending", fake)
    monkeypatch.setattr(delivery_order.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(delivery_order, "time", Clock)
    await delivery_order.wait_for_earlier("t", _record())


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    async def to_list(self, length=None):
        return self.rows


def _col(rows, seen):
    class Col:
        def find(self, query, projection=None):
            seen.update(query)
            return _Rows(rows)

    return Col()


def _row(media_id, submitted_at):
    return {
        "submitted_at": submitted_at,
        "meta_data": {"media_message_id": media_id},
    }


def _mine(media_id, submitted_at):
    rec = _record(submitted_at=submitted_at)
    rec["meta_data"]["media_message_id"] = media_id
    return rec


@pytest.mark.asyncio
async def test_query_filters_same_chat_pending_and_retry(monkeypatch):
    seen = {}
    from apps.ai import delivery_ledger

    monkeypatch.setattr(delivery_ledger, "collection", lambda: _col([], seen))
    assert await delivery_order._earlier_pending("t2", _record()) == 0
    assert seen["meta_data.chat_id"] == "c1"
    assert set(seen["delivery_state"]["$in"]) == {"pending", "retry"}
    # Later submissions must be inside the window: upload end is not send order.
    assert seen["submitted_at"]["$lt"] > 100.0
    assert seen["submitted_at"]["$gt"] < 100.0


@pytest.mark.asyncio
async def test_reply_id_wins_over_replied_voice_id(monkeypatch):
    from apps.ai import delivery_ledger

    row = {
        "submitted_at": 50.0,
        "meta_data": {"reply_to_message_id": 16184, "media_message_id": "16184"},
    }
    mine = _mine("100", 60.0)  # replies to an old voice (id 100)
    mine["meta_data"]["reply_to_message_id"] = 16186
    monkeypatch.setattr(delivery_ledger, "collection", lambda: _col([row], {}))
    assert await delivery_order._earlier_pending("t", mine) == 1


@pytest.mark.asyncio
async def test_long_voice_sent_first_blocks_short_voice_sent_second(monkeypatch):
    """
    The real case: the short file uploads first, so its submit time is earlier.

    The long file was sent first, so its message id is smaller.
    """
    from apps.ai import delivery_ledger

    long_row = _row("16184", 100.273)
    short_row = _row("16185", 100.015)
    seen = {}
    # The short one asks: the long one (sent first) is pending -> must wait.
    monkeypatch.setattr(delivery_ledger, "collection", lambda: _col([long_row], seen))
    assert await delivery_order._earlier_pending("short", _mine("16185", 100.015)) == 1
    # The long one asks: the short one (sent second) must not block it.
    monkeypatch.setattr(delivery_ledger, "collection", lambda: _col([short_row], seen))
    assert await delivery_order._earlier_pending("long", _mine("16184", 100.273)) == 0


@pytest.mark.asyncio
async def test_message_ids_compare_as_numbers(monkeypatch):
    from apps.ai import delivery_ledger

    monkeypatch.setattr(
        delivery_ledger, "collection", lambda: _col([_row("10000", 1.0)], {})
    )
    # 10000 was sent after 9999; as text it would sort before it.
    assert await delivery_order._earlier_pending("t", _mine("9999", 2.0)) == 0


@pytest.mark.asyncio
async def test_without_message_ids_falls_back_to_submit_time(monkeypatch):
    from apps.ai import delivery_ledger

    rows = [_row(None, 90.0), _row(None, 120.0)]
    monkeypatch.setattr(delivery_ledger, "collection", lambda: _col(rows, {}))
    assert await delivery_order._earlier_pending("t", _mine(None, 100.0)) == 1


class FakeRedis:
    def __init__(self):
        self.d = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.d:
            return None
        self.d[key] = value
        return True

    async def get(self, key):
        return self.d.get(key)


@pytest.mark.asyncio
async def test_poller_skips_then_gives_up_at_cap(monkeypatch):
    async def pending(task_uid, record):
        return 1

    redis = FakeRedis()
    now = [1000.0]

    class Clock:
        time = staticmethod(lambda: now[0])

    monkeypatch.setattr(delivery_order, "_earlier_pending", pending)
    monkeypatch.setattr(delivery_order, "get_redis", lambda: redis)
    monkeypatch.setattr(delivery_order, "time", Clock)
    assert await delivery_order.hold_for_poller("t", _record()) is True
    now[0] += 60
    assert await delivery_order.hold_for_poller("t", _record()) is True
    now[0] += 200
    assert await delivery_order.hold_for_poller("t", _record()) is False


@pytest.mark.asyncio
async def test_poller_does_not_hold_when_nothing_earlier(monkeypatch):
    async def pending(task_uid, record):
        return 0

    monkeypatch.setattr(delivery_order, "_earlier_pending", pending)
    monkeypatch.setattr(delivery_order, "get_redis", lambda: FakeRedis())
    assert await delivery_order.hold_for_poller("t", _record()) is False


@pytest.mark.asyncio
async def test_held_poll_delivery_keeps_task_pending():
    from unittest.mock import AsyncMock, patch

    from apps.ai import task_poller

    data = {"result": "text"}
    task = {"task_uid": "t", "task_type": "transcribe", "meta_data": {}}
    remove = AsyncMock()
    with (
        patch(
            "apps.ai.routes._deliver_result",
            AsyncMock(side_effect=delivery_order.DeliveryHeld("t")),
        ),
        patch("apps.ai.pending_tasks.remove", remove),
        pytest.raises(delivery_order.DeliveryHeld),
    ):
        await task_poller._handle_poll_completed(task, data, "Transcribe", "voice")
    remove.assert_not_called()
