from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import markdown_images
from apps.bots.common.markdown_images import (
    _download_media_image,
    _image_mime,
    inline_media_images,
    media_file_uid_from_url,
)
from server.config import Settings


def test_media_file_uid_from_url_accepts_media_host() -> None:
    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    assert media_file_uid_from_url(url) == uid
    assert media_file_uid_from_url(f"{url}/logo.png") == uid


def test_media_file_uid_from_url_rejects_other_hosts() -> None:
    base = Settings.media_base_url.rstrip("/")
    assert media_file_uid_from_url("https://evil.example/f/abc") is None
    assert media_file_uid_from_url("https://media.uln.me/other/abc") is None
    assert media_file_uid_from_url(f"{base}/other/abc") is None
    assert media_file_uid_from_url(f"{base}/f") is None
    assert media_file_uid_from_url(f"{base}/f/") is None


def test_image_mime_detects_common_types() -> None:
    assert _image_mime(b"\x89PNG\r\n\x1a\n") == "image/png"
    assert _image_mime(b"\xff\xd8\xff\xdb") == "image/jpeg"
    assert _image_mime(b"GIF89a....") == "image/gif"
    assert _image_mime(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert _image_mime(b"not-an-image") == "application/octet-stream"


@pytest.mark.asyncio
async def test_inline_media_images_rewrites_media_url_to_data_uri() -> None:
    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    markdown = f"![logo]({url})\n\ntext"
    png = b"\x89PNG\r\n\x1a\n" + b"xx"
    with patch(
        "apps.bots.common.markdown_images.download_media_storage_uri",
        AsyncMock(return_value=png),
    ) as download:
        result, count = await inline_media_images(markdown)
    download.assert_awaited_once_with(f"media:{uid}", attempts=2)
    assert count == 1
    assert url not in result
    assert "data:image/png;base64," in result
    assert "![logo](data:image/png;base64," in result


@pytest.mark.asyncio
async def test_inline_media_images_keeps_url_when_download_fails() -> None:
    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    markdown = f"![]({url})"
    with patch(
        "apps.bots.common.markdown_images.download_media_storage_uri",
        AsyncMock(side_effect=RuntimeError("403")),
    ):
        result, count = await inline_media_images(markdown)
    assert count == 0
    assert result == markdown


@pytest.mark.asyncio
async def test_prepare_user_markdown_publishes_media_and_keeps_https_urls() -> None:
    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    markdown = f"باسمه تعالی\n![logo]({url})\nمتن اصلی\n"
    with patch(
        "apps.bots.common.markdown_images.MediaClient.set_public_read",
        AsyncMock(),
    ) as set_public_read:
        data, name, count = await markdown_images.prepare_user_markdown(
            markdown, md_name="doc.md"
        )
    assert name == "doc.md"
    assert count == 1
    assert data == markdown.encode()
    assert url.encode() in data
    assert b"images/" not in data
    assert b"data:image" not in data
    assert not data.startswith(b"PK")
    set_public_read.assert_awaited_once_with(uid)


@pytest.mark.asyncio
async def test_prepare_user_markdown_plain_md_without_images() -> None:
    with patch(
        "apps.bots.common.markdown_images.MediaClient.set_public_read",
        AsyncMock(),
    ) as set_public_read:
        data, name, count = await markdown_images.prepare_user_markdown(
            "# hi\n", md_name="a.md"
        )
    assert name == "a.md"
    assert count == 0
    assert data == b"# hi\n"
    set_public_read.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_user_markdown_continues_when_publish_fails() -> None:
    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    markdown = f"![logo]({url})\n"
    with patch(
        "apps.bots.common.markdown_images.MediaClient.set_public_read",
        AsyncMock(side_effect=RuntimeError("403")),
    ) as set_public_read:
        data, name, count = await markdown_images.prepare_user_markdown(
            markdown, md_name="failed.md"
        )

    assert data == markdown.encode()
    assert name == "failed.md"
    assert count == 0
    set_public_read.assert_awaited_once_with(uid)


@pytest.mark.asyncio
async def test_prepare_user_markdown_skips_urls_without_uid() -> None:
    with (
        patch(
            "apps.bots.common.markdown_images._media_image_urls",
            return_value=["https://example.com/a.png"],
        ),
        patch(
            "apps.bots.common.markdown_images.MediaClient.set_public_read",
            AsyncMock(),
        ) as set_public_read,
    ):
        data, name, count = await markdown_images.prepare_user_markdown(
            "x", md_name="a.md"
        )
    assert data == b"x"
    assert name == "a.md"
    assert count == 0
    set_public_read.assert_not_awaited()


@pytest.mark.asyncio
async def test_download_media_image_skips_non_media_and_empty() -> None:
    assert await _download_media_image("https://example.com/a.png") is None
    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    with patch(
        "apps.bots.common.markdown_images.download_media_storage_uri",
        AsyncMock(return_value=b""),
    ):
        assert await _download_media_image(url) is None


@pytest.mark.asyncio
async def test_inline_media_images_ignores_non_media_urls() -> None:
    markdown = "![x](https://example.com/a.png)"
    with patch(
        "apps.bots.common.markdown_images.download_media_storage_uri",
        AsyncMock(),
    ) as download:
        result, count = await inline_media_images(markdown)
    download.assert_not_awaited()
    assert count == 0
    assert result == markdown
