"""
One app trace ID and one Sentry scope per unit of work.

A unit of work is one messenger update or callback, one webhook delivery or
one tick of a background job. Each gets:

* its own app trace ID (UUID7, the ``trace_id`` field in Loki and the
  ``X-Trace-ID`` sent to internal services), and
* its own Sentry isolation scope: fresh breadcrumbs, a fresh Sentry trace and
  the tag ``app_trace_id``, so a GlitchTip event points at one request.

Without it every task inherits the context that created it. Telegram handler
workers and pyrogram sessions live for hours, so unrelated requests shared one
Sentry trace and pyrogram session logs kept an old user's trace ID.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextvars import ContextVar
from typing import Any, ParamSpec, TypeVar

import sentry_sdk

from utils.tracing import (
    detached_trace,
    get_trace_id,
    new_trace_id,
    sanitize_trace_id,
    trace_scope,
)

APP_TRACE_TAG = "app_trace_id"
WORK_KIND_TAG = "work"

_unit: ContextVar[str | None] = ContextVar("mirza_work_unit", default=None)
_DETACHED = "_mirza_detached"

_P = ParamSpec("_P")
_R = TypeVar("_R")


def current_unit() -> str | None:
    """Return the kind of the enclosing unit of work, if any."""
    return _unit.get()


@contextlib.contextmanager
def work_scope(
    kind: str, trace_id: object = None, *, inherit: bool = False
) -> Generator[str]:
    """
    Run one unit of work under its own app trace ID and Sentry scope.

    ``trace_id`` continues a stored ID (task metadata). ``inherit`` keeps the
    active ID instead (a webhook request that queued this work). Otherwise a
    new UUID7 is minted even when one is active: a long-lived context must
    not lend its ID to unrelated work.
    """
    resolved = (
        sanitize_trace_id(trace_id)
        or (get_trace_id() if inherit else None)
        or new_trace_id()
    )
    with trace_scope(resolved), sentry_sdk.isolation_scope() as scope:
        scope.clear_breadcrumbs()
        scope.set_new_propagation_context()
        scope.set_tag(APP_TRACE_TAG, resolved)
        scope.set_tag(WORK_KIND_TAG, kind)
        token = _unit.set(kind)
        try:
            yield resolved
        finally:
            _unit.reset(token)


@contextlib.contextmanager
def ensure_work_scope(kind: str) -> Generator[str]:
    """Join the enclosing unit of work, or open one that keeps the active ID."""
    if _unit.get() is not None:
        yield get_trace_id() or ""
        return
    with work_scope(kind, inherit=True) as trace_id:
        yield trace_id


def unit_of_work(
    kind: str,
) -> Callable[[Callable[_P, Awaitable[_R]]], Callable[_P, Awaitable[_R]]]:
    """
    Decorate a coroutine function so each call is its own unit of work.

    The call keeps the active trace ID (the webhook request or the job that
    called it) and gets its own Sentry scope; an ID the call adopts (a stored
    task trace) is undone when it returns, so the next call of a batch job
    does not start under it.
    """

    def decorate(func: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
        @functools.wraps(func)
        async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with work_scope(kind, inherit=True):
                return await func(*args, **kwargs)

        return wrapper

    return decorate


@contextlib.contextmanager
def detached_scope() -> Generator[None]:
    """
    Run outside any unit of work: no app trace ID and a clean Sentry scope.

    Tasks created inside (session workers, reconnect tasks) copy this context,
    so they never carry the trace or breadcrumbs of the request that
    happened to start them.
    """
    with detached_trace(), sentry_sdk.isolation_scope() as scope:
        scope.clear()
        scope.set_new_propagation_context()
        token = _unit.set(None)
        try:
            yield
        finally:
            _unit.reset(token)


def detach[**P, R](
    func: Callable[P, Coroutine[Any, Any, R]],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Wrap a coroutine function so it always runs in ``detached_scope``."""
    if getattr(func, _DETACHED, False):
        return func

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with detached_scope():
            return await func(*args, **kwargs)

    setattr(wrapper, _DETACHED, True)
    return wrapper
