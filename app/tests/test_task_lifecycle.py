"""End-to-end task timing: success, failure, retry, duplicates, chains, gaps."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.ai import clients, task_lifecycle, task_poller
from apps.ai.routes import TaskWebhookPayload, _deliver_result
from apps.bots.common import handler
from apps.bots.common.delivery_types import DeliveryOutcome
from utils.prom import CONTENT_TYPE, REGISTRY, Counter, Histogram, Registry

L = task_lifecycle
SECRET_TEXT = "private message the user typed"


class FakeRedis:
    """Hash-only Redis double (hset/hsetnx/expire) shared by the timeline."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttl: dict[str, int] = {}

    async def hset(self, key: str, mapping: dict[str, str]) -> None:
        self.hashes.setdefault(key, {}).update(mapping)

    async def hsetnx(self, key: str, field: str, value: str) -> int:
        row = self.hashes.setdefault(key, {})
        if field in row:
            return 0
        row[field] = value
        return 1

    async def expire(self, key: str, seconds: int) -> None:
        self.ttl[key] = seconds

    def timeline(self, uid: str) -> dict[str, str]:
        return self.hashes[f"{L.TIMELINE_PREFIX}{uid}"]


@pytest.fixture(autouse=True)
def fresh_metrics() -> Iterator[None]:
    REGISTRY.clear()
    yield
    REGISTRY.clear()


@pytest.fixture
def redis() -> Iterator[FakeRedis]:
    fake = FakeRedis()
    with patch.object(L, "_redis", return_value=fake):
        yield fake


@pytest.fixture
def claims() -> Iterator[set[str]]:
    """Stateful stand-in for the Redis SET NX delivery claim."""
    claimed: set[str] = set()

    async def claim(uid: str) -> bool:
        if uid in claimed:
            return False
        claimed.add(uid)
        return True

    with patch("apps.ai.pending_tasks.claim_delivery", claim):
        yield claimed


def meta_for(ingress_ago: float = 5.0, **extra: object) -> dict:
    return {
        "chat_id": 100,
        "bot_name": "test_bot",
        "message_id": 55,
        "user_id": "u1",
        "trace_id": "0192f3a4-5b6c-7d8e-9f01-23456789abcd",
        "ingress_at": time.time() - ingress_ago,
        "text": SECRET_TEXT,
        **extra,
    }


@contextlib.contextmanager
def delivery_env(
    meta: dict,
    *,
    message_id: int | None = 77,
    renderer: AsyncMock | None = None,
    deliver: AsyncMock | None = None,
) -> Iterator[AsyncMock]:
    renderer = renderer or AsyncMock()
    deliver = deliver or AsyncMock(return_value=DeliveryOutcome(message_id=message_id))
    with (
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.routes.deliver_md_result", deliver),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value={"meta_data": meta})),
    ):
        yield renderer


def terminal(task_type: str, outcome: str, source: str) -> float:
    return L.TERMINAL_TOTAL.value(task_type=task_type, outcome=outcome, source=source)


async def test_success_via_webhook_records_e2e_and_timeline(redis: FakeRedis, claims: set[str]) -> None:
    payload = TaskWebhookPayload(uid="ocr-1", task_status="completed", result="text")
    with delivery_env(meta_for(5.0)):
        await _deliver_result(payload, "document")

    assert terminal("ocr", "delivered", "webhook") == 1
    assert L.E2E_SECONDS.count(task_type="ocr", outcome="delivered", source="webhook") == 1
    assert 4.5 < L.E2E_SECONDS.total(task_type="ocr", outcome="delivered", source="webhook") < 8
    assert L.STAGE_SECONDS.count(task_type="ocr", stage="webhook_delivery", outcome="delivered") == 1
    row = redis.timeline("ocr-1")
    assert row["terminal_outcome"] == "delivered"
    assert row["terminal_source"] == "webhook"
    assert row["terminal_utc"].endswith("+00:00")


