"""A transcript from the backup engine comes with a short note to the user."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from apps.ai import routes
from apps.ai.schemas import TaskWebhookPayload


def test_hedge_flag_comes_from_toolkit_meta():
    hedged = TaskWebhookPayload(
        uid="t", meta_data={"served_by": "shenava", "hedged": True}
    )
    economy = TaskWebhookPayload(uid="t", meta_data={"served_by": "shenava"})
    assert hedged.ran_on_hedge
    assert not economy.ran_on_hedge  # chosen economy tier: no note
    assert not TaskWebhookPayload(uid="t").ran_on_hedge


async def test_notice_replies_to_the_users_message():
    renderer = SimpleNamespace(send_text=AsyncMock())
    await routes._send_hedge_notice(renderer, 42, {"reply_to_message_id": 7}, "fa")
    chat, body = renderer.send_text.await_args.args
    assert chat == 42 and body.startswith("⚡ سرویس اصلی تبدیل گفتار کُند شده بود")
    assert renderer.send_text.await_args.kwargs["reply_to"] == 7


async def test_notice_failure_never_breaks_delivery():
    renderer = SimpleNamespace(send_text=AsyncMock(side_effect=RuntimeError))
    await routes._send_hedge_notice(renderer, 42, {}, "fa")  # no exception
