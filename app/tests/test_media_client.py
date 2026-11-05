"""
Unit tests for apps.ai.clients.MediaClient.upload.

Validates: Requirements 16.1, 16.2, 16.3
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from utils.clients import MediaClient


def _mock_response(
    *, status_code: int = 200, json_data: dict | None = None
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            message=f"HTTP {status_code}",
            request=MagicMock(),
            response=resp,
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


def _make_mock_httpx_client(upload_resp: MagicMock, probe_resp: MagicMock) -> AsyncMock:
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=upload_resp)
    mock_client.patch = AsyncMock()
    mock_client.head = AsyncMock(return_value=probe_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return mock_client


@pytest.mark.asyncio
async def test_upload_returns_media_url_not_s3_location() -> None:
    media_url = "https://media.example.com/api/media/v1/f/file-123/test.pdf"
    upload_resp = _mock_response(
        json_data={"uid": "file-123", "url": media_url},
    )
    probe_resp = _mock_response()
    mock_client = _make_mock_httpx_client(upload_resp, probe_resp)

    with patch("utils.clients.media.httpx.AsyncClient", return_value=mock_client):
        result = await MediaClient.upload(
            b"file-content", "test.pdf", user_id="user-1"
        )

    assert result == media_url
    assert "rfs." not in result
    assert "AWSAccessKeyId" not in result
    # Media reads ``blocking`` from the query string only; a form field of
    # that name is dropped, which left bot uploads racing their readers.
    assert mock_client.post.await_args.kwargs["params"] == {"blocking": "true"}
    assert mock_client.post.await_args.kwargs["data"] == {
        "filename": "test.pdf",
        "user_id": "user-1",
    }
    assert mock_client.head.await_count == 1
    assert mock_client.head.await_args_list[0].args == ("/f/file-123",)
    mock_client.patch.assert_not_called()


@pytest.mark.asyncio
async def test_upload_retries_transport_error_on_head_probe() -> None:
    media_url = "https://media.example.com/api/media/v1/f/file-retry/voice.ogg"
    upload_resp = _mock_response(
        json_data={"uid": "file-retry", "url": media_url},
    )
    probe_ok = _mock_response()
    mock_client = _make_mock_httpx_client(upload_resp, probe_ok)
    mock_client.head = AsyncMock(
        side_effect=[httpx.RemoteProtocolError("peer closed"), probe_ok]
    )

    with (
        patch("utils.clients.media.httpx.AsyncClient", return_value=mock_client),
        patch("utils.clients.media.asyncio.sleep", AsyncMock()),
    ):
        result = await MediaClient.upload(
            b"ogg", "voice.ogg", user_id="user-1"
        )

    assert result == media_url
    assert mock_client.head.await_count == 2


@pytest.mark.asyncio
async def test_upload_falls_back_to_constructed_media_url() -> None:
    upload_resp = _mock_response(json_data={"uid": "file-789"})
    probe_resp = _mock_response()
    mock_client = _make_mock_httpx_client(upload_resp, probe_resp)

    with (
        patch("utils.clients.media.httpx.AsyncClient", return_value=mock_client),
        patch(
            "utils.clients.media.Settings.media_base_url",
            "https://media.example.com/api/media/v1",
        ),
    ):
        result = await MediaClient.upload(
            b"file-content", "missing.pdf", user_id="user-1"
        )

    assert result == "https://media.example.com/api/media/v1/f/file-789/missing.pdf"


@pytest.mark.asyncio
async def test_upload_repairs_media_url_without_filename() -> None:
    upload_resp = _mock_response(
        json_data={
            "uid": "file-md",
            "url": "https://media.example.com/api/media/v1/f/file-md",
        },
    )
    probe_resp = _mock_response()
    mock_client = _make_mock_httpx_client(upload_resp, probe_resp)

    with (
        patch("utils.clients.media.httpx.AsyncClient", return_value=mock_client),
        patch(
            "utils.clients.media.Settings.media_base_url",
            "https://media.example.com/api/media/v1",
        ),
    ):
        result = await MediaClient.upload(
            b"# Report\n", "report.md", user_id="user-1"
        )

    assert result == "https://media.example.com/api/media/v1/f/file-md/report.md"


@pytest.mark.asyncio
async def test_upload_includes_user_and_workspace_id() -> None:
    """
    Without user_id, media attributes every upload to mirza-bot's own key.

    That's the shared service-key identity, not the actual Telegram user
    uploading -- no user/workspace ever owns the file.
    """
    upload_resp = _mock_response(
        json_data={
            "uid": "file-1",
            "url": "https://media.example.com/f/file-1/test.pdf",
        },
    )
    probe_resp = _mock_response()
    mock_client = _make_mock_httpx_client(upload_resp, probe_resp)

    with patch("utils.clients.media.httpx.AsyncClient", return_value=mock_client):
        await MediaClient.upload(
            b"file-content",
            "test.pdf",
            user_id="telegram-user-1",
            workspace_id="ws-1",
        )

    sent_data = mock_client.post.call_args.kwargs["data"]
    assert sent_data["user_id"] == "telegram-user-1"
    assert sent_data["workspace_id"] == "ws-1"


@pytest.mark.asyncio
async def test_upload_rejects_missing_owner() -> None:
    with pytest.raises(ValueError, match="requires an owner user_id"):
        await MediaClient.upload(b"file-content", "test.pdf")


def test_media_file_url_builds_media_host_path() -> None:
    with patch(
        "utils.clients.media.Settings.media_base_url",
        "https://media.uln.me/api/media/v1",
    ):
        assert MediaClient.media_file_url("abc") == (
            "https://media.uln.me/api/media/v1/f/abc"
        )
        assert MediaClient.media_file_url("abc", "note.md") == (
            "https://media.uln.me/api/media/v1/f/abc/note.md"
        )


@pytest.mark.asyncio
async def test_set_public_read_patches_permission() -> None:
    response = _mock_response()
    mock_client = _make_mock_httpx_client(_mock_response(), _mock_response())
    mock_client.patch.return_value = response

    with patch("utils.clients.media.httpx.AsyncClient", return_value=mock_client):
        result = await MediaClient.set_public_read("file-123")

    assert result is None
    mock_client.patch.assert_awaited_once_with(
        "/f/file-123",
        json={"public_permission": {"permission": 10}},
    )
    response.raise_for_status.assert_called_once_with()


@pytest.mark.asyncio
async def test_set_public_read_raises_http_error() -> None:
    response = _mock_response(status_code=403)
    mock_client = _make_mock_httpx_client(_mock_response(), _mock_response())
    mock_client.patch.return_value = response

    with (
        patch("utils.clients.media.httpx.AsyncClient", return_value=mock_client),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await MediaClient.set_public_read("file-denied")

    response.raise_for_status.assert_called_once_with()
