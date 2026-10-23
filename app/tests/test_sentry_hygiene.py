"""
What reaches GlitchTip, end to end through a real Sentry client.

Each test uses the ``sentry_events`` fixture: the bot's ``before_send`` /
``before_breadcrumb`` hooks with a transport that records the serialised
events instead of sending them.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import sentry_sdk
from fastapi import FastAPI

from utils import sentry_filters
from utils.sentry_filters import is_server_process, long_poll_scope
from utils.tracing import get_trace_id, install_tracing, trace_scope
from utils.version import app_version, release_label
from utils.work_scope import work_scope

APP_DIR = Path(__file__).resolve().parents[1]
STALE = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"
TOKEN = "2124395980:Os9fakeTokenAbcdefghijklmnopqrstuv1"
SECRET = TOKEN.split(":")[1]
PRESIGNED = (
    "https://rfs.uln.me/test/media/u/h?AWSAccessKeyId=AKIAFAKEKEY0001"
    "&Signature=c2lnbmF0dXJlZmFrZQ%3D%3D&Expires=1792510130"
)


@pytest.fixture
def enabled_loggers() -> Iterator[None]:
    """Re-enable loggers that the session fixtures' dictConfig disabled."""
    names = (
        "httpx",
        "TeleBot",
        "fastapi_mongo_base.errors.handlers",
        "apps.bots.runtime.poller",
        "apps.bots.telegram.gateway",
    )
    saved = {}
    for name in names:
        log = logging.getLogger(name)
        saved[name] = (log.disabled, log.level)
        log.disabled = False
        log.setLevel(logging.INFO)
    try:
        yield
    finally:
        for name, (disabled, level) in saved.items():
            logging.getLogger(name).disabled = disabled
            logging.getLogger(name).setLevel(level)


def _errors(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("level") in {"error", "fatal"}]


# ------------------------------------------------------------ secrets


def test_breadcrumbs_frames_and_values_carry_no_secrets(
    sentry_events: list[dict], enabled_loggers: None
) -> None:
    """MIRZA-BOT-3..I stored the Bale token in httplib breadcrumbs."""
    with work_scope("bale.update"):
        sentry_sdk.add_breadcrumb(
            type="http",
            category="httplib",
            data={"url": f"https://tapi.bale.ai/bot{TOKEN}/getUpdates"},
        )
        logging.getLogger("httpx").info(
            "HTTP Request: %s %s",
            "GET",
            httpx.URL(f"https://tapi.bale.ai/file/bot{TOKEN}/f"),
        )
        token = TOKEN  # a frame variable, as in telebot's _process_request
        request = httpx.Request("GET", PRESIGNED)
        try:
            httpx.Response(404, request=request).raise_for_status()
        except httpx.HTTPStatusError:
            assert token
            sentry_sdk.capture_exception()

    assert len(sentry_events) == 1
    payload = json.dumps(sentry_events[0])
    assert SECRET not in payload
    assert "c2lnbmF0dXJlZmFrZQ" not in payload
    assert "AKIAFAKEKEY0001" not in payload
    assert "tapi.bale.ai/bot2124395980:<redacted>/getUpdates" in payload
    crumbs = sentry_events[0]["breadcrumbs"]["values"]
    assert {c.get("category") for c in crumbs} >= {"httplib", "httpx"}


@pytest.mark.parametrize(
    ("url", "query"),
    [
        (
            PRESIGNED,
            "AWSAccessKeyId=<redacted>&Signature=<redacted>&Expires=1792510130",
        ),
        (
            (
                "https://rfs.uln.me/test/media/u/h?Signature=c2lnbmF0dXJlZmFrZQ%3D%3D"
                "&AWSAccessKeyId=AKIAFAKEKEY0001&Expires=1792510130"
            ),
            "Signature=<redacted>&AWSAccessKeyId=<redacted>&Expires=1792510130",
        ),
    ],
)
def test_real_httpx_request_breadcrumb_query_is_redacted(
    sentry_events: list[dict], enabled_loggers: None, url: str, query: str
) -> None:
    """MIRZA-BOT-D/F/H stored ``"http.query": "AWSAccessKeyId=<plain key>&..."``."""
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    with work_scope("bale.update"), httpx.Client(transport=transport) as client:
        assert client.get(url).status_code == 200
        sentry_sdk.capture_message("download failed")

    assert len(sentry_events) == 1
    payload = json.dumps(sentry_events[0])
    assert "AKIAFAKEKEY0001" not in payload
    assert "c2lnbmF0dXJlZmFrZQ" not in payload
    crumbs = sentry_events[0]["breadcrumbs"]["values"]
    queries = [
        crumb["data"]["http.query"]
        for crumb in crumbs
        if isinstance(crumb.get("data"), dict) and "http.query" in crumb["data"]
    ]
    assert queries == [query], crumbs


