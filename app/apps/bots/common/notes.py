"""Saved notes: keep results the user liked, list them, reopen and delete them.

Domain logic only (no messenger I/O). Every read and delete is scoped to
``(user_id, workspace_id)``; another user's note id behaves as "not found".
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum

from apps.bots.common.meaningful_name import is_meaningful_name
from apps.bots.common.models import SavedNote

MAX_NOTES_PER_USER = 200
MAX_CONTENT_CHARS = 100_000
PAGE_SIZE = 5
TITLE_MAX_CHARS = 60
_MD_PREFIX = re.compile(r"^[\s#>*\-`_\d.)]+")


class SaveStatus(StrEnum):
    """Outcome of a save request."""

    saved = "saved"
    already_saved = "already_saved"
    empty = "empty"
    limit_reached = "limit_reached"


@dataclass(frozen=True, slots=True)
class SaveResult:
    """Save outcome plus the stored (or existing) note, when there is one."""

    status: SaveStatus
    note: SavedNote | None = None


def derive_title(content: str, base_name: str | None = None) -> str:
    """Title without an LLM call: a real artifact name, else a content line."""
    name = (base_name or "").strip()
    if is_meaningful_name(name):
        return name[:TITLE_MAX_CHARS]
    lines = [_MD_PREFIX.sub("", line).strip() for line in content.splitlines()]
    lines = [line for line in lines if line]
    # Skip opening lines that are only a number or a date.
    for line in lines:
        if is_meaningful_name(line):
            return line[:TITLE_MAX_CHARS]
    return lines[0][:TITLE_MAX_CHARS] if lines else ""


async def note_title(
    content: str,
    base_name: str | None,
    *,
    user_id: str,
    workspace_id: str,
) -> str:
    """
    Title of a saved note, by the same rule as delivered files.

    A real artifact name is kept; otherwise a light model names the topic
    and, if that fails, the first meaningful line is used.
    """
    if is_meaningful_name(base_name):
        return derive_title(content, base_name)
    from apps.bots.common import titles

    title = await titles.result_title(
        content,
        fallback=derive_title(content),
        user_id=user_id,
        workspace_id=workspace_id,
    )
    return title[:TITLE_MAX_CHARS]


def content_hash(content: str) -> str:
    """Stable fingerprint used to avoid saving the same text twice."""
    return hashlib.sha256(content.strip().encode()).hexdigest()


def _scope(user_id: str, workspace_id: str) -> dict[str, str]:
    return {"user_id": user_id, "workspace_id": workspace_id}


async def save_note(
    *,
    user_id: str,
    workspace_id: str,
    content: str,
    platform: str,
    source_type: str = "",
    base_name: str | None = None,
    artifact_id: str | None = None,
    source_chat_id: str | None = None,
    source_message_id: str | None = None,
    media_url: str | None = None,
) -> SaveResult:
    """Save a copy of ``content``; idempotent per user, workspace and text."""
    text_value = (content or "").strip()
    if not text_value:
        return SaveResult(SaveStatus.empty)
    text_value = text_value[:MAX_CONTENT_CHARS]
    digest = content_hash(text_value)

    existing = await SavedNote.find_one(
        {**_scope(user_id, workspace_id), "content_hash": digest}
    )
    if existing is not None:
        return SaveResult(SaveStatus.already_saved, existing)

    if await SavedNote.find(_scope(user_id, workspace_id)).count() >= MAX_NOTES_PER_USER:
        return SaveResult(SaveStatus.limit_reached)

    note = SavedNote(
        user_id=user_id,
        workspace_id=workspace_id,
        title=await note_title(
            text_value, base_name, user_id=user_id, workspace_id=workspace_id
        ),
        content=text_value,
        content_hash=digest,
        source_type=source_type,
        artifact_id=artifact_id,
        platform=platform,
        source_chat_id=source_chat_id,
        source_message_id=source_message_id,
        media_url=media_url,
    )
    await note.save()
    return SaveResult(SaveStatus.saved, note)


async def list_notes(
    *, user_id: str, workspace_id: str, page: int = 0
) -> tuple[list[SavedNote], int]:
    """Return one page of notes (newest first) and the total count."""
    query = SavedNote.find(_scope(user_id, workspace_id))
    total = await query.count()
    page = max(0, page)
    if total and page * PAGE_SIZE >= total:
        page = (total - 1) // PAGE_SIZE
    items = (
        await SavedNote.find(_scope(user_id, workspace_id))
        # _id breaks created_at ties so paging is stable and newest-first.
        .sort([("created_at", -1), ("_id", -1)])
        .skip(page * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .to_list()
    )
    return items, total


async def get_note(
    *, user_id: str, workspace_id: str, note_uid: str
) -> SavedNote | None:
    """Fetch one note, or None when it is missing or belongs to someone else."""
    return await SavedNote.find_one(
        {**_scope(user_id, workspace_id), "uid": note_uid}
    )


async def delete_note(*, user_id: str, workspace_id: str, note_uid: str) -> bool:
    """Hard-delete one of the caller's notes; False when not found."""
    note = await get_note(
        user_id=user_id, workspace_id=workspace_id, note_uid=note_uid
    )
    if note is None:
        return False
    await note.delete()
    return True
