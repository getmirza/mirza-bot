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


@pytest.mark.asyncio
async def test_query_filters_same_chat_and_earlier(monkeypatch):
    seen = {}

    class Col:
        async def count_documents(self, query):
            seen.update(query)
            return 0

    from apps.ai import delivery_ledger

    monkeypatch.setattr(delivery_ledger, "collection", lambda: Col())
    n = await delivery_order._earlier_pending("t2", _record(submitted_at=100.0))
    assert n == 0
    assert seen["meta_data.chat_id"] == "c1"
    assert seen["submitted_at"]["$lt"] == pytest.approx(100.0)
    assert "pending" in seen["delivery_state"]["$in"]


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


@pytest.mark.asyncio
async def test_retry_state_counts_as_earlier(monkeypatch):
    seen = {}

    class Col:
        async def count_documents(self, query):
            seen.update(query)
            return 0

    from apps.ai import delivery_ledger

    monkeypatch.setattr(delivery_ledger, "collection", lambda: Col())
    await delivery_order._earlier_pending("t2", _record())
    assert "retry" in seen["delivery_state"]["$in"]
