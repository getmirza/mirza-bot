"""Unit tests for media_flow.probe_gdrive_content_kind."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import media_flow

GDRIVE_URL = "https://drive.google.com/file/d/abc123/view"


def _response(content_type: str, body: str = "") -> MagicMock:
    resp = MagicMock()
    resp.headers = {"content-type": content_type}

    async def _aiter_text() -> AsyncIterator[str]:
        if body:
            yield body

    resp.aiter_text = _aiter_text
    return resp


def _client_with_stream_sequence(*responses: MagicMock) -> AsyncMock:
    """Build a mock httpx.AsyncClient whose .stream() yields responses in order."""
    remaining = list(responses)

    def _stream(*_args: object, **_kwargs: object):
        resp = remaining.pop(0)

        @asynccontextmanager
        async def _ctx():
            yield resp

        return _ctx()

    client = AsyncMock()
    client.stream = MagicMock(side_effect=_stream)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


@pytest.mark.asyncio
async def test_probe_gdrive_content_kind_direct_video() -> None:
    client = _client_with_stream_sequence(_response("video/mp4"))
    with patch(
        "apps.bots.common.media_flow.httpx.AsyncClient", return_value=client
    ):
        kind = await media_flow.probe_gdrive_content_kind(GDRIVE_URL)
    assert kind == "transcribe"


@pytest.mark.asyncio
async def test_probe_gdrive_content_kind_direct_pdf() -> None:
    client = _client_with_stream_sequence(_response("application/pdf"))
    with patch(
        "apps.bots.common.media_flow.httpx.AsyncClient", return_value=client
    ):
        kind = await media_flow.probe_gdrive_content_kind(GDRIVE_URL)
    assert kind == "ocr"


@pytest.mark.asyncio
async def test_probe_gdrive_content_kind_follows_legacy_confirm_link() -> None:
    """Older Drive interstitials link with a literal `confirm=` query param."""
    interstitial = _response(
        "text/html", 'href="/uc?confirm=T9x&amp;id=abc123"'
    )
    confirmed = _response("audio/mpeg")
    client = _client_with_stream_sequence(interstitial, confirmed)
    with patch(
        "apps.bots.common.media_flow.httpx.AsyncClient", return_value=client
    ):
        kind = await media_flow.probe_gdrive_content_kind(GDRIVE_URL)
    assert kind == "transcribe"
    assert client.stream.call_count == 2


@pytest.mark.asyncio
async def test_probe_gdrive_content_kind_follows_form_confirm_interstitial() -> None:
    """
    Regression test for the real-world "too large to scan" interstitial.

    Current Drive renders a <form action="..."> with hidden id/export/
    confirm/uuid inputs and no literal "confirm=" substring anywhere on the
    page — the legacy href-based regex silently finds nothing on this page,
    which used to make the probe (and the server-side downloader) treat the
    interstitial HTML itself as the file.
    """
    interstitial = _response(
        "text/html",
        '<form id="download-form" '
        'action="https://drive.usercontent.google.com/download" method="get">'
        '<input type="hidden" name="id" value="abc123">'
        '<input type="hidden" name="export" value="download">'
        '<input type="hidden" name="confirm" value="t">'
        '<input type="hidden" name="uuid" value="dead-beef">'
        "</form>",
    )
    confirmed = _response("video/mp4")
    client = _client_with_stream_sequence(interstitial, confirmed)
    with patch(
        "apps.bots.common.media_flow.httpx.AsyncClient", return_value=client
    ):
        kind = await media_flow.probe_gdrive_content_kind(GDRIVE_URL)
    assert kind == "transcribe"
    confirm_call = client.stream.call_args_list[1]
    assert confirm_call.args[1] == (
        "https://drive.usercontent.google.com/download"
        "?id=abc123&export=download&confirm=t&uuid=dead-beef"
    )


@pytest.mark.asyncio
async def test_probe_gdrive_content_kind_defaults_to_ocr_on_error() -> None:
    client = AsyncMock()
    client.stream = MagicMock(side_effect=httpx.ConnectError("boom"))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with patch(
        "apps.bots.common.media_flow.httpx.AsyncClient", return_value=client
    ):
        kind = await media_flow.probe_gdrive_content_kind(GDRIVE_URL)
    assert kind == "ocr"