# ------------------------------------------------------------ trace isolation


def test_each_unit_of_work_gets_its_own_sentry_trace_and_app_tag(
    sentry_events: list[dict],
) -> None:
    """BOT-5/6/7 shared one process-wide Sentry trace; now one per unit."""
    with trace_scope(STALE):  # a long-lived context that leaked a user's trace
        with work_scope("telegram.message") as first:
            sentry_sdk.add_breadcrumb(message="user A private step")
            sentry_sdk.capture_message("first")
        with work_scope("telegram.message") as second:
            sentry_sdk.capture_message("second")

    assert STALE not in {first, second}
    assert first != second
    one, two = sentry_events
    assert one["tags"]["app_trace_id"] == first
    assert two["tags"]["app_trace_id"] == second
    assert one["tags"]["work"] == "telegram.message"
    assert one["contexts"]["trace"]["trace_id"] != two["contexts"]["trace"]["trace_id"]
    second_crumbs = json.dumps(two.get("breadcrumbs", {}))
    assert "user A private step" not in second_crumbs


def test_adopted_task_trace_wins_over_ingress_tag(sentry_events: list[dict]) -> None:
    from utils.tracing import adopt_trace_id

    with work_scope("ai.delivery") as ingress:
        adopt_trace_id(STALE)
        sentry_sdk.capture_message("delivery failed")
    assert ingress != STALE
    assert sentry_events[0]["tags"]["app_trace_id"] == STALE


async def test_bale_update_failure_is_captured_inside_its_scope(
    sentry_events: list[dict], enabled_loggers: None
) -> None:
    from apps.bots.runtime import poller

    seen: dict[str, str | None] = {}

    async def boom(payload: dict, bot_name: str) -> None:
        seen["trace"] = get_trace_id()
        raise RuntimeError("handler crashed")

    with (
        trace_scope(STALE),
        patch("apps.bots.bale.handler.handle_bale_update", boom),
    ):
        await poller._handle_update_safely({"message": {}}, "bale_bot")

    assert seen["trace"] not in {None, STALE}
    (event,) = _errors(sentry_events)
    assert event["tags"]["app_trace_id"] == seen["trace"]
    assert event["exception"]["values"][-1]["type"] == "RuntimeError"


# ------------------------------------------------------- expected noise


def test_telebot_connection_error_is_dropped_only_inside_a_long_poll(
    sentry_events: list[dict], enabled_loggers: None
) -> None:
    """MIRZA-BOT-I: the poller reports sustained outages itself."""
    telebot = logging.getLogger("TeleBot")
    with work_scope("bale.poll"), long_poll_scope():
        telebot.error("Aiohttp ClientError: ClientConnectorError")
        telebot.error("Unknown error: ValueError")
    telebot.error("Aiohttp ClientError: ClientConnectorError")  # e.g. sendMessage

    messages = [e["logentry"]["message"] for e in _errors(sentry_events)]
    assert messages == [
        "Unknown error: ValueError",
        "Aiohttp ClientError: ClientConnectorError",
    ]


async def test_unhandled_request_error_is_one_event_with_frames(
    sentry_events: list[dict], enabled_loggers: None
) -> None:
    """AI-TOOLKIT-9/A: one failure produced three issues (two message copies)."""
    from fastapi_mongo_base.core.app_factory import setup_exception_handlers

    app = FastAPI()
    setup_exception_handlers(app=app)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("conversion source unavailable")

    install_tracing(app)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://bot") as client:
        response = await client.get("/boom")

    assert response.status_code == 500
    errors = _errors(sentry_events)
    assert len(errors) == 1, [e.get("logentry") for e in errors]
    event = errors[0]
    assert event["exception"]["values"][-1]["type"] == "RuntimeError"
    assert event["exception"]["values"][-1]["stacktrace"]["frames"]
    assert event["tags"]["app_trace_id"] == response.headers["x-trace-id"]


def test_other_request_handler_errors_are_kept(
    sentry_events: list[dict], enabled_loggers: None
) -> None:
    handlers_log = logging.getLogger("fastapi_mongo_base.errors.handlers")
    handlers_log.error("Exception: %s %s", "Traceback ...", "boom")
    handlers_log.error("Exception on request: %s", "http://bot/x")
    handlers_log.error("MongoDB error on %s: %s", "http://bot/x", "timeout")
    messages = [e["logentry"]["message"] for e in _errors(sentry_events)]
    assert messages == ["MongoDB error on %s: %s"]