async def test_failure_notice_accepted_vs_not_accepted(redis: FakeRedis, claims: set[str]) -> None:
    ok = TaskWebhookPayload(uid="tr-1", task_status="error", task_report="boom")
    with delivery_env(meta_for(3.0)):
        await _deliver_result(ok, "voice")
    assert terminal("transcribe", "failed_notified", "webhook") == 1
    assert L.E2E_SECONDS.count(task_type="transcribe", outcome="failed_notified", source="webhook") == 1

    bad = TaskWebhookPayload(uid="tr-2", task_status="error", task_report="boom")
    renderer = AsyncMock()
    renderer.edit_message.side_effect = RuntimeError("messenger down")
    with delivery_env(meta_for(3.0), renderer=renderer):
        await _deliver_result(bad, "voice")
    assert terminal("transcribe", "failed_unnotified", "webhook") == 1
    assert L.E2E_SECONDS.count(task_type="transcribe", outcome="failed_unnotified", source="webhook") == 0


async def test_retry_starts_new_attempt_and_new_ingress(redis: FakeRedis) -> None:
    old = meta_for(600.0, task_attempt=1)
    retry = dict(old)
    with L.ingress_scope() as now:
        L.stamp_submission(retry, replay=True)
    assert retry["task_attempt"] == 2
    assert retry["ingress_at"] == now
    assert old["task_attempt"] == 1

    await L.record_submission("ocr-new", "ocr", retry)
    row = redis.timeline("ocr-new")
    assert (row["attempt"], row["task_uid"], row["trace_id"]) == ("2", "ocr-new", old["trace_id"])
    assert row["ingress_utc"].endswith("+00:00") and row["submitted_utc"].endswith("+00:00")
    assert redis.ttl[f"{L.TIMELINE_PREFIX}ocr-new"] == L.TIMELINE_TTL


async def test_duplicate_callback_counts_once(redis: FakeRedis, claims: set[str]) -> None:
    payload = TaskWebhookPayload(uid="ocr-d", task_status="completed", result="text")
    deliver = AsyncMock(return_value=DeliveryOutcome(message_id=1))
    with delivery_env(meta_for(), deliver=deliver):
        await _deliver_result(payload, "document")  # webhook
        await _deliver_result(payload, "document", source="poll")  # poller races
    assert deliver.await_count == 1
    assert terminal("ocr", "delivered", "webhook") == 1
    assert terminal("ocr", "delivered", "poll") == 0
    assert L.DUPLICATE_TOTAL.value(task_type="ocr", source="poll") == 1


async def test_outcome_claim_is_idempotent_when_delivery_claim_fails_open(redis: FakeRedis) -> None:
    payload = TaskWebhookPayload(uid="ocr-r", task_status="completed", result="text")
    with delivery_env(meta_for()), patch("apps.ai.pending_tasks.claim_delivery", AsyncMock(return_value=True)):
        await _deliver_result(payload, "document")
        await _deliver_result(payload, "document")
    assert sum(L.TERMINAL_TOTAL.value(task_type="ocr", outcome="delivered", source=s) for s in L.SOURCES) == 1
    assert L.DUPLICATE_TOTAL.value(task_type="ocr", source="webhook") == 1
    assert L.E2E_SECONDS.count(task_type="ocr", outcome="delivered", source="webhook") == 1


