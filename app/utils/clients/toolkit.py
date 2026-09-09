"""Shared primitives for AI Toolkit clients."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx

from server.config import Settings
from utils.clients._base import service_client
from utils.clients.media import MediaClient


class ToolkitTaskNotCompletedError(ValueError):
    """Raised when a Toolkit task exists but is not completed yet."""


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
        resp.raise_for_status()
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
    async with toolkit_client(request_timeout=30.0) as client:
        resp = await client.post(
            "/convert",
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()


async def download_media_storage_uri(storage_uri: str) -> bytes:
    """Download bytes referenced by a durable ``media:{uid}`` URI."""
    if not storage_uri.startswith("media:"):
        raise ValueError(f"Unsupported storage URI: {storage_uri}")
    file_id = storage_uri.removeprefix("media:").strip()
    if not file_id:
        raise ValueError("Media storage URI is missing a file UID")

    signed_url = await MediaClient.signed_url(file_id)
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.get(signed_url, follow_redirects=True)
        resp.raise_for_status()
        return resp.content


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
