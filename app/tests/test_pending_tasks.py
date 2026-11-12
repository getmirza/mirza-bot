"""Tests for apps.ai.pending_tasks (Redis-backed async task store)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from apps.ai import pending_tasks


class FakeRedisPipeline:
    """Mimics redis.asyncio.client.Pipeline — methods are sync (queue commands)."""

    def __init__(self, fake: FakeRedis) -> None:
        self._fake = fake
        self._commands: list[tuple[str, tuple, dict]] = []

    async def __aenter__(self) -> FakeRedisPipeline:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    def hset(
        self,
        name: str,
        key: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        self._commands.append(
            ("hset", (name,), {"key": key, "value": value, "mapping": mapping})
        )

    def expire(self, name: str, time: int) -> None:
        self._commands.append(("expire", (name,), {"time": time}))

    def sadd(self, name: str, member: str) -> None:
        self._commands.append(("sadd", (name,), {"member": member}))

    def delete(self, *names: str) -> None:
        self._commands.append(("delete", names, {}))

    def srem(self, name: str, member: str) -> None:
        self._commands.append(("srem", (name,), {"member": member}))

    async def execute(self) -> None:
        for cmd, args, kwargs in self._commands:
            method = getattr(self._fake, cmd)
            await method(*args, **kwargs)


class FakeRedis:
    """In-memory Redis replacement for pending_tasks tests."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.expirations: dict[str, int] = {}
        self.strings: dict[str, str] = {}

    def pipeline(self, transaction: bool = True) -> FakeRedisPipeline:
        return FakeRedisPipeline(self)

    async def hset(
        self,
        name: str,
        key: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        # Real HSET updates only the given fields, it doesn't replace the
        # whole hash -- merge here too, or a partial update (e.g. just
        # recording a progress timestamp) would silently wipe every other
        # field already on the task.
        self.data.setdefault(name, {})
        if mapping:
            self.data[name].update(mapping)
        if key is not None and value is not None:
            self.data[name][key] = value

    async def hgetall(self, name: str) -> dict[str, str]:
        return self.data.get(name, {})

    async def expire(self, name: str, time: int) -> None:
        self.expirations[name] = time

    async def sadd(self, name: str, member: str) -> None:
        if name not in self.sets:
            self.sets[name] = set()
        self.sets[name].add(member)

    async def srem(self, name: str, member: str) -> None:
        if name in self.sets:
            self.sets[name].discard(member)

    async def smembers(self, name: str) -> set[str]:
        return self.sets.get(name, set())

    async def delete(self, *names: str) -> None:
        for name in names:
            self.data.pop(name, None)
            self.sets.pop(name, None)
            self.expirations.pop(name, None)

    async def set(
        self,
        name: str,
        value: str,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool | None:
        """Mimics SET NX -- returns True if set, None if nx blocked it."""
        if nx and name in self.strings:
            return None
        self.strings[name] = value
        if ex is not None:
            self.expirations[name] = ex
        return True


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


pytestmark = pytest.mark.usefixtures("_patch_redis")


@pytest.fixture
def _patch_redis(fake_redis: FakeRedis) -> None:
    with patch("apps.ai.pending_tasks.get_redis", return_value=fake_redis):
        yield


class TestPendingTasks:
    @pytest.mark.asyncio
    async def test_add_creates_task_in_redis(self, fake_redis: FakeRedis) -> None:
        await pending_tasks.add(
            task_uid="task-1",
            task_type="ocr",
            user_id="user-1",
            meta_data={"chat_id": 100, "bot_name": "test_bot"},
        )

        key = "pending_task:task-1"
        assert key in fake_redis.data
        assert fake_redis.data[key]["task_uid"] == "task-1"
        assert fake_redis.data[key]["task_type"] == "ocr"
        assert fake_redis.data[key]["user_id"] == "user-1"

    @pytest.mark.asyncio
    async def test_add_without_meta(self, fake_redis: FakeRedis) -> None:
        await pending_tasks.add(
            task_uid="task-2", task_type="transcribe", user_id="user-2"
        )

        data = fake_redis.data["pending_task:task-2"]
        assert data["meta_data"] == "null"

    @pytest.mark.asyncio
    async def test_add_indexes_task(self, fake_redis: FakeRedis) -> None:
        await pending_tasks.add("task-3", "ocr", "user-3")
        assert "task-3" in fake_redis.sets["pending_tasks:index"]

    @pytest.mark.asyncio
    async def test_add_sets_expiration(self, fake_redis: FakeRedis) -> None:
        await pending_tasks.add("task-4", "ocr", "user-4")
        assert "pending_task:task-4" in fake_redis.expirations

    @pytest.mark.asyncio
    async def test_get_returns_task(self) -> None:
        await pending_tasks.add("task-5", "ocr", "user-5", {"chat_id": 200})
        result = await pending_tasks.get("task-5")

        assert result is not None
        assert result["task_uid"] == "task-5"
        assert result["meta_data"] == {"chat_id": 200, "task_attempt": 1}

    @pytest.mark.asyncio
    async def test_get_returns_none_for_missing(self) -> None:
        assert await pending_tasks.get("nonexistent") is None

    @pytest.mark.asyncio
    async def test_mark_progress_notified_preserves_other_fields(
        self, fake_redis: FakeRedis
    ) -> None:
        """A progress-ping timestamp must merge into the hash, not replace it."""
        await pending_tasks.add("task-6", "transcribe", "user-6", {"chat_id": 300})

        await pending_tasks.mark_progress_notified("task-6", 12345.0)

        result = await pending_tasks.get("task-6")
        assert result is not None
        assert result["last_progress_notified_at"] == pytest.approx(12345.0)
        assert result["task_uid"] == "task-6"
        assert result["meta_data"] == {"chat_id": 300, "task_attempt": 1}

    @pytest.mark.asyncio
    async def test_remove_deletes_task(self, fake_redis: FakeRedis) -> None:
        await pending_tasks.add("task-6", "transcribe", "user-6")
        await pending_tasks.remove("task-6")

        assert "pending_task:task-6" not in fake_redis.data
        assert "task-6" not in fake_redis.sets.get("pending_tasks:index", set())

    @pytest.mark.asyncio
    async def test_all_pending_returns_active_tasks(
        self, fake_redis: FakeRedis
    ) -> None:
        await pending_tasks.add("t1", "ocr", "u1")
        await pending_tasks.add("t2", "transcribe", "u2")

        tasks = await pending_tasks.all_pending()

        assert len(tasks) == 2
        uids = {t["task_uid"] for t in tasks}
        assert uids == {"t1", "t2"}

    @pytest.mark.asyncio
    async def test_all_pending_returns_empty_when_no_tasks(self) -> None:
        assert await pending_tasks.all_pending() == []

    @pytest.mark.asyncio
    async def test_all_pending_cleans_stale_index(self, fake_redis: FakeRedis) -> None:
        # Add a task, then manually delete its data (simulating expiration).
        # Since the durable delivery ledger (aea7310), the expired Redis copy
        # must not drop the task: it comes back from the ledger, and only the
        # stale Redis index entry is cleaned.
        await pending_tasks.add("stale", "ocr", "u1")
        fake_redis.data.pop("pending_task:stale")

        tasks = await pending_tasks.all_pending()
        assert [t["task_uid"] for t in tasks] == ["stale"]
        assert "stale" not in fake_redis.sets.get("pending_tasks:index", set())

    @pytest.mark.asyncio
    async def test_all_pending_handles_set_missing(self, fake_redis: FakeRedis) -> None:
        fake_redis.sets.pop("pending_tasks:index", None)
        assert await pending_tasks.all_pending() == []

    @pytest.mark.asyncio
    async def test_touch_refreshes_expiration(self, fake_redis: FakeRedis) -> None:
        """
        Regression check.

        A large document can legitimately take hours -- touch() lets the
        poller keep a still-processing task's Redis entry alive instead
        of it expiring out from under an in-progress job.
        """
        await pending_tasks.add("task-7", "ocr", "user-7")
        fake_redis.expirations["pending_task:task-7"] = 1  # simulate near-expiry

        await pending_tasks.touch("task-7")

        assert (
            fake_redis.expirations["pending_task:task-7"]
            == pending_tasks._DEFAULT_TTL
        )

    @pytest.mark.asyncio
    async def test_touch_on_missing_task_does_not_raise(self) -> None:
        await pending_tasks.touch("does-not-exist")

    @pytest.mark.asyncio
    async def test_claim_delivery_first_caller_wins(self) -> None:
        assert await pending_tasks.claim_delivery("task-8") is True

    @pytest.mark.asyncio
    async def test_claim_delivery_second_caller_loses(self) -> None:
        """
        A second caller for the same task must not also claim it.

        This is the actual duplicate-delivery guard: the webhook and the
        poller can both notice the same completed task; only one may win.
        """
        assert await pending_tasks.claim_delivery("task-9") is True
        assert await pending_tasks.claim_delivery("task-9") is False

    @pytest.mark.asyncio
    async def test_claim_delivery_different_tasks_both_win(self) -> None:
        assert await pending_tasks.claim_delivery("task-10a") is True
        assert await pending_tasks.claim_delivery("task-10b") is True


@pytest.mark.asyncio
async def test_claim_delivery_true_when_redis_unconfigured() -> None:
    """Without Redis configured, dedup is a no-op -- every caller proceeds."""
    with patch("apps.ai.pending_tasks.get_redis", return_value=None):
        assert await pending_tasks.claim_delivery("task-x") is True


@pytest.mark.asyncio
async def test_add_keeps_durable_record_when_redis_unconfigured() -> None:
    """Without Redis the task is still tracked in the durable ledger (aea7310)."""
    with patch("apps.ai.pending_tasks.get_redis", return_value=None):
        await pending_tasks.add("task-x", "ocr", "user-x")
        task = await pending_tasks.get("task-x")
    assert task is not None
    assert task["task_uid"] == "task-x"
    assert task["user_id"] == "user-x"
