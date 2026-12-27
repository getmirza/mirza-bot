"""The shop tells the bot a payment happened; the bot messages the owner."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import purchase_notify
from apps.bots.common.models import BotUser
from apps.bots.common.renderer_registry import _renderers
from server.config import Settings

KEY = {"x-api-key": "secret-key"}
PAYLOAD = {
    "user_id": "usso-1",
    "purchase_id": "purchase-1",
    "amount": "500000",
    "currency": "IRT",
    "items": [{"name": "بسته‌ی هزار سکه", "quantity": "2"}],
}


class FakeRenderer:
    platform = "telegram"

    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    async def send_text(self, chat_id, text_value, **_kwargs):
        self.sent.append((chat_id, text_value))
        return MagicMock(id=1)


@pytest.fixture
def renderer():
    fake = FakeRenderer()
    # Only this bot: other tests leave their renderers in the registry.
    with patch.dict(_renderers, {"OwnerTestBot": fake}, clear=True):
        yield fake


@pytest.fixture(autouse=True)
def _settings():
    buyer = BotUser(
        user_id="usso-1", usso_user_id="usso-1", phone_number="989121234567"
    )
    with (
        patch.object(purchase_notify, "get_redis", return_value=None),
        patch.object(BotUser, "find_one", AsyncMock(return_value=buyer)),
        patch.object(Settings, "purchase_notify_api_key", "secret-key"),
        patch.object(Settings, "admin_chat_id", "777"),
    ):
        yield


@pytest.mark.asyncio
async def test_owner_message_has_user_amount_and_items(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    resp = await client.post("/billing/owner-payment-notice", json=PAYLOAD, headers=KEY)

    assert resp.json() == {"status": "sent"}
    ((chat_id, message),) = renderer.sent
    assert chat_id == 777
    assert "۵۰۰٬۰۰۰" in message or "۵۰۰,۰۰۰" in message
    assert "تومان" in message
    assert "بسته‌ی هزار سکه (تعداد: ۲)" in message
    assert "989121234567" in message
    assert "usso-1" in message


@pytest.mark.asyncio
async def test_wrong_key_is_rejected(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    resp = await client.post(
        "/billing/owner-payment-notice", json=PAYLOAD, headers={"x-api-key": "bad"}
    )

    assert resp.status_code == 401
    assert renderer.sent == []


@pytest.mark.asyncio
async def test_without_admin_chat_nothing_is_sent(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    with patch.object(Settings, "admin_chat_id", None):
        resp = await client.post(
            "/billing/owner-payment-notice", json=PAYLOAD, headers=KEY
        )

    assert resp.json() == {"status": "skipped"}
    assert renderer.sent == []


@pytest.mark.asyncio
async def test_same_purchase_is_announced_once(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    redis = MagicMock()
    redis.set = AsyncMock(side_effect=[True, None])
    with patch.object(purchase_notify, "get_redis", return_value=redis):
        first = await client.post(
            "/billing/owner-payment-notice", json=PAYLOAD, headers=KEY
        )
        second = await client.post(
            "/billing/owner-payment-notice", json=PAYLOAD, headers=KEY
        )

    assert first.json() == {"status": "sent"}
    assert second.json() == {"status": "duplicate"}
    assert len(renderer.sent) == 1


@pytest.mark.asyncio
async def test_store_purchase_shows_store_and_unknown_price(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    body = PAYLOAD | {"amount": "", "source": "مایکت"}
    await client.post("/billing/owner-payment-notice", json=body, headers=KEY)

    ((_, message),) = renderer.sent
    assert "پرداخت تازه از مایکت" in message
    assert "مبلغ: نامشخص" in message


@pytest.mark.asyncio
async def test_owner_message_never_goes_out_on_another_platform(
    client: httpx.AsyncClient,
) -> None:
    """With only Bale live, the admin's Telegram id could be a stranger on Bale."""
    bale = FakeRenderer()
    bale.platform = "bale"
    with patch.dict(_renderers, {"BaleOnlyBot": bale}, clear=True):
        resp = await client.post(
            "/billing/owner-payment-notice", json=PAYLOAD, headers=KEY
        )

    assert resp.status_code == 503
    assert bale.sent == []


@pytest.mark.asyncio
async def test_a_failed_send_can_be_retried(renderer: FakeRenderer) -> None:
    redis = MagicMock(set=AsyncMock(return_value=True), delete=AsyncMock())
    renderer.send_text = AsyncMock(side_effect=RuntimeError("telegram down"))
    with (
        patch.object(purchase_notify, "get_redis", return_value=redis),
        pytest.raises(RuntimeError),
    ):
        await purchase_notify.owner_payment_notice(
            purchase_notify.OwnerPaymentPayload(**PAYLOAD)
        )

    redis.delete.assert_awaited_once_with("owner_payment:purchase-1")
