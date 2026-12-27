"""Shared primitives for AI Toolkit clients."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx

from server.config import Settings
from utils.clients._base import service_client
from utils.clients.media import MediaClient

logger = logging.getLogger(__name__)

# A converted file is written to storage just before /convert answers, so the
# first read can miss it for a moment (MIRZA-BOT-D/F/H). Each attempt asks
# Media to sign the URL again. Media's presign has 1 s resolution, so the
# first retries may get the same URL; from about 1 s on the URL differs, so a
# 404 cached by an edge for an earlier URL cannot block the later attempts.
MEDIA_DOWNLOAD_ATTEMPTS = 5
MEDIA_DOWNLOAD_BACKOFF_SECONDS = (0.25, 0.5, 1.0, 2.0)
CONVERT_TIMEOUT_SECONDS = 240.0
_RETRYABLE_DOWNLOAD_STATUSES = frozenset({404, 408, 425, 429, 500, 502, 503, 504})

# ai-toolkit >= 0.1.86 answers a transient Media failure on /convert with 503
# and ``Retry-After`` (artifact_content_unavailable, artifact_storage_unavailable).
# Its 502 (Media refused for good) and 422 (renderer failed) carry no
# Retry-After and are not retried. One retry within this wait is honoured.
CONVERT_ATTEMPTS = 2
CONVERT_MAX_RETRY_AFTER_SECONDS = 10.0


class ToolkitTaskNotCompletedError(ValueError):
    """Raised when a Toolkit task exists but is not completed yet."""


class ToolkitRequestError(RuntimeError):
    """AI Toolkit answered an Artifact/convert request with an error status."""

    def __init__(self, operation: str, status: int, error_code: str) -> None:
        """Keep only the status and the toolkit's error code (no body text)."""
        self.operation = operation
        self.status = status
        self.error_code = error_code
        super().__init__(
            f"AI Toolkit {operation} failed: status={status} error_code={error_code}"
        )


class MediaContentUnavailableError(RuntimeError):
    """A Media file could not be downloaded, even after retries."""

    def __init__(self, file_id: str, status: int | str, attempts: int) -> None:
        """Record the file and the last status; never the signed URL."""
        self.file_id = file_id
        self.status = status
        self.attempts = attempts
        super().__init__(
            f"Media file {file_id} unavailable after {attempts} attempt(s): "
            f"last status={status}"
        )


def _toolkit_error_code(response: httpx.Response) -> str:
    """Return the error code from a toolkit error body, or ``-``."""
    try:
        body = response.json()
    except ValueError:
        return "-"
    if not isinstance(body, dict):
        return "-"
    for key in ("error_code", "error", "code"):
        value = body.get(key)
        if isinstance(value, dict):
            value = value.get("code") or value.get("error_code")
        if isinstance(value, str) and value:
            return value[:64]
    return "-"


def _raise_for_toolkit_status(
    response: httpx.Response, operation: str, subject: str
) -> None:
    """
    Log a toolkit rejection with its status and error code, then raise.

    The body's message text is not logged: a generic 500 from the toolkit
    echoes the exception text, which can contain signed storage URLs.
    """
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        error_code = _toolkit_error_code(exc.response)
        logger.warning(
            "toolkit.%s rejected status=%s error_code=%s subject=%s",
            operation,
            status,
            error_code,
            subject,
        )
        raise ToolkitRequestError(operation, status, error_code) from exc


@asynccontextmanager
async def toolkit_client(
    request_timeout: float = 60.0,
) -> AsyncGenerator[httpx.AsyncClient]:
    """Yield an authenticated client for the unified AI Toolkit API."""
    async with service_client(
        Settings.ai_toolkit_base_url,
        request_timeout=request_timeout,
    ) as client:
        yield client


