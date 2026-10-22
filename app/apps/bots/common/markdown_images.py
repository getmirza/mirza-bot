"""Use public Media HTTPS links for user Markdown and data URIs for toolkit Convert."""

from __future__ import annotations

import base64
import logging
import re
from urllib.parse import urlparse

from server.config import Settings
from utils.clients.media import MediaClient
from utils.clients.toolkit import download_media_storage_uri

logger = logging.getLogger(__name__)

_IMAGE_URL_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


def media_file_uid_from_url(url: str) -> str | None:
    """Return the Media file uid if *url* is a Media HTTPS file URL."""
    base = Settings.media_base_url.rstrip("/")
    if not url.startswith(f"{base}/"):
        return None
    parts = urlparse(url).path.rstrip("/").split("/")
    try:
        index = parts.index("f")
    except ValueError:
        return None
    if index + 1 >= len(parts):
        return None
    uid = parts[index + 1].strip()
    return uid or None


def _image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "image/webp"
    return "application/octet-stream"


def _media_image_urls(markdown: str) -> list[str]:
    return list(
        dict.fromkeys(
            url.strip()
            for _alt, url in _IMAGE_URL_RE.findall(markdown)
            if url.strip() and media_file_uid_from_url(url.strip())
        )
    )


async def _download_media_image(url: str) -> tuple[bytes, str] | None:
    uid = media_file_uid_from_url(url)
    if not uid:
        return None
    try:
        # Embedded images are old uploads, not fresh conversions: one retry
        # is enough, and a document with many dead links must not stall.
        data = await download_media_storage_uri(f"media:{uid}", attempts=2)
    except Exception:
        logger.info(
            "task.convert.manual_verify convert_md image_fetch_failed uid=%s",
            uid,
        )
        return None
    if not data:
        return None
    return data, _image_mime(data)


async def inline_media_images(markdown: str) -> tuple[str, int]:
    """
    Replace Media HTTPS image links with data URIs.

    Used only for server-side toolkit Convert (PDF/Word). Do not send the
    result to the user as a .md file: base64 lines bury the document text.
    """
    inlined = 0
    result = markdown
    for source in _media_image_urls(markdown):
        fetched = await _download_media_image(source)
        if not fetched:
            continue
        data, mime = fetched
        data_uri = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        result = result.replace(f"]({source})", f"]({data_uri})")
        inlined += 1
    if inlined:
        logger.info(
            "task.convert.manual_verify convert_md images_inlined=%s",
            inlined,
        )
    return result, inlined


async def publish_media_images(markdown: str) -> int:
    """Grant public READ on Media images referenced by the Markdown hub."""
    published = 0
    for source in _media_image_urls(markdown):
        uid = media_file_uid_from_url(source)
        if not uid:
            continue
        try:
            await MediaClient.set_public_read(uid)
        except Exception:
            logger.warning(
                "task.convert.manual_verify convert_md public_read_failed uid=%s",
                uid,
            )
            continue
        published += 1
    return published


async def prepare_user_markdown(
    markdown: str, *, md_name: str
) -> tuple[bytes, str, int]:
    """Publish Media images and return the original Markdown bytes."""
    published = await publish_media_images(markdown)
    if published:
        logger.info(
            "task.convert.manual_verify convert_md public_images=%s md_name=%s",
            published,
            md_name,
        )
    return markdown.encode("utf-8"), md_name, published
