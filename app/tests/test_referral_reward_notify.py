"""The shop tells the bot a referrer was rewarded; the bot congratulates them."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import referral_notify
from apps.bots.common.models import BotUser
from apps.bots.common.renderer_registry import _renderers
from server.config import Settings

KEY = {"x-api-key": "secret-key"}
PAYLOAD = {"referrer_user_id": "usso-1", "invitee_user_id": "usso-2", "coins": "30"}
# Conversational copy since 36eaf4c (2026-10-27, owner's bot copy rewrite).
FA_MESSAGE = "🎉 دوستت به میرزا پیوست و ۳۰ سکه هدیه گرفتی!"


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
def referrer(db: None):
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
async def test_referrer_gets_the_exact_persian_message(
    client: httpx.AsyncClient, renderer: FakeRenderer, referrer: BotUser
) -> None:
    resp = await client.post("/billing/referral-reward", json=PAYLOAD, headers=KEY)

    assert resp.json() == {"status": "sent"}
    assert renderer.sent == [(12345, FA_MESSAGE)]


@pytest.mark.asyncio
async def test_english_referrer_gets_english_message(
    client: httpx.AsyncClient, renderer: FakeRenderer, referrer: BotUser
) -> None:
    referrer.preferred_language = "en"

    await client.post("/billing/referral-reward", json=PAYLOAD, headers=KEY)

    assert "30 coins" in renderer.sent[0][1]


@pytest.mark.asyncio
async def test_bale_referrer_uses_the_bale_renderer(
    client: httpx.AsyncClient, referrer: BotUser
) -> None:
    referrer.platform = "bale"
    telegram, bale = FakeRenderer(), FakeRenderer()
    bale.platform = "bale"
    _renderers["TgBot"], _renderers["BaleBot"] = telegram, bale
    try:
        await client.post("/billing/referral-reward", json=PAYLOAD, headers=KEY)
    finally:
        _renderers.pop("TgBot")
        _renderers.pop("BaleBot")

    assert telegram.sent == []
    assert len(bale.sent) == 1


@pytest.mark.asyncio
async def test_redelivery_for_the_same_invitee_is_ignored(
    client: httpx.AsyncClient, renderer: FakeRenderer, referrer: BotUser
) -> None:
    redis = MagicMock()
    redis.set = AsyncMock(side_effect=[True, None])
    with patch.object(referral_notify, "get_redis", return_value=redis):
        first = await client.post("/billing/referral-reward", json=PAYLOAD, headers=KEY)
        second = await client.post(
            "/billing/referral-reward", json=PAYLOAD, headers=KEY
        )

    assert first.json() == {"status": "sent"}
    assert second.json() == {"status": "duplicate"}
    assert len(renderer.sent) == 1


@pytest.mark.asyncio
async def test_unknown_referrer_or_no_renderer_is_skipped(
    client: httpx.AsyncClient, renderer: FakeRenderer, referrer: BotUser
) -> None:
    with patch.object(BotUser, "find_one", AsyncMock(return_value=None)):
        unknown = await client.post(
            "/billing/referral-reward", json=PAYLOAD, headers=KEY
        )
    assert unknown.json() == {"status": "skipped"}

    with patch.dict(_renderers, clear=True):
        no_bot = await client.post(
            "/billing/referral-reward", json=PAYLOAD, headers=KEY
        )
    assert no_bot.json() == {"status": "skipped"}
    assert renderer.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"x-api-key": "wrong"}])
async def test_requires_the_shop_key(
    client: httpx.AsyncClient, renderer: FakeRenderer, referrer: BotUser, headers
) -> None:
    resp = await client.post("/billing/referral-reward", json=PAYLOAD, headers=headers)

    assert resp.status_code == 401
    assert renderer.sent == []
