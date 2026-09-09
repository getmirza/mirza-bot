"""Tests for the thin AI Toolkit Artifact conversion client."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils.clients.toolkit import (
    convert_artifact,
    convert_markdown_to_format,
    create_markdown_artifact,
    download_markdown_artifact,
    download_media_storage_uri,
    get_artifact,
)


@pytest.mark.asyncio
async def test_get_artifact_gets_uid() -> None:
    client = AsyncMock()
    response = MagicMock()
    response.json.return_value = {"uid": "artifact-1", "storage_uri": "media:x"}
    client.get.return_value = response

    with patch("utils.clients.toolkit.toolkit_client") as toolkit_client:
        toolkit_client.return_value.__aenter__ = AsyncMock(return_value=client)
        toolkit_client.return_value.__aexit__ = AsyncMock(return_value=False)
        result = await get_artifact("artifact-1")

    client.get.assert_awaited_once_with("/artifacts/artifact-1")
    assert result["uid"] == "artifact-1"


@pytest.mark.asyncio
async def test_download_markdown_artifact_requires_storage_uri() -> None:
    with (
        patch(
            "utils.clients.toolkit.get_artifact",
            AsyncMock(return_value={"format": "markdown"}),
        ),
        pytest.raises(ValueError, match="missing storage_uri"),
    ):
        await download_markdown_artifact("artifact-1")


@pytest.mark.asyncio
async def test_download_markdown_artifact_rejects_binary_bytes() -> None:
    with (
        patch(
            "utils.clients.toolkit.get_artifact",
            AsyncMock(return_value={"format": "markdown", "storage_uri": "media:x"}),
        ),
        patch(
            "utils.clients.toolkit.download_media_storage_uri",
            AsyncMock(return_value=b"PK\x03\x04"),
        ),
        pytest.raises(ValueError, match="not Markdown"),
    ):
        await download_markdown_artifact("artifact-1")


@pytest.mark.asyncio
async def test_download_media_storage_uri_rejects_bad_uri() -> None:
    with pytest.raises(ValueError, match="Unsupported storage URI"):
        await download_media_storage_uri("s3://bucket/key")
    with pytest.raises(ValueError, match="missing a file UID"):
        await download_media_storage_uri("media:")


@pytest.mark.asyncio
async def test_convert_markdown_to_format_requires_uid_and_storage() -> None:
    with (
        patch(
            "utils.clients.toolkit.create_markdown_artifact",
            AsyncMock(return_value={}),
        ),
        pytest.raises(ValueError, match="missing uid"),
    ):
        await convert_markdown_to_format("# x", "pdf")

    with (
        patch(
            "utils.clients.toolkit.create_markdown_artifact",
            AsyncMock(return_value={"uid": "a1"}),
        ),
        patch(
            "utils.clients.toolkit.convert_artifact",
            AsyncMock(return_value={}),
        ),
        pytest.raises(ValueError, match="missing storage_uri"),
    ):
        await convert_markdown_to_format("# x", "pdf")


@pytest.mark.asyncio
async def test_download_markdown_artifact_rejects_binary_format() -> None:
    with (
        patch(
            "utils.clients.toolkit.get_artifact",
            AsyncMock(return_value={"format": "docx", "storage_uri": "media:x"}),
        ),
        pytest.raises(ValueError, match="not a text hub"),
    ):
        await download_markdown_artifact("artifact-1")


@pytest.mark.asyncio
async def test_download_markdown_artifact_decodes_text() -> None:
    with (
        patch(
            "utils.clients.toolkit.get_artifact",
            AsyncMock(return_value={"format": "markdown", "storage_uri": "media:md-1"}),
        ),
        patch(
            "utils.clients.toolkit.download_media_storage_uri",
            AsyncMock(return_value=b"# Hub"),
        ),
    ):
        assert await download_markdown_artifact("artifact-1") == "# Hub"


@pytest.mark.asyncio
async def test_create_markdown_artifact_posts_json() -> None:
    client = AsyncMock()
    response = MagicMock()
    response.json.return_value = {"uid": "artifact-1"}
    client.post.return_value = response

    with patch("utils.clients.toolkit.toolkit_client") as toolkit_client:
        toolkit_client.return_value.__aenter__ = AsyncMock(return_value=client)
        toolkit_client.return_value.__aexit__ = AsyncMock(return_value=False)
        result = await create_markdown_artifact(
            "# Report", title="Report", original_name="report.md"
        )

    client.post.assert_awaited_once_with(
        "/artifacts",
        json={
            "format": "markdown",
            "content": "# Report",
            "title": "Report",
            "original_name": "report.md",
        },
    )
    response.raise_for_status.assert_called_once_with()
    assert result == {"uid": "artifact-1"}


@pytest.mark.asyncio
async def test_convert_artifact_posts_artifact_id() -> None:
    client = AsyncMock()
    response = MagicMock()
    response.json.return_value = {"storage_uri": "media:converted-1"}
    client.post.return_value = response

    with patch("utils.clients.toolkit.toolkit_client") as toolkit_client:
        toolkit_client.return_value.__aenter__ = AsyncMock(return_value=client)
        toolkit_client.return_value.__aexit__ = AsyncMock(return_value=False)
        result = await convert_artifact(
            "artifact-1", "docx", user_id="user-9", workspace_id="ws-1"
        )

    client.post.assert_awaited_once_with(
        "/convert",
        json={
            "artifact_id": "artifact-1",
            "target_format": "docx",
            "user_id": "user-9",
            "workspace_id": "ws-1",
        },
    )
    response.raise_for_status.assert_called_once_with()
    assert result == {"storage_uri": "media:converted-1"}


@pytest.mark.asyncio
async def test_download_media_storage_uri_uses_fresh_signed_url() -> None:
    response = MagicMock(content=b"converted-bytes")
    client = AsyncMock()
    client.get.return_value = response
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False

    with (
        patch(
            "utils.clients.toolkit.MediaClient.signed_url",
            AsyncMock(return_value="https://media.test/signed"),
        ) as signed_url,
        patch("utils.clients.toolkit.httpx.AsyncClient", return_value=client),
    ):
        result = await download_media_storage_uri("media:file-1")

    signed_url.assert_awaited_once_with("file-1")
    client.get.assert_awaited_once_with(
        "https://media.test/signed", follow_redirects=True
    )
    response.raise_for_status.assert_called_once_with()
    assert result == b"converted-bytes"


@pytest.mark.asyncio
async def test_convert_markdown_to_format_prefers_existing_artifact() -> None:
    with (
        patch("utils.clients.toolkit.create_markdown_artifact", AsyncMock()) as create,
        patch(
            "utils.clients.toolkit.convert_artifact",
            AsyncMock(return_value={"storage_uri": "media:converted-1"}),
        ) as convert,
        patch(
            "utils.clients.toolkit.download_media_storage_uri",
            AsyncMock(return_value=b"docx-bytes"),
        ) as download,
    ):
        result = await convert_markdown_to_format("", "docx", artifact_id="artifact-1")

    create.assert_not_awaited()
    convert.assert_awaited_once_with(
        "artifact-1", "docx", user_id=None, workspace_id=None
    )
    download.assert_awaited_once_with("media:converted-1")
    assert result == b"docx-bytes"


@pytest.mark.asyncio
async def test_convert_markdown_to_format_creates_artifact_as_fallback() -> None:
    with (
        patch(
            "utils.clients.toolkit.create_markdown_artifact",
            AsyncMock(return_value={"uid": "artifact-new"}),
        ) as create,
        patch(
            "utils.clients.toolkit.convert_artifact",
            AsyncMock(return_value={"storage_uri": "media:converted-2"}),
        ) as convert,
        patch(
            "utils.clients.toolkit.download_media_storage_uri",
            AsyncMock(return_value=b"pdf-bytes"),
        ),
    ):
        result = await convert_markdown_to_format("# Report", "pdf", title="Report")

    create.assert_awaited_once_with(
        "# Report", title="Report", user_id=None, workspace_id=None
    )
    convert.assert_awaited_once_with(
        "artifact-new", "pdf", user_id=None, workspace_id=None
    )
    assert result == b"pdf-bytes"