async def render_meaning_tree_image(
    markdown: str, title: str = "", *, fmt: str = "png"
) -> bytes | None:
    """
    Draw a meaning tree (nested list) as a PNG (or a PDF) through the AI Toolkit.

    None when the text holds no tree to draw (the Toolkit answers 422); any
    other failure raises, and the caller sends the plain text instead.
    """
    async with toolkit_client(request_timeout=90.0) as client:
        resp = await client.post(
            "/document-convert/meaning-tree-image",
            params={"format": fmt},
            json={"markdown": markdown, "title": title},
        )
        if resp.status_code == 422:
            return None
        resp.raise_for_status()
        return resp.content


def completed_result_or_raise(data: dict, task_uid: str, task_type: str) -> str:
    """Return a completed Toolkit task result or raise a clear pending error."""
    if data.get("task_status") != "completed":
        status = data.get("task_status")
        msg = f"{task_type} task {task_uid} not completed: {status}"
        raise ToolkitTaskNotCompletedError(msg)
    return data.get("result") or ""


async def create_markdown_artifact(
    content: str,
    *,
    title: str = "",
    original_name: str | None = None,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> dict:
    """Create a durable Markdown Artifact in AI Toolkit."""
    payload: dict[str, object] = {
        "format": "markdown",
        "content": content,
        "title": title,
    }
    if original_name is not None:
        payload["original_name"] = original_name
    if user_id:
        payload["user_id"] = user_id
    if workspace_id:
        payload["workspace_id"] = workspace_id
    async with toolkit_client(request_timeout=30.0) as client:
        resp = await client.post(
            "/artifacts",
            json=payload,
        )
        _raise_for_toolkit_status(resp, "artifact_create", "markdown")
        return resp.json()


async def ask_library(
    question: str, *, user_id: str, workspace_id: str | None = None
) -> dict:
    """Answer a question from the files this user sent before (their library)."""
    payload = {"question": question[:2000], "user_id": user_id}
    if workspace_id:
        payload["workspace_id"] = workspace_id
    async with toolkit_client(request_timeout=90.0) as client:
        resp = await client.post("/library/ask", json=payload)
        _raise_for_toolkit_status(resp, "library_ask", "json")
        return resp.json()


async def get_artifact(artifact_id: str) -> dict:
    """Retrieve an AI Toolkit Artifact by uid."""
    async with toolkit_client(request_timeout=30.0) as client:
        resp = await client.get(f"/artifacts/{artifact_id}")
        resp.raise_for_status()
        return resp.json()


async def download_markdown_artifact(artifact_id: str) -> str:
    """Return Markdown (or HTML) Artifact text; reject binary Artifacts."""
    artifact = await get_artifact(artifact_id)
    fmt = artifact.get("format")
    if fmt not in {None, "markdown", "html"}:
        raise ValueError(f"Artifact {artifact_id} is not a text hub ({fmt})")
    storage_uri = artifact.get("storage_uri")
    if not storage_uri:
        raise ValueError("AI Toolkit artifact response is missing storage_uri")
    data = await download_media_storage_uri(storage_uri)
    if data.startswith((b"PK", b"%PDF")):
        raise ValueError(f"Artifact {artifact_id} bytes are not Markdown")
    return data.decode("utf-8")


async def convert_artifact(
    artifact_id: str,
    target_format: str,
    *,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> dict:
    """Convert an AI Toolkit Artifact to another supported format."""
    payload: dict[str, object] = {
        "artifact_id": artifact_id,
        "target_format": target_format,
    }
    if user_id:
        payload["user_id"] = user_id
    if workspace_id:
        payload["workspace_id"] = workspace_id
    subject = f"artifact_id={artifact_id} target={target_format}"
    # A book with hundreds of pictures takes minutes: 30 s failed it every time.
    async with toolkit_client(request_timeout=CONVERT_TIMEOUT_SECONDS) as client:
        for attempt in range(1, CONVERT_ATTEMPTS + 1):
            resp = await client.post(
                "/convert",
                json=payload,
            )
            delay = _convert_retry_delay(resp)
            if delay is None or attempt >= CONVERT_ATTEMPTS:
                break
            logger.warning(
                "toolkit.convert retry status=%s error_code=%s attempt=%s/%s "
                "retry_in=%ss subject=%s",
                resp.status_code,
                _toolkit_error_code(resp),
                attempt,
                CONVERT_ATTEMPTS,
                delay,
                subject,
            )
            await asyncio.sleep(delay)
        _raise_for_toolkit_status(resp, "convert", subject)
        return resp.json()


def _convert_retry_delay(response: httpx.Response) -> float | None:
    """Return the ``Retry-After`` wait of a retryable /convert 503, else None."""
    if response.status_code != 503:
        return None
    raw = response.headers.get("retry-after")
    try:
        seconds = float(raw) if raw is not None else math.nan
    except ValueError:
        return None
    if not 0 <= seconds <= CONVERT_MAX_RETRY_AFTER_SECONDS:
        return None
    return seconds


async def _download_once(file_id: str) -> bytes:
    """Fetch one file through a freshly signed URL."""
    signed_url = await MediaClient.signed_url(file_id)
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.get(signed_url, follow_redirects=True)
        resp.raise_for_status()
        return resp.content


async def download_media_storage_uri(
    storage_uri: str, *, attempts: int = MEDIA_DOWNLOAD_ATTEMPTS
) -> bytes:
    """
    Download bytes referenced by a durable ``media:{uid}`` URI.

    Each attempt asks Media for a new signed URL. Missing-object and server
    errors are retried; the final failure raises
    ``MediaContentUnavailableError`` with the last status. The signed URL is
    never logged or chained into the error, because it grants read access.
    """
    if not storage_uri.startswith("media:"):
        raise ValueError(f"Unsupported storage URI: {storage_uri}")
    file_id = storage_uri.removeprefix("media:").strip()
    if not file_id:
        raise ValueError("Media storage URI is missing a file UID")

    status: int | str = "-"
    attempt = 0
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return await _download_once(file_id)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            retryable = status in _RETRYABLE_DOWNLOAD_STATUSES
        except httpx.TransportError as exc:
            status = type(exc).__name__
            retryable = True
        if not retryable or attempt >= attempts:
            break
        delay = MEDIA_DOWNLOAD_BACKOFF_SECONDS[
            min(attempt - 1, len(MEDIA_DOWNLOAD_BACKOFF_SECONDS) - 1)
        ]
        logger.warning(
            "media.download_retry file_id=%s attempt=%s/%s status=%s retry_in=%ss",
            file_id,
            attempt,
            attempts,
            status,
            delay,
        )
        await asyncio.sleep(delay)
    logger.warning(
        "media.download_failed file_id=%s attempts=%s status=%s",
        file_id,
        attempt,
        status,
    )
    raise MediaContentUnavailableError(file_id, status, attempt)


async def convert_markdown_to_format(
    markdown: str,
    target_format: str,
    *,
    title: str = "",
    artifact_id: str | None = None,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> bytes:
    """Convert a Markdown Artifact and download the converted bytes."""
    source_artifact_id = artifact_id
    if not source_artifact_id:
        source = await create_markdown_artifact(
            markdown,
            title=title,
            user_id=user_id,
            workspace_id=workspace_id,
        )
        source_artifact_id = source.get("uid")
        if not source_artifact_id:
            raise ValueError("AI Toolkit artifact response is missing uid")

    converted = await convert_artifact(
        source_artifact_id,
        target_format,
        user_id=user_id,
        workspace_id=workspace_id,
    )
    storage_uri = converted.get("storage_uri")
    if not storage_uri:
        raise ValueError("AI Toolkit conversion response is missing storage_uri")
    return await download_media_storage_uri(storage_uri)


async def convert_markdown_to_docx(markdown: str, *, title: str = "") -> bytes:
    """Convert Markdown to DOCX through the AI Toolkit Artifact API."""
    return await convert_markdown_to_format(markdown, "docx", title=title)


async def convert_markdown_to_pdf(markdown: str, *, title: str = "") -> bytes:
    """Convert Markdown to PDF through the AI Toolkit Artifact API."""
    return await convert_markdown_to_format(markdown, "pdf", title=title)
