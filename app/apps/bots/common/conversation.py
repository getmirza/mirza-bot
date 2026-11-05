"""Carry topic routing through async handlers without mutable renderer state."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

_topic: ContextVar[tuple[str, int] | None] = ContextVar(
    "conversation_topic", default=None
)


@contextmanager
def topic_scope(chat_id: object, thread_id: object) -> Generator[None]:
    """Bind a verified input's topic for the lifetime of one async operation."""
    value = (
        (str(chat_id), thread_id)
        if isinstance(thread_id, int) and not isinstance(thread_id, bool)
        else None
    )
    token = _topic.set(value)
    try:
        yield
    finally:
        _topic.reset(token)


def thread_kwargs(chat_id: object) -> dict[str, int]:
    """Never leak a user's topic into admin notifications or another chat."""
    active = _topic.get()
    return (
        {"message_thread_id": active[1]} if active and active[0] == str(chat_id) else {}
    )
