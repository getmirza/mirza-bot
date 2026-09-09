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

        file_ref = getattr(event, "file", None)
        if file_ref and file_ref.file_id:
            try:
                downloaded = await ctx.renderer.download_attached_file(event)
            except Exception:
                logger.debug(
                    "Attached-file download failed for message %s", event.message_id
                )
                downloaded = None
            if downloaded:
                data, name = downloaded
                if not looks_like_binary_payload(data, name):
                    return data.decode("utf-8", errors="replace")

        doc_bytes = await ctx.renderer.download_document(
            event.chat_id, event.message_id
        )
        attached_name = event.file.file_name if event.file else ""
        if doc_bytes and not looks_like_binary_payload(doc_bytes, attached_name):
            return doc_bytes.decode("utf-8", errors="replace")
    return event.message_text or ""
