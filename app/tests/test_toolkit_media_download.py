"""
Converted files are read reliably, and toolkit errors keep their cause.

MIRZA-BOT-D/F/H: the bot read a freshly converted DOCX ~150 ms after
/convert answered and got a 404 from storage, then gave up. Retries must use
a fresh signed URL each time (an edge can cache the 404 for one URL), and
neither logs nor errors may contain the signed URL.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from utils.clients import toolkit
from utils.clients.toolkit import (
    MediaContentUnavailableError,
    ToolkitRequestError,
    convert_artifact,
    create_markdown_artifact,
    download_media_storage_uri,
)

RealAsyncClient = httpx.AsyncClient
SECRET = "AWSAccessKeyId=AKIDEXAMPLE&Signature=s3cr3t"


@pytest.fixture(autouse=True)
def _enabled_logger() -> Iterator[None]:
    """Re-enable our logger: dictConfig disabled those created before it ran."""
    log = logging.getLogger("utils.clients.toolkit")
    previous, log.disabled = log.disabled, False
    yield
    log.disabled = previous


def _signed_urls(count: int) -> list[str]:
    return [f"https://rfs.test/media/f{n}?{SECRET}{n}" for n in range(count)]


def _storage(statuses: list[int | Exception]) -> tuple[object, list[str]]:
    """Fake storage answering each GET with the next status (or error)."""
    seen: list[str] = []
    answers = iter(statuses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, content=b"docx-bytes" if answer == 200 else b"")

    transport = httpx.MockTransport(handler)

    def factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return RealAsyncClient(*args, transport=transport, **kwargs)

    return factory, seen


@pytest.mark.asyncio
async def test_download_retries_a_fresh_signed_url_after_404(caplog) -> None:
    factory, seen = _storage([404, 200])
    urls = _signed_urls(2)
    with (
        patch(
            "utils.clients.toolkit.MediaClient.signed_url", AsyncMock(side_effect=urls)
        ) as signed_url,
        patch("utils.clients.toolkit.httpx.AsyncClient", side_effect=factory),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()) as sleep,
        caplog.at_level(logging.WARNING),
    ):
        data = await download_media_storage_uri("media:file-1")

    assert data == b"docx-bytes"
    assert signed_url.await_count == 2
    assert seen == urls  # a new signature for every attempt
    sleep.assert_awaited_once_with(0.25)
    assert "media.download_retry file_id=file-1 attempt=1/5 status=404" in caplog.text
    assert "Signature" not in caplog.text


@pytest.mark.asyncio
async def test_download_gives_up_with_a_typed_error_and_no_signed_url(caplog) -> None:
    factory, seen = _storage([404] * 5)
    with (
        patch(
            "utils.clients.toolkit.MediaClient.signed_url",
            AsyncMock(side_effect=_signed_urls(5)),
        ),
        patch("utils.clients.toolkit.httpx.AsyncClient", side_effect=factory),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()) as sleep,
        caplog.at_level(logging.WARNING),
        pytest.raises(MediaContentUnavailableError) as excinfo,
    ):
        await download_media_storage_uri("media:file-2")

    error = excinfo.value
    assert (error.file_id, error.status, error.attempts) == ("file-2", 404, 5)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert "Signature" not in str(error)
    assert len(seen) == 5
    assert [call.args[0] for call in sleep.await_args_list] == [0.25, 0.5, 1.0, 2.0]
    assert "media.download_failed file_id=file-2 attempts=5 status=404" in caplog.text
    assert "Signature" not in caplog.text


@pytest.mark.asyncio
async def test_download_does_not_retry_a_forbidden_object() -> None:
    factory, seen = _storage([403])
    with (
        patch(
            "utils.clients.toolkit.MediaClient.signed_url",
            AsyncMock(side_effect=_signed_urls(1)),
        ),
        patch("utils.clients.toolkit.httpx.AsyncClient", side_effect=factory),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()) as sleep,
        pytest.raises(MediaContentUnavailableError) as excinfo,
    ):
        await download_media_storage_uri("media:file-3")

    assert excinfo.value.status == 403
    assert excinfo.value.attempts == 1
    assert len(seen) == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_download_retries_transport_errors_and_media_lookup_404() -> None:
    factory, seen = _storage([httpx.ConnectError("reset"), 200])
    lookup_404 = httpx.HTTPStatusError(
        "not found",
        request=httpx.Request("GET", "http://media:8000/f/file-4"),
        response=httpx.Response(404),
    )
    urls = _signed_urls(2)
    with (
        patch(
            "utils.clients.toolkit.MediaClient.signed_url",
            AsyncMock(side_effect=[lookup_404, *urls]),
        ) as signed_url,
        patch("utils.clients.toolkit.httpx.AsyncClient", side_effect=factory),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()),
    ):
        data = await download_media_storage_uri("media:file-4")

    assert data == b"docx-bytes"
    assert signed_url.await_count == 3
    assert seen == urls


@pytest.mark.asyncio
async def test_download_attempts_can_be_limited() -> None:
    factory, seen = _storage([404, 404])
    with (
        patch(
            "utils.clients.toolkit.MediaClient.signed_url",
            AsyncMock(side_effect=_signed_urls(2)),
        ),
        patch("utils.clients.toolkit.httpx.AsyncClient", side_effect=factory),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()),
        pytest.raises(MediaContentUnavailableError) as excinfo,
    ):
        await download_media_storage_uri("media:file-5", attempts=2)

    assert excinfo.value.attempts == 2
    assert len(seen) == 2


def _toolkit_returning(response: httpx.Response) -> object:
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)

    @asynccontextmanager
    async def fake_toolkit_client(**_: object) -> AsyncIterator[AsyncMock]:
        yield client

    return fake_toolkit_client


def _error_response(status: int, **kwargs: object) -> httpx.Response:
    return httpx.Response(
        status,
        request=httpx.Request("POST", "http://ai-toolkit:8000/api/ai/v1/convert"),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_convert_error_logs_status_and_code_but_not_the_body(caplog) -> None:
    # A generic toolkit 500 echoes the exception text, signed URL included.
    response = _error_response(
        500,
        json={
            "message": f"Client error '404 Not Found' for url 'https://rfs.test/x?{SECRET}'",
            "error_code": "internal_error",
        },
    )
    with (
        patch("utils.clients.toolkit.toolkit_client", _toolkit_returning(response)),
        caplog.at_level(logging.WARNING),
        pytest.raises(ToolkitRequestError) as excinfo,
    ):
        await convert_artifact("artifact-1", "docx")

    error = excinfo.value
    assert (error.operation, error.status, error.error_code) == (
        "convert",
        500,
        "internal_error",
    )
    assert "Signature" not in str(error)
    assert (
        "toolkit.convert rejected status=500 error_code=internal_error "
        "subject=artifact_id=artifact-1 target=docx"
    ) in caplog.text
    assert "Signature" not in caplog.text


@pytest.mark.asyncio
async def test_artifact_create_error_is_typed() -> None:
    response = _error_response(402, json={"error": {"code": "insufficient_quota"}})
    with (
        patch("utils.clients.toolkit.toolkit_client", _toolkit_returning(response)),
        pytest.raises(ToolkitRequestError) as excinfo,
    ):
        await create_markdown_artifact("# x")

    assert excinfo.value.operation == "artifact_create"
    assert excinfo.value.error_code == "insufficient_quota"


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"content": b"<html>bad gateway</html>"}, "-"),
        ({"json": ["not", "a", "dict"]}, "-"),
        ({"json": {"error": ""}}, "-"),
        ({"json": {"code": "busy"}}, "busy"),
        ({"json": {"error": "x" * 100}}, "x" * 64),
    ],
)
def test_toolkit_error_code_extraction(kwargs: dict, expected: str) -> None:
    assert toolkit._toolkit_error_code(_error_response(502, **kwargs)) == expected


# --- ai-toolkit 0.1.86 typed /convert errors ---------------------------------


def _toolkit_answering(*responses: httpx.Response) -> tuple[object, AsyncMock]:
    client = AsyncMock()
    client.post = AsyncMock(side_effect=list(responses))

    @asynccontextmanager
    async def fake_toolkit_client(**_: object) -> AsyncIterator[AsyncMock]:
        yield client

    return fake_toolkit_client, client


def _converted() -> httpx.Response:
    return _error_response(200, json={"uid": "docx-1", "storage_uri": "media:f1"})


def _toolkit_error(status: int, code: str, retry_after: str | None) -> httpx.Response:
    # The body shape of fastapi-mongo-base's BaseHTTPException handler.
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return _error_response(
        status,
        headers=headers,
        json={
            "message": "The file is not ready yet.",
            "error_code": code,
            "detail": f"Content of artifact a1 could not be read ({SECRET})",
        },
    )


@pytest.mark.asyncio
async def test_convert_honours_retry_after_on_a_transient_503(caplog) -> None:
    busy = _toolkit_error(503, "artifact_content_unavailable", "5")
    fake, client = _toolkit_answering(busy, _converted())
    with (
        patch("utils.clients.toolkit.toolkit_client", fake),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()) as sleep,
        caplog.at_level(logging.WARNING),
    ):
        result = await convert_artifact("a1", "docx")

    assert result["storage_uri"] == "media:f1"
    assert client.post.await_count == 2
    sleep.assert_awaited_once_with(5.0)
    assert (
        "toolkit.convert retry status=503 error_code=artifact_content_unavailable "
        "attempt=1/2 retry_in=5.0s subject=artifact_id=a1 target=docx"
    ) in caplog.text
    assert "Signature" not in caplog.text


@pytest.mark.asyncio
async def test_convert_gives_up_after_one_retry_with_the_typed_code() -> None:
    busy = _toolkit_error(503, "artifact_storage_unavailable", "5")
    fake, client = _toolkit_answering(busy, busy)
    with (
        patch("utils.clients.toolkit.toolkit_client", fake),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()) as sleep,
        pytest.raises(ToolkitRequestError) as excinfo,
    ):
        await convert_artifact("a1", "pdf")

    assert (excinfo.value.status, excinfo.value.error_code) == (
        503,
        "artifact_storage_unavailable",
    )
    assert client.post.await_count == 2
    sleep.assert_awaited_once_with(5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "retry_after"),
    [
        (502, "artifact_content_unreadable", None),
        (502, "artifact_storage_rejected", None),
        (422, "conversion_failed", None),
        (503, "artifact_content_unavailable", None),
        (503, "artifact_content_unavailable", "120"),
        (503, "artifact_content_unavailable", "soon"),
        (503, "artifact_content_unavailable", "-1"),
    ],
)
async def test_convert_does_not_retry_permanent_or_long_waits(
    status: int, code: str, retry_after: str | None
) -> None:
    fake, client = _toolkit_answering(_toolkit_error(status, code, retry_after))
    with (
        patch("utils.clients.toolkit.toolkit_client", fake),
        patch("utils.clients.toolkit.asyncio.sleep", AsyncMock()) as sleep,
        pytest.raises(ToolkitRequestError) as excinfo,
    ):
        await convert_artifact("a1", "docx")

    assert (excinfo.value.status, excinfo.value.error_code) == (status, code)
    assert client.post.await_count == 1
    sleep.assert_not_awaited()
