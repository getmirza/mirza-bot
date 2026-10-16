"""The shop tells the bot a user received a gift; the bot messages them."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import referral_notify
from apps.bots.common.models import BotUser
from apps.bots.common.renderer_registry import _renderers
from server.config import Settings

KEY = {"x-api-key": "secret-key"}
SIGNUP = {"user_id": "usso-1", "source": "signup", "coins": "50", "days": 14}
INVITEE = {**SIGNUP, "source": "referral_invitee"}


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
    _renderers["MirzaBenevisBot"] = fake
    yield fake
    _renderers.pop("MirzaBenevisBot", None)


@pytest.fixture
def bot_user(db: None):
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
def _no_redis():
    with (
        patch.object(referral_notify, "get_redis", return_value=None),
        patch.object(Settings, "purchase_notify_api_key", "secret-key"),
    ):
        yield


@pytest.mark.asyncio
async def test_signup_gift_message_names_coins_and_days(
    client: httpx.AsyncClient, renderer: FakeRenderer, bot_user: BotUser
) -> None:
    resp = await client.post("/billing/gift-notice", json=SIGNUP, headers=KEY)

    assert resp.json() == {"status": "sent"}
    chat_id, message = renderer.sent[0]
    assert chat_id == 12345
    assert "۵۰" in message
    assert "۱۴" in message


@pytest.mark.asyncio
async def test_invitee_gift_message_differs_from_signup(
    client: httpx.AsyncClient, renderer: FakeRenderer, bot_user: BotUser
) -> None:
    await client.post("/billing/gift-notice", json=SIGNUP, headers=KEY)
    await client.post("/billing/gift-notice", json=INVITEE, headers=KEY)

    assert renderer.sent[0][1] != renderer.sent[1][1]


@pytest.mark.asyncio
async def test_english_user_gets_english_message(
    client: httpx.AsyncClient, renderer: FakeRenderer, bot_user: BotUser
) -> None:
    bot_user.preferred_language = "en"

    await client.post("/billing/gift-notice", json=SIGNUP, headers=KEY)

    assert "50 coins" in renderer.sent[0][1]
    assert "14 days" in renderer.sent[0][1]


@pytest.mark.asyncio
async def test_redelivery_of_the_same_gift_is_ignored(
    client: httpx.AsyncClient, renderer: FakeRenderer, bot_user: BotUser
) -> None:
    redis = MagicMock()
    redis.set = AsyncMock(side_effect=[True, None])
    with patch.object(referral_notify, "get_redis", return_value=redis):
        first = await client.post("/billing/gift-notice", json=SIGNUP, headers=KEY)
        second = await client.post("/billing/gift-notice", json=SIGNUP, headers=KEY)

    assert first.json() == {"status": "sent"}
    assert second.json() == {"status": "duplicate"}
    assert len(renderer.sent) == 1


@pytest.mark.asyncio
async def test_unknown_user_or_unknown_source_is_skipped_or_rejected(
    client: httpx.AsyncClient, renderer: FakeRenderer, bot_user: BotUser
) -> None:
    with patch.object(BotUser, "find_one", AsyncMock(return_value=None)):
        unknown = await client.post("/billing/gift-notice", json=SIGNUP, headers=KEY)
    assert unknown.json() == {"status": "skipped"}

    bad = await client.post(
        "/billing/gift-notice", json={**SIGNUP, "source": "nope"}, headers=KEY
    )
    assert bad.status_code == 422
    assert renderer.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"x-api-key": "wrong"}])
async def test_requires_the_shop_key(
    client: httpx.AsyncClient, renderer: FakeRenderer, bot_user: BotUser, headers
) -> None:
    resp = await client.post("/billing/gift-notice", json=SIGNUP, headers=headers)

    assert resp.status_code in (401, 403)
    assert renderer.sent == []
