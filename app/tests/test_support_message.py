"""Signed-in app users send a support message; the bot posts it to the admin chat."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from apps.bots.common import support_api as support
from apps.bots.common.renderer_registry import _renderers
from server.config import Settings
from server.server import app as fastapi_app

URL = "/support/message"


class FakeRenderer:
    def __init__(self, platform: str, fail: bool = False) -> None:
        self.platform = platform
        self.fail = fail
        self.sent: list[tuple[int | str, str]] = []

    async def send_text(self, chat_id, text_value, **_kw):
        if self.fail:
            raise RuntimeError("bot down")
        self.sent.append((chat_id, text_value))
        return SimpleNamespace(id=1)


@pytest.fixture
def bots():
    bale, tg = FakeRenderer("bale"), FakeRenderer("telegram")
    saved = dict(_renderers)
    _renderers.clear()
    _renderers.update({"MirzaBale": bale, "MirzaTelegram": tg})
    yield bale, tg
    _renderers.clear()
    _renderers.update(saved)


@pytest.fixture(autouse=True)
def _env():
    user = SimpleNamespace(uid="u-1")
    fastapi_app.dependency_overrides[support._auth] = lambda: user
    support._recent.clear()
    with (
        patch.object(Settings, "admin_chat_id", "777"),
        patch.object(Settings, "bale_admin_chat_id", "888"),
    ):
        yield
    fastapi_app.dependency_overrides.pop(support._auth, None)
    support._recent.clear()


@pytest.mark.asyncio
async def test_sends_to_bale_admin_with_escaped_text(
    client: httpx.AsyncClient, bots
) -> None:
    bale, tg = bots
    resp = await client.post(
        URL,
        json={
            "text": "ضبط <b>گم</b> شد",
            "contact": "0912",
            "app": "qalam",
            "app_version": "0.9.33",
        },
    )
    assert resp.status_code == 202, resp.text
    assert tg.sent == []
    [(chat, text)] = bale.sent
    assert chat == 888
    assert support.SUPPORT_ADMIN_TAG in text
    assert (
        "user: u-1" in text and "contact: 0912" in text and "app: qalam 0.9.33" in text
    )
    assert "&lt;b&gt;گم&lt;/b&gt;" in text and "<b>" not in text


@pytest.mark.asyncio
async def test_falls_back_to_telegram(client: httpx.AsyncClient, bots) -> None:
    bale, tg = bots
    bale.fail = True
    resp = await client.post(URL, json={"text": "سلام"})
    assert resp.status_code == 202
    assert tg.sent and tg.sent[0][0] == 777


@pytest.mark.asyncio
async def test_rate_limited(client: httpx.AsyncClient, bots) -> None:
    first = await client.post(URL, json={"text": "a"})
    second = await client.post(URL, json={"text": "b"})
    assert first.status_code == 202
    assert second.status_code == 429


@pytest.mark.asyncio
async def test_undelivered_does_not_count(client: httpx.AsyncClient, bots) -> None:
    bale, tg = bots
    bale.fail = tg.fail = True
    assert (await client.post(URL, json={"text": "a"})).status_code == 503
    bale.fail = False
    assert (await client.post(URL, json={"text": "a"})).status_code == 202


@pytest.mark.asyncio
async def test_validation(client: httpx.AsyncClient, bots) -> None:
    assert (await client.post(URL, json={"text": ""})).status_code == 422
    assert (await client.post(URL, json={"text": "x" * 2001})).status_code == 422


@pytest.mark.asyncio
async def test_requires_sign_in(client: httpx.AsyncClient, bots) -> None:
    fastapi_app.dependency_overrides.pop(support._auth, None)
    resp = await client.post(URL, json={"text": "hi"})
    assert resp.status_code in (401, 403)
    assert bots[0].sent == [] and bots[1].sent == []
