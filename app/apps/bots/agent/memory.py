"""What the agent keeps about a user: short notes, visible and deletable."""

from __future__ import annotations

from apps.bots.agent import config
from apps.bots.common import models


def clean(note: str) -> str:
    """One line, trimmed to the limit; empty when nothing is left."""
    return " ".join(str(note).split())[: config.MAX_MEMORY_CHARS]


async def items(user_id: str) -> list[models.AgentMemory]:
    """Return the user's notes, oldest first (their numbers in the list)."""
    return (
        await models.AgentMemory.find({"user_id": user_id}).sort("created_at").to_list()
    )


async def add(
    user_id: str, note: str, *, workspace_id: str | None, source_message_id: str | None
) -> str | None:
    """Keep ``note``; return the stored text, or None when it is empty."""
    text_value = clean(note)
    if not text_value:
        return None
    existing = await items(user_id)
    if any(item.text == text_value for item in existing):
        return text_value
    await models.AgentMemory(
        user_id=user_id,
        workspace_id=workspace_id,
        text=text_value,
        source_message_id=source_message_id,
    ).insert()
    for stale in existing[: max(0, len(existing) + 1 - config.MAX_MEMORY_ITEMS)]:
        await stale.delete()
    return text_value


async def forget(user_id: str, number: int) -> str | None:
    """Remove note ``number`` (1-based); return its text, None when absent."""
    rows = await items(user_id)
    if not 1 <= number <= len(rows):
        return None
    row = rows[number - 1]
    await row.delete()
    return row.text


async def forget_all(user_id: str) -> int:
    """Remove every note; return how many."""
    rows = await items(user_id)
    for row in rows:
        await row.delete()
    return len(rows)
