"""
Platform-agnostic bot orchestration.

Adapters normalize updates into events and call this module.
Implementation lives in ``handlers/``; this module re-exports public entrypoints.

Every entrypoint runs as one unit of work (``utils.work_scope``): its own
trace ID and Sentry scope. The platform adapters open it (Telegram gateway,
Bale poller, Bale webhook); called on its own, an entrypoint keeps an active
request ID or mints a UUID7. The ID is stored in task ``meta_data`` so queued
work, polling and final delivery keep it.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar

from apps.ai.task_lifecycle import ingress_scope
from apps.bots.common.callbacks import handle_callback_event as _handle_callback_event
from apps.bots.common.handler_context import BotRuntimeContext, EventRenderer
from apps.bots.common.handlers import (
    handle_contact_event as _handle_contact_event,
)
from apps.bots.common.handlers import (
    handle_inline_query_event as _handle_inline_query_event,
)
from apps.bots.common.handlers import (
    handle_message_event as _handle_message_event,
)
from utils.work_scope import ensure_work_scope

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _traced(func: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
    @functools.wraps(func)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with ensure_work_scope(f"bot.{func.__name__}"), ingress_scope():
            return await func(*args, **kwargs)

    return wrapper


handle_callback_event = _traced(_handle_callback_event)
handle_contact_event = _traced(_handle_contact_event)
handle_inline_query_event = _traced(_handle_inline_query_event)
handle_message_event = _traced(_handle_message_event)

__all__ = [
    "BotRuntimeContext",
    "EventRenderer",
    "handle_callback_event",
    "handle_contact_event",
    "handle_inline_query_event",
    "handle_message_event",
]
