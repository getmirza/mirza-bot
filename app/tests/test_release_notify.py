"""CI posts a build artifact; the bot sends it to the admin chat as a document."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from apps.bots.common import release_notify
from apps.bots.common.renderer_registry import _renderers
from server.config import Settings

KEY = {"x-api-key": "release-key", "content-type": "application/octet-stream"}
URL = "/releases/artifact"
APK = b"PK\x03\x04fake-apk"


class FakeRenderer:
    platform = "telegram"

    def __init__(self) -> None:
        self.docs: list[tuple[int | str, bytes, str, str | None]] = []

    async def send_document(self, chat_id, file_data, file_name, caption=None, **_kw):
        self.docs.append((chat_id, file_data, file_name, caption))
        return MagicMock(id=1)


@pytest.fixture
def renderer():
    fake = FakeRenderer()
    saved = dict(_renderers)
    _renderers.clear()
    _renderers["MirzaBenevisBot"] = fake
    yield fake
    _renderers.clear()
    _renderers.update(saved)


@pytest.fixture(autouse=True)
def _keys():
    with (
        patch.object(Settings, "release_notify_api_key", "release-key"),
        patch.object(Settings, "webhook_api_key", "general-webhook-key"),
        patch.object(Settings, "admin_chat_id", "777"),
    ):
        yield


@pytest.mark.asyncio
async def test_sends_apk_to_admin_chat(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    resp = await client.post(
        URL,
        params={"file_name": "mirza-flow-0.1.0-debug.apk", "caption": "build 12"},
        content=APK,
        headers=KEY,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "sent"}
    assert renderer.docs == [(777, APK, "mirza-flow-0.1.0-debug.apk", "build 12")]


@pytest.mark.asyncio
async def test_rejects_missing_or_wrong_key(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    params = {"file_name": "a.apk"}
    no_key = await client.post(URL, params=params, content=APK)
    general = await client.post(
        URL, params=params, content=APK, headers={"x-api-key": "general-webhook-key"}
    )
    assert no_key.status_code == 401
    assert general.status_code == 401
    assert renderer.docs == []


@pytest.mark.asyncio
async def test_unconfigured_key_fails_closed(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    with patch.object(Settings, "release_notify_api_key", None):
        resp = await client.post(
            URL, params={"file_name": "a.apk"}, content=APK, headers=KEY
        )
    assert resp.status_code == 503
    assert renderer.docs == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["../etc/passwd.apk", "evil.sh", ".hidden.apk", "a b.apk", ""]
)
async def test_rejects_unsafe_file_names(
    client: httpx.AsyncClient, renderer: FakeRenderer, name: str
) -> None:
    resp = await client.post(URL, params={"file_name": name}, content=APK, headers=KEY)
    assert resp.status_code == 422
    assert renderer.docs == []


@pytest.mark.asyncio
async def test_rejects_empty_body(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    resp = await client.post(
        URL, params={"file_name": "a.apk"}, content=b"", headers=KEY
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_rejects_oversized_body(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    with patch.object(release_notify, "MAX_ARTIFACT_BYTES", 4):
        resp = await client.post(
            URL, params={"file_name": "a.apk"}, content=b"12345", headers=KEY
        )
    assert resp.status_code == 413
    assert renderer.docs == []


@pytest.mark.asyncio
async def test_no_admin_chat_is_503(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    with patch.object(Settings, "admin_chat_id", None):
        resp = await client.post(
            URL, params={"file_name": "a.apk"}, content=APK, headers=KEY
        )
    assert resp.status_code == 503
    assert renderer.docs == []


@pytest.mark.asyncio
async def test_bale_uses_bale_admin_chat(
    client: httpx.AsyncClient, renderer: FakeRenderer
) -> None:
    with patch.object(Settings, "bale_admin_chat_id", "999"):
        resp = await client.post(
            URL,
            params={"file_name": "a.apk", "platform": "bale"},
            content=APK,
            headers=KEY,
        )
    assert resp.status_code == 200
    assert renderer.docs[0][0] == 999