async def test_chained_task_keeps_original_ingress(redis: FakeRedis, claims: set[str]) -> None:
    parent_meta = meta_for(40.0)
    long_voice = TaskWebhookPayload(uid="tr-p", task_status="completed", result="transcript")
    child_meta: dict = {}

    async def run_promptic(**kwargs: object) -> dict:
        child_meta.update(kwargs["meta_data"])  # type: ignore[arg-type]
        return {"uid": "pr-c"}

    with (
        delivery_env(parent_meta),
        patch("apps.bots.common.auto_structure.should_auto_structure_voice", return_value=True),
        patch("apps.bots.common.auto_structure.audio_duration_seconds", return_value=900),
        patch("apps.bots.common.auto_structure.structured_notes_text", return_value=""),
        patch("apps.bots.common.actions.run_promptic_action", run_promptic),
    ):
        await _deliver_result(long_voice, "voice")

    assert terminal("transcribe", "chained", "webhook") == 1
    assert L.E2E_SECONDS.count(task_type="transcribe", outcome="chained", source="webhook") == 0
    assert child_meta["ingress_at"] == parent_meta["ingress_at"]
    assert child_meta["task_uid"] == "tr-p"

    await L.record_submission("pr-c", "promptic", child_meta)
    assert redis.timeline("pr-c")["parent_task_uid"] == "tr-p"

    child = TaskWebhookPayload(uid="pr-c", task_status="completed", result="notes")
    with delivery_env(child_meta):
        await _deliver_result(child, "promptic")
    assert terminal("promptic", "delivered", "webhook") == 1
    assert 39 < L.E2E_SECONDS.total(task_type="promptic", outcome="delivered", source="webhook") < 45


async def test_missing_final_delivery_is_not_a_success(redis: FakeRedis, claims: set[str]) -> None:
    payload = TaskWebhookPayload(uid="ocr-m", task_status="completed", result="text")
    with delivery_env(meta_for(), message_id=None):  # messenger gave no message id
        await _deliver_result(payload, "document")
    assert terminal("ocr", "delivery_missing", "webhook") == 1
    assert terminal("ocr", "delivered", "webhook") == 0
    assert L.E2E_SECONDS.count(task_type="ocr", outcome="delivery_missing", source="webhook") == 0

    boom = AsyncMock(side_effect=RuntimeError("send failed"))
    crash = TaskWebhookPayload(uid="ocr-x", task_status="completed", result="text")
    # A failed send is recorded in the delivery ledger and counted, not raised:
    # the webhook must still answer and recovery retries from the ledger.
    with delivery_env(meta_for(), deliver=boom):
        await _deliver_result(crash, "document")
    assert terminal("ocr", "delivery_error", "webhook") == 1


async def test_poll_recovery_measures_from_toolkit_end(redis: FakeRedis, claims: set[str]) -> None:
    ended = time.time() - 12
    iso = L.utc_iso(ended)
    task = {"task_uid": "ocr-p", "task_type": "ocr", "meta_data": meta_for(30.0)}
    with delivery_env(task["meta_data"]):
        await task_poller._handle_poll_completed(task, {"result": "text", "task_end_at": iso}, "OCR", "document")
    assert terminal("ocr", "delivered", "poll") == 1
    assert 11 < L.STAGE_SECONDS.total(task_type="ocr", stage="poll_recovery", outcome="delivered") < 16
    assert L.STAGE_SECONDS.count(task_type="ocr", stage="webhook_delivery", outcome="delivered") == 0

    task2 = {"task_uid": "ocr-q", "task_type": "ocr", "meta_data": meta_for(30.0)}
    with delivery_env(task2["meta_data"]):
        await task_poller._handle_poll_completed(task2, {"result": "text"}, "OCR", "document")
    assert L.GAPS_TOTAL.value(reason="no_task_end") == 1


async def test_poller_timeout_and_pending_gauges(redis: FakeRedis) -> None:
    now = time.time()
    tasks = [
        {"task_uid": "a", "task_type": "ocr", "submitted_at": now - 100},
        {"task_uid": "b", "task_type": "ocr", "submitted_at": now - 10},
    ]
    L.observe_pending(tasks, now)
    assert L.PENDING.value(task_type="ocr") == 2
    assert 99 < L.OLDEST_PENDING.value(task_type="ocr") < 101
    assert L.PENDING.value(task_type="promptic") == 0

    stale = {"task_uid": "ocr-t", "task_type": "ocr", "meta_data": {}, "submitted_at": now - 99999}
    with patch("apps.ai.pending_tasks.remove", AsyncMock()):
        await task_poller._notify_timeout(stale)
    assert terminal("ocr", "timeout", "poll") == 1


