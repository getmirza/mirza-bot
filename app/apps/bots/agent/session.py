"""
The session: what «this» means without a reply.

Nothing is stored for it. A result the bot delivered is an assistant message
with an artifact, so the recent ones of a chat are the candidates, and the
rules below pick one (or say it is ambiguous) with time alone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from beanie import PydanticObjectId

from apps.bots.agent import config
from apps.bots.common import models

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Candidate:
    """A result message the user could be talking about."""

    message_id: str
    title: str
    at: datetime
    source_type: str = ""


@dataclass(frozen=True, slots=True)
class Resolution:
    """Which result a sentence points at, and by which rule."""

    rule: str  # reply | active | ambiguous | none
    target: Candidate | None = None
    options: tuple[Candidate, ...] = ()


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _age_seconds(newer: datetime, older: datetime) -> float:
    return (_aware(newer) - _aware(older)).total_seconds()


async def _candidate(message: models.Message) -> Candidate:
    title = ""
    source_type = message.content_type or ""
    if message.artifact_id:
        try:
            artifact = await models.Artifact.get(PydanticObjectId(message.artifact_id))
        except Exception:
            logger.debug("agent.artifact_lookup_failed", exc_info=True)
            artifact = None
        if artifact is not None:
            source_type = artifact.source_type or source_type
            first_line = (artifact.content or "").strip().splitlines()
            title = (
                artifact.base_name
                or artifact.original_name
                or (first_line[0] if first_line else "")
            )
    return Candidate(
        message_id=str(message.platform_message_id),
        title=(title or source_type or "—")[:40],
        at=message.created_at,
        source_type=source_type,
    )


def _result_query(user_id: str, platform: str, chat_id: str) -> dict[str, object]:
    return {
        "user_id": user_id,
        "platform": platform,
        "platform_chat_id": str(chat_id),
        "role": "assistant",
        "artifact_id": {"$ne": None},
    }


async def recent_results(
    user_id: str, platform: str, chat_id: str | int, *, limit: int = 8
) -> list[Candidate]:
    """Return this chat's latest delivered results, newest first."""
    rows = (
        await models.Message
        .find(_result_query(user_id, platform, str(chat_id)))
        .sort("-created_at")
        .limit(limit)
        .to_list()
    )
    return [await _candidate(row) for row in rows]


async def replied_result(
    user_id: str, platform: str, chat_id: str | int, reply_message_id: str | int | None
) -> Candidate | None:
    """Return the result the user replied to, when it is one."""
    if reply_message_id is None:
        return None
    query = _result_query(user_id, platform, str(chat_id))
    query["platform_message_id"] = str(reply_message_id)
    row = await models.Message.find_one(query)
    return await _candidate(row) if row else None


def resolve(
    reply: Candidate | None,
    candidates: list[Candidate],
    now: datetime | None = None,
    *,
    replied: bool = False,
) -> Resolution:
    """
    Pick the result a sentence points at, by rule, never by guess.

    A reply wins; else the newest result inside the window; two results made
    close together are ambiguous, so the caller asks. ``replied`` says the
    user replied to something that is not a result.
    """
    if reply is not None:
        return Resolution("reply", reply)
    if replied:
        # The user pointed at a message that is not a result: not the newest.
        return Resolution("none")
    moment = now or datetime.now(UTC)
    fresh = [
        c
        for c in candidates
        if _age_seconds(moment, c.at) <= config.ACTIVE_WINDOW_SECONDS
    ]
    if not fresh:
        return Resolution("none")
    newest = fresh[0]
    close = tuple(
        c
        for c in fresh[:3]
        if _age_seconds(newest.at, c.at) <= config.AMBIGUITY_GAP_SECONDS
    )
    if len(close) > 1:
        return Resolution("ambiguous", options=close)
    return Resolution("active", newest)
