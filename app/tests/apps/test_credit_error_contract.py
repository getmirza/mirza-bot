"""Credit failures explain the account limit without retrying a paid task."""

from unittest.mock import AsyncMock, patch

import pytest

from apps.ai.routes import TaskWebhookPayload, _notify_task_error
from utils.i18n import text


@pytest.mark.parametrize("mode", ["prepaid", "postpaid", "overdue"])
async def test_quota_failure_shows_balance_and_buy_button_without_auto_retry(mode):
    renderer = AsyncMock()
    meta = {
        "chat_id": 123, "message_id": 456, "bot_name": "credit-test",
        "user_id": "owner", "workspace_id": "team", "locale": "fa",
    }
    payload = TaskWebhookPayload(
        uid="credit-failed-task", task_status="error",
        task_report="insufficient_quota:3:10", meta_data=meta,
    )
    with (
        patch("apps.ai.routes._resolve_delivery_meta", AsyncMock(return_value=meta)),
        patch("apps.ai.routes.get_renderer", return_value=renderer),
        patch("apps.ai.replay.record_user_failed_task", AsyncMock()),
        patch("apps.ai.insights.emit_job_event", AsyncMock()),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=None)),
        patch("apps.ai.routes._notify_admin_task_error", AsyncMock()) as admin,
        patch("apps.ai.recovery.recover_failed_task", AsyncMock(return_value="wrong generic error")) as retry,
        patch("utils.clients.finance.SaasClient.get_quota", AsyncMock(return_value={
            "overdue": mode == "overdue",
            "billing_mode": "postpaid" if mode == "overdue" else mode, "available": "3", "remaining_headroom": "1",
            "outstanding_debt": "9", "unit": "سکه",
        })) as quota,
    ):
        await _notify_task_error(payload)
    retry.assert_not_awaited()
    admin.assert_not_awaited()
    quota.assert_awaited_once_with("coin", "owner", workspace_id="team")
    message = renderer.edit_message.await_args.args[2]
    if mode == "overdue":
        assert "تسویه" in message
        assert renderer.edit_message.await_args.kwargs["inline_keyboard"] is None
        return
    assert all(number in message for number in ("3", "10", "7"))
    assert "شارژ" in message
    assert "تیم فنی" not in message
    assert "نتیجه را" not in message
    assert renderer.edit_message.await_args.kwargs["inline_keyboard"] is not None


def test_persian_failure_copy_does_not_promise_unconfirmed_recovery():
    for key in ("task_error", "task_failed_apology", "task_delayed_apology"):
        value = text(f"messages.{key}", locale="fa")
        assert "پوزش" not in value
        assert "پس از رفع" not in value
        assert "لازم نیست دوباره" not in value


async def test_balance_lookup_failure_still_explains_credit_not_technical_recovery():
    from apps.ai.routes import _insufficient_quota_message

    with patch("utils.clients.finance.SaasClient.get_quota", AsyncMock(side_effect=TimeoutError)):
        message = await _insufficient_quota_message("owner", "fa")
    assert "اعتبارت" in message and "شارژ" in message
    assert "تیم فنی" not in message


def test_new_credit_messages_do_not_count_as_delivered_results():
    from apps.ai.user_needs_assurance import is_satisfying_reply

    for key in ("insufficient_credits", "insufficient_quota_task", "insufficient_quota_postpaid"):
        value = text(f"messages.{key}", locale="fa", quota="0", unit="سکه", headroom="0", debt="10")
        assert not is_satisfying_reply(content=value, content_type="text")


@pytest.mark.parametrize("detail", ["", "insufficient_quota:0:10"])
async def test_overdue_blocks_unused_credit(detail):
    from apps.ai.routes import _insufficient_quota_message
    from apps.ai.user_needs_assurance import is_satisfying_reply

    snapshot = {"billing_mode": "postpaid", "available": "0",
                "remaining_headroom": "25000", "overdue": True}
    with patch("utils.clients.finance.SaasClient.get_quota", AsyncMock(return_value=snapshot)):
        message = await _insufficient_quota_message("owner", "fa", raw_error=detail)
    assert "عقب‌افتاده" in message and "تسویه" in message
    assert "شارژ" not in message
    assert not is_satisfying_reply(content=message, content_type="text")


async def test_overdue_balance_explains_block():
    from apps.bots.common.billing import fetch_balance

    snapshot = {"billing_mode": "postpaid", "available": "0", "leftover": "0",
                "remaining_headroom": "25000", "overdue": True, "outstanding_debt": "500"}
    with patch("utils.clients.finance.SaasClient.get_quota", AsyncMock(return_value=snapshot)):
        message = await fetch_balance("owner")
    assert "تسویه کن" in message and "500" in message