async def test_submit_timing_ok_and_error() -> None:
    client = MagicMock()
    resp = MagicMock()
    resp.json.return_value = {"uid": "t1"}
    client.post = AsyncMock(return_value=resp)

    @contextlib.asynccontextmanager
    async def fake_client():
        yield client

    with patch.object(clients, "toolkit_client", fake_client):
        await clients.OCRClient.submit("https://f.example/a.png", "u1", "https://h/")
        await clients.TranscribeClient.submit("https://f.example/a.ogg", "u1", "https://h/")
        resp.raise_for_status.side_effect = httpx.HTTPError("down")
        with pytest.raises(httpx.HTTPError):
            await clients.WebpageClient.submit("https://x.example", "u1", "https://h/")
    sc = L.STAGE_SECONDS.count
    assert sc(task_type="ocr", stage="submit", outcome="ok") == 1
    assert sc(task_type="transcribe", stage="submit", outcome="ok") == 1
    assert sc(task_type="webpage", stage="submit", outcome="error") == 1


async def test_blocking_promptic_is_not_a_task_submit() -> None:
    client = MagicMock()
    resp = MagicMock()
    resp.json.return_value = {"result": "x"}
    client.post = AsyncMock(return_value=resp)

    @contextlib.asynccontextmanager
    async def fake_client():
        yield client

    with patch.object(clients, "toolkit_client", fake_client):
        await clients.PrompticClient.execute("p", {"content": SECRET_TEXT}, blocking=True)
        await clients.PrompticClient.execute("p", {"content": SECRET_TEXT}, blocking=False)
    assert L.STAGE_SECONDS.count(task_type="promptic", stage="submit", outcome="ok") == 1


async def test_ingress_is_bound_by_every_entrypoint_wrapper() -> None:
    seen: list[float | None] = []

    async def probe() -> None:
        meta: dict = {}
        L.stamp_submission(meta)
        seen.append(meta.get("ingress_at"))

    await handler._traced(probe)()
    assert seen[0] is not None and abs(seen[0] - time.time()) < 5
    outside: dict = {}
    L.stamp_submission(outside)
    assert "ingress_at" not in outside


async def test_unmeasured_flows_do_not_emit() -> None:
    payload = TaskWebhookPayload(uid="x-1", task_status="completed", result="text")
    with delivery_env(meta_for()):
        await _deliver_result(payload, "conversation")  # not a measured content type
    assert "task_terminal_total{" not in REGISTRY.render()


async def test_blog_publish_is_untracked_not_success(redis: FakeRedis, claims: set[str]) -> None:
    payload = TaskWebhookPayload(uid="pr-b", task_status="completed", result="article")
    with delivery_env(meta_for(blog_publish=True)), patch(
        "apps.bots.blog_automation.finish_async_publish", AsyncMock()
    ):
        await _deliver_result(payload, "promptic")
    assert terminal("promptic", "untracked", "webhook") == 1
    assert terminal("promptic", "delivered", "webhook") == 0


async def test_timeline_store_failure_never_breaks_delivery(claims: set[str]) -> None:
    broken = MagicMock()
    broken.hset = AsyncMock(side_effect=ConnectionError("redis down"))
    broken.hsetnx = AsyncMock(side_effect=ConnectionError("redis down"))
    payload = TaskWebhookPayload(uid="ocr-b", task_status="completed", result="text")
    with patch.object(L, "_redis", return_value=broken), delivery_env(meta_for()):
        await _deliver_result(payload, "document")
        await L.record_submission("ocr-b", "ocr", meta_for())
    assert terminal("ocr", "delivered", "webhook") == 1
    assert L.GAPS_TOTAL.value(reason="timeline_store_error") >= 2


