"""Proactive recovery: late and failed requests get an apology and a result."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import recovery
from apps.ai.routes import TaskWebhookPayload, _notify_task_error

_META = {
    "chat_id": 71390093,
    "message_id": 6234,
    "reply_to_message_id": 6233,
    "bot_name": "mirzabenevisbot",
    "user_id": "u1",
    "locale": "fa",
    "platform": "telegram",
}


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int = 0) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True


def _task(task_type: str, age: float, **meta: object) -> dict:
    return {
        "task_uid": "t1",
        "task_type": task_type,
        "submitted_at": 1000.0,
        "meta_data": {**_META, **meta},
        "_now": 1000.0 + age,
    }


@pytest.mark.parametrize(
    ("task_type", "age", "overdue"),
    [
        ("webpage", 60, False),
        ("webpage", 121, True),
        ("promptic", 200, True),
        ("ocr", 500, False),
        ("transcribe", 500, False),
        ("transcribe", 601, True),
    ],
)
def test_expected_time_per_task_type(task_type: str, age: float, overdue: bool) -> None:
    task = _task(task_type, age)
    assert recovery.is_overdue(task, task["_now"]) is overdue


def test_transcribe_expected_time_scales_with_audio_length() -> None:
    task = _task("transcribe", 400, audio_duration_seconds=60)
    # 180s base + 30s for one minute of audio
    assert recovery.expected_seconds(task) == 210
    assert recovery.is_overdue(task, task["_now"]) is True
    long_audio = _task("transcribe", 400, audio_duration_seconds=3600)
    assert recovery.is_overdue(long_audio, long_audio["_now"]) is False


def test_real_progress_resets_the_late_clock() -> None:
    task = _task("ocr", 900)
    assert recovery.is_overdue(task, task["_now"]) is True
    task["last_real_progress_at"] = task["_now"] - 60
    assert recovery.is_overdue(task, task["_now"]) is False


async def test_delay_apology_is_sent_once_per_request() -> None:
    renderer = AsyncMock()
    redis = FakeRedis()
    with (
        patch.object(recovery, "get_redis", return_value=redis),
        patch(
            "apps.bots.common.renderer_registry.get_renderer",
            return_value=renderer,
        ),
    ):
        assert await recovery.apologize_for_delay(dict(_META)) is True
        assert await recovery.apologize_for_delay(dict(_META)) is False

    renderer.send_text.assert_awaited_once()
    args, kwargs = renderer.send_text.await_args
    assert args[0] == 71390093
    assert args[1].startswith("هنوز دارم")
    assert kwargs["reply_to"] == 6233


async def test_auto_retry_skips_tasks_that_are_already_a_retry() -> None:
    with patch("apps.ai.replay.replay_task", AsyncMock()) as replay:
        assert await recovery.auto_retry("t1", {**_META, "retry_of": "t0"}) is False
        assert await recovery.auto_retry("t1", {**_META, "blog_publish": True}) is False
    replay.assert_not_awaited()


async def test_delay_apology_without_redis_or_renderer() -> None:
    renderer = AsyncMock()
    with (
        patch.object(recovery, "get_redis", return_value=None),
        patch(
            "apps.bots.common.renderer_registry.get_renderer",
            side_effect=[None, renderer],
        ),
    ):
        assert await recovery.apologize_for_delay(dict(_META)) is False
        assert await recovery.apologize_for_delay(dict(_META)) is True


async def test_delay_apology_send_failure_is_reported() -> None:
    renderer = AsyncMock()
    renderer.send_text.side_effect = RuntimeError("telegram down")
    with (
        patch.object(recovery, "get_redis", return_value=None),
        patch(
            "apps.bots.common.renderer_registry.get_renderer",
            return_value=renderer,
        ),
    ):
        assert await recovery.apologize_for_delay(dict(_META)) is False


async def test_auto_retry_success_and_unexpected_error() -> None:
    from apps.ai.replay import ReplayOutcome

    outcome = ReplayOutcome(
        original_uid="t1", task_type="webpage", new_uid="t2", meta={}
    )
    with patch("apps.ai.replay.replay_task", AsyncMock(return_value=outcome)):
        assert await recovery.recover_failed_task("t1", dict(_META)) is None
    with patch(
        "apps.ai.replay.replay_task", AsyncMock(side_effect=RuntimeError("x"))
    ):
        text_value = await recovery.recover_failed_task("t1", dict(_META))
    assert text_value is not None
    assert text_value.startswith("هنوز نتونستم")


async def test_auto_retry_reports_replay_error_as_not_retried() -> None:
    from apps.ai.replay import ReplayError

    with patch(
        "apps.ai.replay.replay_task", AsyncMock(side_effect=ReplayError("no"))
    ):
        assert await recovery.auto_retry("t1", dict(_META)) is False


@contextmanager
def _error_env(*, retried: bool) -> Generator[tuple[AsyncMock, AsyncMock]]:
    renderer = AsyncMock()
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "apps.ai.routes._resolve_delivery_meta",
                AsyncMock(return_value=dict(_META)),
            )
        )
        stack.enter_context(
            patch("apps.ai.routes.get_renderer", return_value=renderer)
        )
        stack.enter_context(patch("apps.ai.insights.emit_job_event", AsyncMock()))
        stack.enter_context(patch("apps.ai.pending_tasks.remove", AsyncMock()))
        stack.enter_context(
            patch("apps.ai.recovery.auto_retry", AsyncMock(return_value=retried))
        )
        admin = stack.enter_context(
            patch("apps.ai.routes._notify_admin_task_error", AsyncMock())
        )
        yield renderer, admin


async def test_processing_error_is_retried_silently() -> None:
    payload = TaskWebhookPayload(uid="t1", task_status="error", task_report="boom")
    with _error_env(retried=True) as (renderer, admin):
        await _notify_task_error(payload)

    renderer.edit_message.assert_not_awaited()
    admin.assert_not_awaited()


async def test_failed_retry_apologises_and_alerts_admin() -> None:
    payload = TaskWebhookPayload(uid="t1", task_status="error", task_report="boom")
    with _error_env(retried=False) as (renderer, admin):
        await _notify_task_error(payload)

    assert renderer.edit_message.await_args.args[2].startswith("هنوز نتونستم")
    admin.assert_awaited_once()


async def test_error_without_report_still_reaches_admin() -> None:
    payload = TaskWebhookPayload(uid="t1", task_status="error")
    with _error_env(retried=False) as (_renderer, admin):
        await _notify_task_error(payload)

    admin.assert_awaited_once()


async def test_stale_pending_task_gets_apology_and_admin_alert() -> None:
    from apps.ai import unanswered_watchdog

    task = _task("webpage", 200)
    with (
        patch(
            "apps.ai.pending_tasks.all_pending", AsyncMock(return_value=[task])
        ),
        patch.object(
            unanswered_watchdog, "_claim_alert", AsyncMock(return_value=True)
        ),
        patch.object(
            unanswered_watchdog, "_fetch_toolkit_status", AsyncMock(return_value=None)
        ),
        patch.object(recovery, "apologize_for_delay", AsyncMock()) as apology,
        patch.object(unanswered_watchdog, "_notify_admin", AsyncMock()) as admin,
    ):
        await unanswered_watchdog._scan_pending(task["_now"], threshold=600)

    apology.assert_awaited_once()
    ctx = admin.await_args.args[0]
    assert "/replay t1 force" in unanswered_watchdog.format_stuck_admin_alert(ctx)


def test_apology_is_not_a_satisfying_reply() -> None:
    from apps.ai.user_needs_assurance import is_satisfying_reply
    from utils.i18n import text

    for locale in ("fa", "en"):
        for key in ("task_failed_apology", "task_delayed_apology"):
            message = text(f"messages.{key}", locale=locale)
            assert message.startswith(recovery.APOLOGY_PREFIXES)
            assert not is_satisfying_reply(content=message, content_type="text")


async def test_auto_retry_waits_for_toolkit_that_is_still_starting() -> None:
    """
    Regression for MIRZA-BOT-1L (2026-11-08).

    On restart the Toolkit fails the OCR tasks it was running and sends their
    error webhooks before it accepts connections. The bot's immediate replay
    then got "connection refused" and the user was told the request failed.
    A refused connection never reached the Toolkit, so retrying it is safe.
    """
    import httpx

    from apps.ai.replay import ReplayOutcome

    outcome = ReplayOutcome(original_uid="t1", task_type="ocr", new_uid="t2", meta={})
    refused = httpx.ConnectError("All connection attempts failed")
    replay = AsyncMock(side_effect=[refused, refused, outcome])
    sleep = AsyncMock()
    with (
        patch("apps.ai.replay.replay_task", replay),
        patch.object(recovery.asyncio, "sleep", sleep),
    ):
        assert await recovery.recover_failed_task("t1", dict(_META)) is None
    assert replay.await_count == 3
    assert sleep.await_count == 2


async def test_auto_retry_gives_up_when_toolkit_stays_unreachable() -> None:
    import httpx

    replay = AsyncMock(side_effect=httpx.ConnectError("refused"))
    with (
        patch("apps.ai.replay.replay_task", replay),
        patch.object(recovery.asyncio, "sleep", AsyncMock()),
    ):
        text_value = await recovery.recover_failed_task("t1", dict(_META))
    assert text_value is not None and text_value.startswith("هنوز نتونستم")
    assert replay.await_count == len(recovery.CONNECT_RETRY_DELAYS) + 1
