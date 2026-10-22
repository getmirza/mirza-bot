from __future__ import annotations

import base64
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apps.bots import blog_image_prompt
from apps.bots.blog_image_prompt import BlogImageError
from server.config import Settings

PNG = b"\x89PNG\r\n\x1a\nfake-image"
PNG_B64 = base64.b64encode(PNG).decode()


@asynccontextmanager
async def _toolkit(client: AsyncMock) -> AsyncGenerator[AsyncMock]:
    yield client


def _toolkit_answer(response: httpx.Response) -> tuple[AsyncMock, object]:
    response.request = httpx.Request(
        "POST", "http://ai-toolkit:8000/api/ai/v1/openai/v1/images/generations"
    )
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)
    return client, patch.object(
        blog_image_prompt, "toolkit_client", return_value=_toolkit(client)
    )


def _media() -> tuple[object, object]:
    upload = patch(
        "utils.clients.media.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://media/blog.png", "file-1")),
    )
    public = patch("utils.clients.media.MediaClient.set_public_read", AsyncMock())
    return upload, public


def _image_host(handler: object) -> object:
    real_client = httpx.AsyncClient

    def factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    return patch.object(blog_image_prompt.httpx, "AsyncClient", factory)


def _no_image_host(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("data: and base64 images must not be fetched over HTTP")


async def _generate() -> str:
    return await blog_image_prompt.generate_and_store_blog_image(
        title="Persian OCR",
        topic="OCR",
        excerpt="excerpt",
        visual_metaphor="paper",
    )


@pytest.mark.skipif(
    bool(os.getenv("BLOG_IMAGE_MODEL")), reason="explicit BLOG_IMAGE_MODEL set"
)
def test_default_model_is_the_openrouter_catalog_id() -> None:
    # AI Toolkit's catalog lists OpenRouter image models as
    # "openrouter/<vendor>/<model>"; "openai/gpt-5-image-mini" never matched.
    assert Settings.blog_image_model == "openrouter/openai/gpt-5-image-mini"


@pytest.mark.asyncio
async def test_data_url_is_decoded_locally_and_url_format_is_kept() -> None:
    client, toolkit = _toolkit_answer(
        httpx.Response(
            200, json={"data": [{"url": f"data:image/png;base64,{PNG_B64}"}]}
        )
    )
    upload, public = _media()
    with (
        toolkit,
        upload as upload_mock,
        public as public_mock,
        _image_host(_no_image_host),
    ):
        url = await _generate()

    assert url == "https://media/blog.png"
    body = client.post.await_args.kwargs["json"]
    assert client.post.await_args.args[0] == "/openai/v1/images/generations"
    assert body["model"] == Settings.blog_image_model
    # b64_json makes AI Toolkit answer 502 when the provider returns a URL.
    assert body["response_format"] == "url"
    assert upload_mock.await_args.args[0] == PNG
    public_mock.assert_awaited_once_with("file-1")


@pytest.mark.asyncio
async def test_b64_json_item_is_decoded() -> None:
    _client, toolkit = _toolkit_answer(
        httpx.Response(200, json={"data": [{"b64_json": PNG_B64}]})
    )
    upload, public = _media()
    with toolkit, upload as upload_mock, public, _image_host(_no_image_host):
        await _generate()

    assert upload_mock.await_args.args[0] == PNG


@pytest.mark.asyncio
async def test_http_image_url_is_downloaded() -> None:
    _client, toolkit = _toolkit_answer(
        httpx.Response(200, json={"data": [{"url": "https://img.example/a.png"}]})
    )
    upload, public = _media()
    with (
        toolkit,
        upload as upload_mock,
        public,
        _image_host(lambda _request: httpx.Response(200, content=PNG)),
    ):
        await _generate()

    assert upload_mock.await_args.args[0] == PNG


@pytest.mark.asyncio
async def test_toolkit_rejection_carries_status_model_and_body() -> None:
    _client, toolkit = _toolkit_answer(
        httpx.Response(
            400,
            json={
                "error": {
                    "message": "Unknown or unavailable image model",
                    "type": "invalid_request_error",
                }
            },
        )
    )
    upload, public = _media()
    with (
        toolkit,
        upload as upload_mock,
        public,
        pytest.raises(BlogImageError) as raised,
    ):
        await _generate()

    assert raised.value.status_code == 400
    assert raised.value.stage == "generate"
    assert raised.value.model == Settings.blog_image_model
    assert "status=400" in str(raised.value)
    assert Settings.blog_image_model in str(raised.value)
    assert "Unknown or unavailable image model" in str(raised.value)
    upload_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_download_failure_keeps_presigned_query_out_of_the_error() -> None:
    signed = "https://img.example/a.png?X-Amz-Signature=secret-signature"
    _client, toolkit = _toolkit_answer(
        httpx.Response(200, json={"data": [{"url": signed}]})
    )
    upload, public = _media()
    with (
        toolkit,
        upload,
        public,
        _image_host(lambda _request: httpx.Response(403)),
        pytest.raises(BlogImageError) as raised,
    ):
        await _generate()

    message = str(raised.value)
    assert "host=img.example" in message
    assert "status=403" in message
    assert "secret-signature" not in message
    assert raised.value.__suppress_context__ is True
    assert (raised.value.stage, raised.value.status_code) == ("download", 403)


@pytest.mark.asyncio
async def test_download_transport_error_keeps_its_cause_without_the_query() -> None:
    signed = "https://img.example/a.png?X-Amz-Signature=secret-signature"
    _client, toolkit = _toolkit_answer(
        httpx.Response(200, json={"data": [{"url": signed}]})
    )

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Name or service not known for {request.url}")

    upload, public = _media()
    with (
        toolkit,
        upload,
        public,
        _image_host(unreachable),
        pytest.raises(BlogImageError) as raised,
    ):
        await _generate()

    message = str(raised.value)
    assert "error=ConnectError" in message
    assert "Name or service not known" in message
    assert "secret-signature" not in message
    assert (raised.value.stage, raised.value.status_code) == ("download", None)


@pytest.mark.parametrize(
    "payload",
    [
        ["not", "an", "object"],
        {"data": []},
        {"data": [{"revised_prompt": "no image"}]},
        {"data": [{"b64_json": "%%%not-base64%%%"}]},
        {"data": [{"url": f"data:text/plain;base64,{PNG_B64}"}]},
        {"data": [{"url": "data:image/png,not-base64-encoded"}]},
    ],
)
@pytest.mark.asyncio
async def test_unusable_image_payloads_raise_value_error(payload: object) -> None:
    _client, toolkit = _toolkit_answer(httpx.Response(200, json=payload))
    upload, public = _media()
    with (
        toolkit,
        upload as upload_mock,
        public,
        _image_host(_no_image_host),
        pytest.raises(ValueError, match="Image generation returned"),
    ):
        await _generate()

    upload_mock.assert_not_awaited()
