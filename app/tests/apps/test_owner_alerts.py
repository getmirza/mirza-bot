"""The owner's alerts: only what needs them, once, in plain words."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import user_needs_assurance as una
from apps.ai.unanswered_watchdog import format_stuck_admin_alert
from apps.bots.common import admin_notify, owner_text
from utils.i18n import text


def _row(content: str = "", **values: object) -> SimpleNamespace:
    base = {
        "message_id": "7",
        "chat_id": "42",
        "platform": "telegram",
        "bot_name": "mirza",
        "username": "someone",
        "first_name": "A",
        "content": content,
        "content_type": "text",
        "file_name": None,
        "created_at": datetime.now(UTC) - timedelta(hours=1),
    }
    return SimpleNamespace(**{**base, **values})


def _state(request: SimpleNamespace, *replies: str) -> str:
    buckets = una._empty_needs_buckets()
    una._append_outcome_bucket(
        request,
        "7",
        content=request.content,
        outs=[_row(reply) for reply in replies],
        pending=None,
        buckets=buckets,
    )
    return next(name for name, items in buckets.items() if items)


VOICE = {"content_type": "voice"}


@pytest.mark.parametrize("locale", ["fa", "en"])
@pytest.mark.parametrize(
    "key",
    [
        "credit_overdue",
        "insufficient_credits",
        "insufficient_quota_task",
        "insufficient_quota_task_detailed",
        "insufficient_quota_postpaid",
        "insufficient_quota_postpaid_detailed",
        "free_choice_question",
        "free_choice_declined",
        "free_offer_question",
        "free_offer_waiting",
    ],
)
def test_a_credit_refusal_is_an_answer(key: str, locale: str) -> None:
    said = text(
        f"messages.{key}",
        locale=locale,
        **dict.fromkeys(
            ("required", "quota", "unit", "shortfall", "headroom", "debt"), "9"
        ),
    )
    assert _state(_row(**VOICE), said) == "no_credit"


def test_an_error_after_the_credit_text_still_alerts() -> None:
    refusal = text("messages.insufficient_credits", locale="fa")
    assert _state(_row(**VOICE), refusal, "خطایی رخ داد") == "unmet_failed"


def test_small_talk_does_not_alert_but_a_link_does() -> None:
    assert _state(_row("برو بابا دیگه"), "باشه.") == "small_talk"
    assert _state(_row("https://example.com/a"), "باشه.") == "unmet_stuck"
    assert _state(_row(**VOICE), "باشه.") == "unmet_stuck"


@pytest.mark.parametrize("locale", ["fa", "en"])
def test_a_promise_after_the_refusal_is_still_open(locale: str) -> None:
    refusal = text("messages.insufficient_credits", locale=locale)
    first = text(
        "messages.credit_short_first", locale=locale, coins="9", balance="0", unit="x"
    )
    accepted = text("messages.free_choice_accepted", locale=locale)
    late = text("messages.task_delayed_apology", locale=locale)
    wait = text("messages.credit_short_wait", locale=locale)
    offer = text("messages.free_offer_question", locale=locale)
    free = text("messages.free_offer_accepted", locale=locale)
    for replies in (
        (first,),
        (first, wait),
        (refusal, accepted),
        (refusal, late),
        (offer, free),
    ):
        assert _state(_row(**VOICE), *replies) == "unmet_stuck"


async def test_a_question_to_the_user_is_not_pending_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = [
        {"task_uid": uid, "meta_data": {"reply_to_message_id": mid}}
        for uid, mid in (("asked", 7), ("working", 8))
    ]
    monkeypatch.setattr(
        "apps.ai.pending_tasks.all_pending", AsyncMock(return_value=tasks)
    )
    monkeypatch.setattr(
        "apps.ai.free_choice.awaiting_uids", AsyncMock(return_value={"asked"})
    )
    assert set(await una._pending_tasks_by_reply()) == {"8"}


def test_a_long_message_with_a_bare_yes_is_not_small_talk() -> None:
    request = "این متن را به انگلیسی ترجمه کن: " + "سلام دوست من " * 5
    assert _state(_row(request), "حتما") == "unmet_stuck"


def test_the_daily_report_does_not_hide_refused_users() -> None:
    from apps.ai import needs_report as nr

    facts = nr.Facts(
        hours=24,
        requests=[{"state": "no_credit", "chat_id": "1", "platform": "bale"}],
        feedback=[],
        active_users=1,
    )
    assert "🟢" not in nr.compose(facts)
    assert "کمبود اعتبار: 1" in nr.compose(facts)


def test_our_own_provider_quota_is_not_the_users_credit() -> None:
    from apps.bots.common.delivery import (
        is_insufficient_credit_error,
        is_upstream_credit_error,
    )

    for raw in (
        "You exceeded your current quota, please check your plan",
        "Your credit balance is too low to access the API",
    ):
        assert is_upstream_credit_error(raw)
        assert not is_insufficient_credit_error(raw)


@pytest.mark.parametrize("retrying", [True, False])
async def test_a_failed_task_is_one_alert_and_a_retry_is_none(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, retrying: bool
) -> None:
    from apps.ai import routes
    from apps.bots.common import feedback_cases

    order: list[str] = []
    monkeypatch.setattr(routes, "get_renderer", lambda _n: wired)
    monkeypatch.setattr(
        "apps.ai.recovery.recover_failed_task",
        AsyncMock(return_value=None if retrying else "ببخشید"),
    )
    monkeypatch.setattr(
        "apps.ai.pending_tasks.get",
        AsyncMock(return_value={"meta_data": {"bot_name": "mirza", "chat_id": 42}}),
    )
    monkeypatch.setattr("apps.ai.pending_tasks.remove", AsyncMock())
    monkeypatch.setattr(
        "apps.ai.delivery_ledger.get", AsyncMock(return_value={"task_uid": "t"})
    )

    async def shown(*_a: object, **_k: object) -> None:
        order.append("alert")

    async def case(*_a: object, unless_told: bool = False, **_k: object) -> None:
        order.append(f"case unless_told={unless_told}")

    monkeypatch.setattr(routes, "_show_task_error", shown)
    monkeypatch.setattr(feedback_cases, "for_task", case)
    await routes._notify_task_error(
        routes.TaskWebhookPayload(
            uid="t", task_status="error", meta_data={}, task_report="boom"
        )
    )
    assert order == ([] if retrying else ["alert", "case unless_told=True"])


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data and ex:
            return None
        self.data[key] = value
        return True

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    renderer = SimpleNamespace(
        forward_message=AsyncMock(return_value=SimpleNamespace(id=1)),
        send_text=AsyncMock(),
    )
    monkeypatch.setattr("server.db.get_redis", lambda redis=_Redis(): redis)
    monkeypatch.setattr("apps.ai.routes._admin_chat_id_for_platform", lambda _p: 99)
    monkeypatch.setattr(
        "apps.bots.common.renderer_registry.get_renderer", lambda _n: renderer
    )
    monkeypatch.setattr(una, "_trace_code", AsyncMock(return_value="5ae3419a"))
    return renderer


def _item(**values: object) -> dict:
    return {
        "platform": "telegram",
        "chat_id": "42",
        "message_id": "7",
        "bot_name": "mirza",
        "username": "someone",
        "content_type": "voice",
        "created_at": datetime(2026, 12, 31, 8, 0, tzinfo=UTC),
        "age_seconds": 3600,
        "last_outbound_preview": "خطایی رخ داد",
        **values,
    }


async def test_one_request_is_one_alert(wired: SimpleNamespace) -> None:
    for _ in range(3):
        await una._notify_unmet_item(_item(), reason="🔴 نمونه")
    wired.send_text.assert_awaited_once()
    body = wired.send_text.await_args.args[1]
    assert "@someone در تلگرام" in body
    assert "ساعت 11:30" in body
    assert "/trace_5ae3419a" in body


async def test_an_alert_that_was_not_delivered_is_tried_again(
    wired: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wired.send_text.side_effect = [RuntimeError("down"), None]
    await una._notify_unmet_item(_item(), reason="x")
    monkeypatch.setattr(una, "_FORWARD_CLAIM_TTL", 0)
    await una._notify_unmet_item(_item(), reason="x")
    assert wired.send_text.await_count == 2


async def test_no_second_alert_when_another_one_told_the_owner(
    wired: SimpleNamespace,
) -> None:
    await admin_notify.notify_admin_with_user_message(
        wired,
        admin_id=99,
        user_chat_id=42,
        user_message_id=7,
        context_text="خطا",
        platform="telegram",
    )
    await una._notify_unmet_item(_item(), reason="x")
    wired.send_text.assert_awaited_once()


async def test_a_fresh_request_is_not_reported_yet(wired: SimpleNamespace) -> None:
    await una._notify_unmet_item(_item(age_seconds=60), reason="x")
    wired.send_text.assert_not_awaited()


def _latin_labels(body: str) -> list[str]:
    return re.findall(r"^[A-Za-z_]+ ?:", body, re.M)


@pytest.mark.parametrize(
    "ctx",
    [
        {"task_uid": "01abc", "toolkit_status": "processing"},
        {"task_uid": "01abc", "toolkit_status": "error"},
        {"reason": "processing_without_pending_task"},
        {"reason": "no_outbound_no_pending"},
    ],
)
def test_the_stuck_alert_is_plain(ctx: dict) -> None:
    body = format_stuck_admin_alert(
        {**ctx, "age_seconds": 700, "platform": "bale", "chat_id": "42"}
    )
    assert "11 دقیقه" in body
    assert "بله" in body
    assert not _latin_labels(body)
    assert ("/replay 01abc force" in body) == ("task_uid" in ctx)


async def test_the_task_error_alert_is_plain() -> None:
    from apps.ai.routes import _notify_admin_task_error

    send = AsyncMock()
    with (
        patch("apps.ai.routes._admin_chat_id_for_platform", return_value=99),
        patch.object(admin_notify, "notify_admin_with_user_message", send),
    ):
        await _notify_admin_task_error(
            SimpleNamespace(),
            payload=SimpleNamespace(uid="01a17eb5-6ee4-7328-aee8-30c258f7ad5d"),
            meta={"username": "someone", "content_type": "voice"},
            raw_error="completed_without_result",
            user_chat_id=42,
        )
    body = send.await_args.kwargs["context_text"]
    assert "ویس یک کاربر پردازش نشد" in body
    assert "نتیجه خالی بود" in body
    assert "/trace_58f7ad5d" in body
    assert not _latin_labels(body)


def test_an_unknown_failure_keeps_its_text() -> None:
    assert "KeyError: x" in owner_text.failure("KeyError: x")
    # A status code alone does not say what broke: show it, do not guess.
    assert "HTTP 403" in owner_text.failure("Upstream HTTP 403: bad credentials")
    assert "250000" in owner_text.failure("prompt is too long: 250000 tokens")
    assert owner_text.failure(None) == "علت ثبت نشده است."


async def test_a_restart_on_the_same_version_is_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.bots.runtime import handlers

    monkeypatch.setattr(handlers, "get_redis", lambda redis=_Redis(): redis)
    monkeypatch.setattr(handlers.Settings, "admin_chat_id", "5")
    current = ["1.0"]
    monkeypatch.setattr(handlers, "app_version", lambda: current[0])
    renderer = SimpleNamespace(send_text=AsyncMock())
    handler = handlers.BotHandler()
    for version in ("1.0", "1.0", "1.1", "1.0"):
        current[0] = version
        await handler._notify_admin_started("b", "telethon", renderer=renderer)
    assert renderer.send_text.await_count == 3