# ------------------------------------------------- process and release


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["main.py"], True),
        (["/app/main.py"], True),
        (["/usr/local/bin/uvicorn", "main:app"], True),
        (["/usr/local/lib/python3.13/site-packages/uvicorn/__main__.py"], True),
        (["/usr/local/lib/python3.13/site-packages/pytest/__main__.py"], False),
        (["/app/__main__.py"], False),
        (["-c"], False),
        ([""], False),
        ([], False),
        (["scripts/backfill.py"], False),
        (["/usr/local/bin/pytest"], False),
    ],
)
def test_only_the_server_process_reports(argv: list[str], expected: bool) -> None:
    assert is_server_process(argv) is expected
    dsn = "https://public@sentry.invalid/1"
    assert sentry_filters.sentry_dsn_for_process(dsn, argv) == (
        dsn if expected else None
    )


def test_init_sentry_uses_the_hooks_and_the_code_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi_mongo_base.core.config import project_settings

    monkeypatch.setattr(
        project_settings, "sentry_dsn", "https://public@sentry.invalid/1"
    )
    monkeypatch.setenv("GIT_SHA", "cd94ce5f00dfeedbeef")
    init = MagicMock()
    with patch("sentry_sdk.init", init):
        assert sentry_filters.init_sentry(["-c"]) is None
        init.assert_not_called()
        release = sentry_filters.init_sentry(["main.py"])

    assert release == f"{app_version()}+cd94ce5f00df"
    kwargs = init.call_args.kwargs
    assert kwargs["release"] == release
    assert kwargs["before_send"] is sentry_filters.before_send
    assert kwargs["before_breadcrumb"] is sentry_filters.before_breadcrumb
    assert kwargs["before_send_transaction"] is sentry_filters.before_send_transaction

    monkeypatch.setattr(project_settings, "sentry_dsn", None)
    with patch("sentry_sdk.init", init):
        assert sentry_filters.init_sentry(["main.py"]) is None


def test_release_ignores_a_malformed_git_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_SHA", "not a sha")
    assert release_label() == app_version()
    monkeypatch.delenv("GIT_SHA")
    assert release_label() == app_version()


def test_library_sentry_setup_is_disabled_for_the_bot() -> None:
    """fastapi_mongo_base would re-initialise Sentry without the hooks."""
    from server.config import Settings

    assert Settings.sentry_dsn is None


def test_adhoc_python_c_import_does_not_initialise_sentry() -> None:
    """MIRZA-BOT-8/9/A/B: ``docker exec ... python -c`` reported to production."""
    env = {
        **os.environ,
        "SENTRY_DSN": "https://public@sentry.invalid/1",
        "REDIS_URI": "",
        "PYTHONPATH": str(APP_DIR),
    }
    script = (
        "import sentry_sdk, server.server\n"
        "print('ACTIVE' if sentry_sdk.get_client().is_active() else 'INACTIVE')\n"
    )
    result = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]
        [sys.executable, "-c", script],
        cwd=APP_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "INACTIVE"


# ------------------------------------------------------- Bale long-poll


async def test_sustained_poll_outage_reaches_sentry_once(
    sentry_events: list[dict],
    enabled_loggers: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.bots.runtime import poller
    from server.config import Settings

    request_timeout = type("RequestTimeout", (Exception,), {})

    async def failing_poll(**_: object) -> list[object]:
        logging.getLogger("TeleBot").error("Aiohttp ClientError: ClientConnectorError")
        raise request_timeout("Request timeout. Request: method=post url=getUpdates")

    monkeypatch.setattr(Settings, "bale_poll_outage_failures", 3)
    monkeypatch.setattr(Settings, "bale_poll_outage_seconds", 3600.0)
    poller._health.clear()
    bot = MagicMock(me="mirzabenevis_bot", last_update_id=7)
    bot.get_updates = AsyncMock(side_effect=failing_poll)
    for _ in range(5):
        with work_scope("bale.poll"):
            assert await poller._fetch_updates(bot) is None

    errors = _errors(sentry_events)
    assert len(errors) == 1, [e.get("logentry") for e in errors]
    assert errors[0]["logentry"]["message"].startswith(
        "Polling: Bale getUpdates outage for %s"
    )
    # Only the bot in the message (one issue per bot), the counts in extra.
    assert errors[0]["logentry"]["params"] == ["mirzabenevis_bot"]
    assert errors[0]["extra"]["poll_failures"] == 3
    assert errors[0]["extra"]["poll_last_error"].startswith(
        "RequestTimeout: Request timeout"
    )
    poller._health.clear()
