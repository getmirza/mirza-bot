"""
A stop signal drains in-flight work instead of cancelling the server.

The old ``main.py`` logged "Shutdown complete." and cancelled ``serve()`` right
after SIGTERM, so in-flight requests were cut and starlette logged a lifespan
CancelledError on every deploy (AI-TOOLKIT-2, MIRZA-BOT-4, SHOP-3, USSO-5).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import textwrap
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import httpx
import pytest

from apps.bots.runtime import poller
from apps.bots.runtime.handlers import BotHandler
from utils import background, sentry_filters

APP_DIR = Path(__file__).resolve().parents[1]

SLOW_APP = textwrap.dedent(
    """
    import asyncio
    import logging
    import os
    from contextlib import asynccontextmanager
    from pathlib import Path

    from fastapi import FastAPI

    @asynccontextmanager
    async def lifespan(app):
        yield
        await asyncio.sleep(0.2)
        logging.warning("slowapp: lifespan shutdown finished")

    app = FastAPI(lifespan=lifespan)

    @app.get("/ready")
    async def ready():
        return {"ok": True}

    @app.get("/slow")
    async def slow():
        Path(os.environ["SLOW_MARKER"]).write_text("started")
        await asyncio.sleep(2.0)
        return {"done": True}
    """
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for(predicate: object, proc: subprocess.Popen, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server exited early:\n{proc.stdout.read()}")
        try:
            if predicate():
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError("timed out waiting for the server")


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_stop_signal_drains_in_flight_request(
    tmp_path: Path, stop_signal: signal.Signals
) -> None:
    (tmp_path / "slowapp.py").write_text(SLOW_APP)
    marker = tmp_path / "slow-started"
    port = _free_port()
    env = {
        **os.environ,
        "PORT": str(port),
        "SLOW_MARKER": str(marker),
        "PYTHONPATH": os.pathsep.join([str(APP_DIR), str(tmp_path)]),
        "REDIS_URI": "",
        "SENTRY_DSN": "",
        "GRACEFUL_SHUTDOWN_SECONDS": "20",
    }
    script = "import asyncio, main\nasyncio.run(main.main('slowapp:app'))\n"
    proc = subprocess.Popen(  # ruff:ignore[subprocess-without-shell-equals-true]
        [sys.executable, "-c", script],
        cwd=APP_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    result: dict[str, httpx.Response | BaseException] = {}

    def call_slow() -> None:
        try:
            result["response"] = httpx.get(f"http://127.0.0.1:{port}/slow", timeout=30)
        except BaseException as exc:  # recorded for the assertion below
            result["response"] = exc

    try:
        _wait_for(
            lambda: (
                httpx.get(f"http://127.0.0.1:{port}/ready", timeout=1).status_code
                == 200
            ),
            proc,
            timeout=90,
        )
        caller = threading.Thread(target=call_slow)
        caller.start()
        _wait_for(marker.exists, proc, timeout=10)
        proc.send_signal(stop_signal)
        caller.join(timeout=30)
        output, _ = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    response = result["response"]
    assert isinstance(response, httpx.Response), (response, output)
    assert response.status_code == 200
    assert response.json() == {"done": True}
    assert proc.returncode == 0, output
    assert "slowapp: lifespan shutdown finished" in output
    assert output.rfind("Shutdown complete.") > output.rfind(
        "lifespan shutdown finished"
    )
    assert "CancelledError" not in output
    assert "Traceback" not in output


def test_graceful_timeout_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import main

    monkeypatch.setenv("GRACEFUL_SHUTDOWN_SECONDS", "40")
    assert main.build_server(8123).config.timeout_graceful_shutdown == 40
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_SECONDS", "soon")
    assert main._graceful_shutdown_seconds() == main.DEFAULT_GRACEFUL_SHUTDOWN_SECONDS
    monkeypatch.delenv("GRACEFUL_SHUTDOWN_SECONDS")
    assert main._graceful_shutdown_seconds() == 25


def test_signals_outside_serve_go_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    """After serve() uvicorn re-raises the signal; it must not hit SIG_DFL."""
    import main

    installed: dict[int, object] = {}
    monkeypatch.setattr(
        main.signal, "signal", lambda sig, h: installed.setdefault(sig, h)
    )
    server = main.build_server(8124)
    main._route_stop_signals_to(server)
    assert installed == {
        signal.SIGINT: server.handle_exit,
        signal.SIGTERM: server.handle_exit,
    }


async def test_main_logs_shutdown_complete_after_serve_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import main

    order: list[str] = []
    server = MagicMock()
    server.serve = AsyncMock(side_effect=lambda: order.append("served"))
    monkeypatch.setattr(main, "build_server", lambda port, app_ref: server)
    monkeypatch.setattr(
        main, "_route_stop_signals_to", lambda s: order.append("signals")
    )
    monkeypatch.setattr(main, "_resolve_listen_port", lambda: 8125)
    monkeypatch.setattr(
        main.logging, "info", lambda msg, *a: order.append(msg % a if a else msg)
    )
    await main.main("x:app")
    assert order[-3:] == ["signals", "served", "Shutdown complete."]


@pytest.mark.parametrize(
    ("git_sha", "revision"),
    [
        ("CD94CE5F00DFEEDBEEF", "cd94ce5f00df"),
        ("not a sha", "unknown"),
        (None, "unknown"),
    ],
)
async def test_main_logs_version_and_revision_at_startup(
    monkeypatch: pytest.MonkeyPatch, git_sha: str | None, revision: str
) -> None:
    import main
    from utils.version import app_version

    if git_sha is None:
        monkeypatch.delenv("GIT_SHA", raising=False)
    else:
        monkeypatch.setenv("GIT_SHA", git_sha)
    lines: list[str] = []
    server = MagicMock()
    server.serve = AsyncMock()
    monkeypatch.setattr(main, "build_server", lambda port, app_ref: server)
    monkeypatch.setattr(main, "_route_stop_signals_to", lambda s: None)
    monkeypatch.setattr(main, "_resolve_listen_port", lambda: 8126)
    monkeypatch.setattr(
        main.logging, "info", lambda msg, *a: lines.append(msg % a if a else msg)
    )
    await main.main("x:app")
    assert f"Mirza Bot v{app_version()} starting revision={revision}" in lines


# ------------------------------------------------------------- lifespan


async def test_lifespan_stops_the_runtime_before_datasources_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server import server as srv

    calls: list[object] = []

    @asynccontextmanager
    async def library_lifespan(**kwargs: object) -> AsyncGenerator[None]:
        calls.append(("startup", kwargs["init_functions"]))
        assert sentry_filters._lifespan_started is False
        try:
            yield
        finally:
            calls.append("datasources closed")

    async def stop_runtime(budget: float) -> None:
        calls.append(("stop runtime", budget))

    monkeypatch.setattr(srv.app_factory, "lifespan", library_lifespan)
    monkeypatch.setattr(srv, "stop_runtime", stop_runtime)
    try:
        async with srv.lifespan(srv.app):
            assert sentry_filters._lifespan_started is True
    finally:
        sentry_filters.mark_lifespan_started(started=False)
    assert calls == [
        ("startup", srv._INIT_FUNCTIONS),
        ("stop runtime", srv._settings.background_shutdown_seconds),
        "datasources closed",
    ]


async def test_stop_runtime_order(monkeypatch: pytest.MonkeyPatch) -> None:
    from server import server as srv

    order: list[str] = []

    async def bots(budget: float) -> None:
        order.append("bots")

    async def loops(within: float) -> set:
        order.append("loops")
        return set()

    async def clients() -> None:
        order.append("clients")

    monkeypatch.setattr(srv._handler, "shutdown", bots)
    monkeypatch.setattr(srv.background, "stop_tracked", loops)
    monkeypatch.setattr(srv._handler, "close_clients", clients)
    await srv.stop_runtime(1.0)
    assert order == ["bots", "loops", "clients"]


# ------------------------------------------------------------ bot runtime


async def test_bot_shutdown_stops_intake_and_names_cut_updates(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    handler = BotHandler()
    gateway = MagicMock()
    gateway.stop = AsyncMock()
    poll_task = asyncio.create_task(asyncio.sleep(3600), name="bale-poller")
    quick = asyncio.create_task(asyncio.sleep(0.01), name="bale-update-quick")
    stuck = asyncio.create_task(asyncio.sleep(3600), name="bale-update-stuck")
    monkeypatch.setattr(BotHandler, "_gateways", {"tg_bot": gateway})
    monkeypatch.setattr(handler, "_runtime_tasks", [poll_task])
    monkeypatch.setattr(poller, "_background_tasks", {quick, stuck})
    monkeypatch.setattr(logging.getLogger(background.__name__), "disabled", False)
    try:
        with caplog.at_level(logging.INFO):
            await handler.shutdown(0.3)
    finally:
        BotHandler._stopping = False

    gateway.stop.assert_awaited_once()
    assert poll_task.cancelled()
    assert quick.done() and not quick.cancelled()
    assert stuck.cancelled()
    assert "cancelling 1 in-flight Bale updates" in caplog.text
    assert "bale-update-stuck" in caplog.text


async def test_bot_shutdown_is_bounded_when_a_gateway_hangs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    handler = BotHandler()

    async def hang() -> None:
        await asyncio.sleep(3600)

    gateway = MagicMock()
    gateway.stop = AsyncMock(side_effect=hang)
    monkeypatch.setattr(BotHandler, "_gateways", {"tg_bot": gateway})
    monkeypatch.setattr(handler, "_runtime_tasks", [])
    started = time.monotonic()
    try:
        await handler.shutdown(0.2)
    finally:
        BotHandler._stopping = False
    assert time.monotonic() - started < 2
    assert "Kurigram gateways did not stop within" in caplog.text


async def test_supervisor_returns_quietly_once_stopping(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = BotHandler()
    monkeypatch.setattr(BotHandler, "_gateways", {})
    gateway = MagicMock()

    async def served_until_stop() -> None:
        BotHandler._stopping = True  # shutdown() stopped this gateway

    gateway.start = AsyncMock(side_effect=served_until_stop)
    try:
        with (
            patch.object(handler, "_build_telegram_gateway", return_value=gateway),
            caplog.at_level(logging.INFO),
        ):
            await handler._supervise_telegram_gateway("tg_bot", "token")
        task = asyncio.create_task(asyncio.sleep(0), name="kurigram-tg_bot")
        await task
        BotHandler._log_runtime_task_result(task)
    finally:
        BotHandler._stopping = False
    assert "ended without an exception" not in caplog.text
    assert "Kurigram gateway for tg_bot stopped" in caplog.text
    assert "Runtime task stopped: kurigram-tg_bot" in caplog.text
    assert BotHandler._gateways["tg_bot"] is gateway


async def test_close_clients_closes_telebot_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bot stops logged 'Unclosed client session' at ERROR."""
    from telebot import asyncio_helper

    from apps.bots.bale.bot import close_http_sessions

    session = aiohttp.ClientSession()
    monkeypatch.setattr(asyncio_helper.session_manager_bale, "session", session)
    monkeypatch.setattr(asyncio_helper.session_manager, "session", None)
    await BotHandler().close_clients()
    assert session.closed
    assert await close_http_sessions() == 0