async def test_exposition_is_bounded_and_free_of_ids_and_content(
    redis: FakeRedis, claims: set[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    payload = TaskWebhookPayload(uid="secret-task-uid", task_status="completed", result=SECRET_TEXT)
    with delivery_env(meta_for(2.0)):
        await _deliver_result(payload, "document")
    L.TERMINAL_TOTAL.inc(task_type="user-4242", outcome="http://evil.example", source="chat-1")
    body = REGISTRY.render()
    # Delivery is its own unit of work, so the stored task trace is adopted over
    # an ingress ID and that link is logged on purpose (as for every production
    # webhook). Every other line must stay free of IDs and content.
    adopted = ("utils.tracing", "trace adopted: ingress=%s task=%s")
    logged = "\n".join(
        r.getMessage() for r in caplog.records if (r.name, r.msg) != adopted
    )
    for forbidden in ("secret-task-uid", SECRET_TEXT, "0192f3a4", "user-4242", "evil.example", "chat-1"):
        assert forbidden not in body
        assert forbidden not in logged
    assert 'task_type="other",outcome="other",source="other"' in body


def test_registry_exposition_format() -> None:
    reg = Registry()
    c = reg.register(Counter("t_total", "help", {"a": ("x", "y")}))
    h = reg.register(Histogram("t_seconds", "help", {"a": ("x",)}, buckets=(1, 5)))
    c.inc(a="x")
    c.inc(2, a="nope")
    h.observe(0.5, a="x")
    h.observe(7, a="x")
    h.observe(float("nan"), a="x")
    body = reg.render()
    assert "# TYPE t_total counter" in body
    assert 't_total{a="x"} 1' in body and 't_total{a="other"} 2' in body
    assert 't_seconds_bucket{a="x",le="1"} 1' in body
    assert 't_seconds_bucket{a="x",le="5"} 1' in body
    assert 't_seconds_bucket{a="x",le="+Inf"} 2' in body
    assert 't_seconds_sum{a="x"} 7.5' in body and 't_seconds_count{a="x"} 2' in body
    with pytest.raises(ValueError):
        c.inc(b="x")
    with pytest.raises(ValueError):
        reg.register(Counter("t_total", "dup", {}))


async def test_metrics_endpoint_serves_exposition() -> None:
    from server.server import app

    L.TERMINAL_TOTAL.inc(task_type="ocr", outcome="delivered", source="webhook")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bot") as c:
        resp = await c.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == CONTENT_TYPE
    assert 'mirza_bot_task_terminal_total{task_type="ocr",outcome="delivered",source="webhook"} 1' in resp.text
    assert "x-trace-id" in resp.headers


def test_idle_gauge_counts_from_last_progress_not_submission() -> None:
    """A long document that keeps reporting pages is old but not idle."""
    now = time.time()
    tasks = [
        # 25 minutes old, last page reported 30 s ago: moving.
        {
            "task_type": "ocr",
            "submitted_at": now - 1500,
            "last_real_progress_at": now - 30,
        },
        # 5 minutes old, never reported: idle since submission.
        {"task_type": "ocr", "submitted_at": now - 300},
    ]
    L.observe_pending(tasks, now)
    assert 1499 < L.OLDEST_PENDING.value(task_type="ocr") < 1501
    assert 299 < L.LONGEST_IDLE.value(task_type="ocr") < 301

    L.observe_pending([], now)
    assert L.LONGEST_IDLE.value(task_type="ocr") == 0


@pytest.mark.asyncio
async def test_pending_gauges_reset_when_poller_sees_no_tasks() -> None:
    """An empty poll must zero the gauges, not leave the last non-zero snapshot forever."""
    now = time.time()
    L.observe_pending([{"task_type": "transcribe", "submitted_at": now - 5}], now)
    assert L.PENDING.value(task_type="transcribe") == 1
    assert L.OLDEST_PENDING.value(task_type="transcribe") > 0

    with patch("apps.ai.pending_tasks.all_pending", AsyncMock(return_value=[])):
        await task_poller._poll_once()

    assert L.PENDING.value(task_type="transcribe") == 0
    assert L.OLDEST_PENDING.value(task_type="transcribe") == 0
