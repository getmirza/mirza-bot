"""Who may use the command agent (a trial, switched on per user)."""

from __future__ import annotations

import os

# Session window: how long «this» may point at the latest result.
ACTIVE_WINDOW_SECONDS = 30 * 60
# How far back «all of these» reaches, and how many files it may send at once.
BATCH_WINDOW_SECONDS = 24 * 60 * 60
BATCH_MAX_RESULTS = 10
# Two results this close together make «this» ambiguous: ask, do not guess.
AMBIGUITY_GAP_SECONDS = 120
# A tap on a question must come within this time.
PENDING_TTL_SECONDS = 10 * 60
# Longer sentences are not commands; they go to the normal chat.
MAX_COMMAND_CHARS = 300
MAX_MEMORY_ITEMS = 30
MAX_MEMORY_CHARS = 200


def enabled_users() -> frozenset[str]:
    """Return the USSO ids named in ``AGENT_USERS`` (comma separated)."""
    raw = os.getenv("AGENT_USERS", "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def enabled_for(user_id: str | None) -> bool:
    """Return whether the agent reads this user's sentences. ``*`` means all."""
    users = enabled_users()
    return bool(user_id) and ("*" in users or str(user_id) in users)
