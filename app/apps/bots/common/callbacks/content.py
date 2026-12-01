"""Shared content lookup for callback handlers."""

from __future__ import annotations

import logging

from apps.bots.common import context
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import BotRuntimeContext

logger = logging.getLogger(__name__)

_BINARY_EXTENSIONS = (".docx", ".pdf", ".xlsx", ".pptx", ".zip")


def looks_like_binary_payload(data: bytes, file_name: str = "") -> bool:
    """Return True when attached bytes are a binary Artifact, not Markdown."""
    name = (file_name or "").lower()
    if name.endswith(_BINARY_EXTENSIONS):
        return True
    return data.startswith((b"PK", b"%PDF")) or b"\x00" in data[:64]


def looks_like_decoded_binary(text: str) -> bool:
    """Return True when a UTF-8-decoded DOCX/PDF leaked into a text fallback."""
    if text.startswith("PK") or text.startswith("%PDF"):
        return True
    return "\ufffd" in text[:200]


async def get_original_content(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    *,
    user_id: str | None = None,
) -> str:
    """
    Get the original text the callback's result was made from.

    For "full raw text" under a summary this is the transcript, not the
    summary again. Empty when the original is not stored for this account.
    """
    sender_id = user_id or (str(event.sender.id) if event.sender else None)
    if not event.message_id or sender_id is None:
        return ""
    try:
        artifact = await context.get_original_artifact(
            event.platform,
            str(event.chat_id),
            str(event.message_id),
            user_id=sender_id,
            workspace_id=None,
        )
    except Exception:
        logger.debug("Original lookup failed for message %s", event.message_id)
        return ""
    return artifact.content if artifact and artifact.content else ""


async def get_content(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    *,
    user_id: str | None = None,
) -> str:
    """
    Get the raw Markdown content the callback's message was delivered with.

    Source of truth is the workspace Artifact in Mongo. Telegram/Bale may
    strip Markdown syntax from rich-text messages, and Word attachments
    must never be UTF-8-decoded as text.
    """
    sender_id = user_id or (str(event.sender.id) if event.sender else None)
    if event.message_id and sender_id is not None:
        try:
            artifact = await context.get_artifact_by_platform_message(
                event.platform,
                str(event.chat_id),
                str(event.message_id),
                user_id=sender_id,
                workspace_id=None,
            )
            if artifact and artifact.content:
                return artifact.content
        except Exception:
            logger.debug(
                "Artifact content lookup failed for message %s", event.message_id
            )

        # Callback display text and files are not an authorization boundary.
        # A missing/foreign/expired artifact must never become fresh processing.
        return ""

    return ""