async def test_close_clients_logs_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "apps.bots.bale.bot.close_http_sessions",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await BotHandler().close_clients()
    assert "failed to close Bale HTTP sessions" in caplog.text


async def test_gateway_stop_disconnects_once_and_logs_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from apps.bots.telegram.gateway import KurigramGateway

    gateway = KurigramGateway("tg_bot", 1, "hash", "token")
    gateway._client = MagicMock()
    gateway._client.stop = AsyncMock(side_effect=ConnectionError("already terminated"))
    logging.getLogger("apps.bots.telegram.gateway").disabled = False
    await gateway.stop()
    gateway._client.stop.assert_awaited_once()
    assert "did not stop cleanly" in caplog.text


# ---------------------------------------------------------- background


async def test_tracked_loops_are_cancelled_and_stubborn_ones_named(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger(background.__name__), "disabled", False)
    loop_task = background.track(
        asyncio.create_task(asyncio.sleep(3600), name="ai-task-poller")
    )
    assert loop_task in background.tracked()
    assert await background.stop_tracked(1.0) == set()
    assert loop_task.cancelled()
    assert loop_task not in background.tracked()

    async def stubborn() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(background.CANCEL_GRACE_SECONDS + 0.3)  # slow cleanup

    task = asyncio.create_task(stubborn(), name="slow-cleanup")
    await asyncio.sleep(0)
    still = await background.cancel_tasks([task], within=0.05, label="loops")
    assert still == {task}
    assert "slow-cleanup" in caplog.text
    await task
    assert await background.drain_tasks([task], within=0.1, label="x") == set()


async def test_cancel_with_no_budget_left_is_not_reported_as_stuck(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop_runtime passes ``within=0`` once the bot shutdown used the budget."""
    monkeypatch.setattr(logging.getLogger(background.__name__), "disabled", False)

    async def loop_with_cleanup() -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0.01)  # e.g. closing a client

    task = background.track(
        asyncio.create_task(loop_with_cleanup(), name="ai-task-poller")
    )
    await asyncio.sleep(0)
    with caplog.at_level(logging.WARNING, logger=background.__name__):
        assert await background.stop_tracked(0.0) == set()
    assert task.cancelled()
    assert "still running" not in caplog.text
