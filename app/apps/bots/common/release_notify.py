"""Deliver a CI build artifact (e.g. the Mirza Qalam APK) to the admin chat."""

from __future__ import annotations

import logging
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from apps.bots.common.renderer_registry import get_renderer_for_platform
from server.config import Settings
from utils.webhook_auth import require_release_notify_key

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/releases",
    tags=["Releases"],
    dependencies=[Depends(require_release_notify_key)],
)

# Bot API document limit; keeps memory bounded since the body is buffered.
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(apk|aab|zip)$")


def _admin_chat_id(platform: str) -> int | str | None:
    admin_id = (
        Settings.bale_admin_chat_id or Settings.admin_chat_id
        if platform == "bale"
        else Settings.admin_chat_id
    )
    if not admin_id:
        return None
    return int(admin_id) if str(admin_id).lstrip("-").isdecimal() else admin_id


async def _read_limited(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdecimal() and int(declared) > MAX_ARTIFACT_BYTES:
        raise HTTPException(status_code=413, detail="Artifact too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_ARTIFACT_BYTES:
            raise HTTPException(status_code=413, detail="Artifact too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/artifact")
async def send_artifact(
    request: Request,
    file_name: str = Query(..., max_length=128),
    caption: str = Query("", max_length=900),
    platform: Literal["telegram", "bale"] = "telegram",
) -> dict[str, str]:
    """
    Send the raw request body as a document to the configured admin chat.

    Body: the file bytes (``Content-Type: application/octet-stream``). The
    recipient is fixed server-side (``ADMIN_CHAT_ID`` / ``BALE_ADMIN_CHAT_ID``)
    so a leaked CI key can only message the admin, never arbitrary users.
    """
    if not _SAFE_NAME.fullmatch(file_name):
        raise HTTPException(status_code=422, detail="Invalid file_name")
    chat_id = _admin_chat_id(platform)
    renderer = get_renderer_for_platform(platform)
    if chat_id is None or renderer is None:
        raise HTTPException(
            status_code=503, detail="Admin chat or bot is not available"
        )

    data = await _read_limited(request)
    if not data:
        raise HTTPException(status_code=422, detail="Empty artifact")

    await renderer.send_document(chat_id, data, file_name, caption=caption or None)
    logger.info(
        "release.artifact sent name=%s bytes=%d platform=%s",
        file_name,
        len(data),
        platform,
    )
    return {"status": "sent"}
