"""
Application entry point with graceful shutdown support.

Uvicorn owns SIGINT/SIGTERM: on a stop signal it stops accepting connections,
waits up to ``GRACEFUL_SHUTDOWN_SECONDS`` for in-flight requests, runs the
lifespan shutdown (which stops the bot runtime with its own bounded wait) and
only then returns from ``serve()``. Docker's ``stop_grace_period`` must cover
both waits (>= 30s with the defaults).
"""

import asyncio
import logging
import os
import signal
import socket
import sys
from pathlib import Path

import uvicorn

from server.server import app
from utils.version import app_version, git_revision

__all__ = ["app"]

APP_REF = f"{Path(__file__).stem}:app"
DEFAULT_GRACEFUL_SHUTDOWN_SECONDS = 25


def _resolve_listen_port() -> int:
    """Use PORT env or 8000; if that address is in use, bind to an ephemeral port."""
    preferred = int(os.environ.get("PORT", "8000"))
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("0.0.0.0", preferred))  # ruff:ignore[hardcoded-bind-all-interfaces]
    except OSError:
        s.close()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", 0))  # ruff:ignore[hardcoded-bind-all-interfaces]
        chosen: int = s.getsockname()[1]
        s.close()
        logging.warning(
            "Port %s is in use; listening on OS-assigned port %s",
            preferred,
            chosen,
        )
        return chosen
    else:
        port: int = s.getsockname()[1]
        s.close()
        return port


def _graceful_shutdown_seconds() -> int:
    """Seconds uvicorn waits for in-flight requests after a stop signal."""
    raw = os.environ.get("GRACEFUL_SHUTDOWN_SECONDS", "")
    try:
        value = int(raw) if raw else DEFAULT_GRACEFUL_SHUTDOWN_SECONDS
    except ValueError:
        logging.warning(
            "Invalid GRACEFUL_SHUTDOWN_SECONDS=%r; using %ss",
            raw,
            DEFAULT_GRACEFUL_SHUTDOWN_SECONDS,
        )
        return DEFAULT_GRACEFUL_SHUTDOWN_SECONDS
    return max(value, 0)


def _route_stop_signals_to(server: uvicorn.Server) -> None:
    """
    Make ``server.handle_exit`` the handler outside ``serve()`` as well.

    While serving, uvicorn installs ``handle_exit`` itself (one call per
    signal). Afterwards it restores the previous handler and re-raises the
    signal; with the default disposition that kills the process before
    "Shutdown complete." is logged and before Sentry flushes. A signal that
    arrives just before ``serve()`` also makes the server stop right after
    startup instead of being lost.
    """
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, server.handle_exit)


def build_server(port: int, app_ref: str = APP_REF) -> uvicorn.Server:
    """Return the uvicorn server for ``app_ref`` (``module:attr``) on ``port``."""
    config = uvicorn.Config(
        app_ref,
        host="0.0.0.0",  # ruff:ignore[hardcoded-bind-all-interfaces]
        port=port,
        access_log=True,
        workers=1,
        timeout_graceful_shutdown=_graceful_shutdown_seconds(),
    )
    return uvicorn.Server(config)


async def main(app_ref: str = APP_REF) -> None:
    """Serve until a stop signal, then return after the graceful shutdown."""
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="[%(levelname)s] %(message)s",
        )
    port = _resolve_listen_port()
    # The revision says which build runs, also when Sentry is disabled.
    logging.info(
        "Mirza Bot v%s starting revision=%s",
        app_version(),
        git_revision() or "unknown",
    )
    logging.info("Uvicorn listening on port %s", port)
    server = build_server(port, app_ref)
    _route_stop_signals_to(server)
    await server.serve()
    logging.info("Shutdown complete.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        logging.exception("Unexpected exception occurred")
        sys.exit(1)
