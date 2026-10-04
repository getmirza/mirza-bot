"""The shop tells the bot that a purchase was charged; the bot messages the buyer."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import purchase_notify
from apps.bots.common.models import BotUser
from apps.bots.common.renderer_registry import _renderers, find_renderer
from server.config import Settings

KEY = {"x-api-key": "secret-key"}
PAYLOAD = {
    "user_id": "usso-1",
    "workspace_id": None,
    "platform": "telegram",
    "bot_name": "mirzabenevisbot",
    "purchase_id": "purchase-1",
    "coins": "1000",
}


class FakeRenderer:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    async def send_text(self, chat_id, text_value, **_kwargs):
        self.sent.append((chat_id, text_value))
        return MagicMock(id=1)


@pytest.fixture
def renderer():
    fake = FakeRenderer()
    _renderers["MirzaBenevisBot"] = fake
    yield fake
    _renderers.pop("MirzaBenevisBot", None)


@pytest.fixture
def buyer():
    user = BotUser(
        user_id="usso-1",
        platform="telegram",
        platform_user_id="12345",
        telegram_user_id="12345",
        usso_user_id="usso-1",
        preferred_language="fa",
    )
    with patch.object(BotUser, "find_one", AsyncMock(return_value=user)):
        yield user


@pytest.fixture(autouse=True)
def _no_redis_and_balance():
    with (
        patch.object(purchase_notify, "get_redis", return_value=None),
        patch.object(
            purchase_notify, "fetch_balance", AsyncMock(return_value="BALANCE")
        ),
        patch.object(Settings, "purchase_notify_api_key", "secret-key"),
        patch.object(Settings, "webhook_api_key", "general-webhook-key"),
    ):
        yield


def test_renderer_lookup_ignores_case(renderer: FakeRenderer) -> None:
    assert find_renderer("mirzabenevisbot") is renderer
    assert find_renderer("MIRZABENEVISBOT") is renderer
    assert find_renderer("other_bot") is None


@pytest.mark.asyncio
async def test_buyer_gets_charged_message_with_balance(
    client: httpx.AsyncClient, renderer: FakeRenderer, buyer: BotUser
) -> None:
    resp = await client.post("/billing/purchase-charged", json=PAYLOAD, headers=KEY)

    assert resp.status_code == 200
    assert resp.json() == {"status": "sent"}
    (chat_id, message), = renderer.sent
    assert chat_id == 12345
    assert "1000" in message
    assert "سکه" in message
    assert message.endswith("BALANCE")


@pytest.mark.asyncio
async def test_english_user_gets_english_message(
    client: httpx.AsyncClient, renderer: FakeRenderer, buyer: BotUser
) -> None:
    buyer.preferred_language = "en"

    await client.post("/billing/purchase-charged", json=PAYLOAD, headers=KEY)

    assert "Payment received" in renderer.sent[0][1]


@pytest.mark.asyncio
async def test_retry_for_the_same_purchase_is_ignored(
    client: httpx.AsyncClient, renderer: FakeRenderer, buyer: BotUser
) -> None:
    redis = MagicMock()
    redis.set = AsyncMock(side_effect=[True, None])
    with patch.object(purchase_notify, "get_redis", return_value=redis):
        first = await client.post("/billing/purchase-charged", json=PAYLOAD, headers=KEY)
        second = await client.post("/billing/purchase-charged", json=PAYLOAD, headers=KEY)

    assert first.json() == {"status": "sent"}
    assert second.json() == {"status": "duplicate"}
    assert len(renderer.sent) == 1


@pytest.mark.asyncio
async def test_unknown_user_or_bot_is_skipped_not_an_error(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    with patch.object(BotUser, "find_one", AsyncMock(return_value=None)):
        no_user = await client.post("/billing/purchase-charged", json=PAYLOAD, headers=KEY)
    assert no_user.status_code == 200
    assert no_user.json() == {"status": "skipped"}
    assert renderer.sent == []


@pytest.mark.asyncio
async def test_unknown_bot_name_is_skipped(
    client: httpx.AsyncClient, buyer: BotUser
) -> None:
    body = {**PAYLOAD, "bot_name": "not_running_bot"}

    resp = await client.post("/billing/purchase-charged", json=body, headers=KEY)

    assert resp.json() == {"status": "skipped"}


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"x-api-key": "wrong"}])
async def test_endpoint_requires_the_webhook_key(
    client: httpx.AsyncClient, renderer: FakeRenderer, buyer: BotUser, headers: dict
) -> None:
    resp = await client.post("/billing/purchase-charged", json=PAYLOAD, headers=headers)

    assert resp.status_code == 401
    assert renderer.sent == []


@pytest.mark.asyncio
async def test_general_webhook_key_does_not_open_this_route(
    client: httpx.AsyncClient, renderer: FakeRenderer, buyer: BotUser
) -> None:
    resp = await client.post(
        "/billing/purchase-charged",
        json=PAYLOAD,
        headers={"x-api-key": "general-webhook-key"},
    )

    assert resp.status_code == 401
    assert renderer.sent == []


@pytest.mark.asyncio
async def test_route_refuses_everyone_when_its_key_is_unset(
    client: httpx.AsyncClient, renderer: FakeRenderer, buyer: BotUser
) -> None:
    with patch.object(Settings, "purchase_notify_api_key", None):
        resp = await client.post("/billing/purchase-charged", json=PAYLOAD, headers=KEY)

    assert resp.status_code == 503
    assert renderer.sent == []


@pytest.mark.asyncio
async def test_platform_must_be_known(
    client: httpx.AsyncClient, renderer: FakeRenderer, buyer: BotUser
) -> None:
    resp = await client.post(
        "/billing/purchase-charged", json={**PAYLOAD, "platform": "sms"}, headers=KEY
    )

    assert resp.status_code == 422
