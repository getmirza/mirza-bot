"""FastAPI application factory and router registration."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

from fastapi import APIRouter, FastAPI, Response
from fastapi_mongo_base.core import app_factory

from apps.ai import task_lifecycle  # ruff: ignore[F401]  registers task metrics
from apps.ai.friction import start_friction_judge
from apps.ai.routes import router as ai_router
from apps.ai.task_poller import start_task_poller
from apps.ai.delivery_ledger import start_delivery_recovery
from apps.ai.unanswered_watchdog import start_unanswered_watchdog
from apps.ai.user_needs_assurance import start_needs_assurance
from apps.bots.agent.app_chat import recover as recover_app_chats
from apps.bots.agent.app_chat import router as agent_app_router
from apps.bots.agent.core_routes import router as agent_core_router
from apps.bots.agent.standing import start_standing_orders
from apps.bots.bale.routes import router as bale_router
from apps.bots.common.purchase_notify import router as purchase_notify_router
from apps.bots.common.referral_notify import router as referral_notify_router
from apps.bots.common.release_notify import router as release_notify_router
from apps.bots.common.support_api import router as support_router
from apps.bots.runtime.handlers import BotHandler
from utils import background
from utils.prom import CONTENT_TYPE, REGISTRY
from utils.redaction import install_url_logger_redaction
from utils.sentry_filters import init_sentry, mark_lifespan_started
from utils.tracing import install_tracing

from . import config

# Before the app exists, so its routes are instrumented; a no-op outside the
# server process (``docker exec ... python -c`` probes, scripts, tests).
_sentry_release = init_sentry()
_settings = cast(config.Settings, config.Settings())
_handler = cast(BotHandler, BotHandler())
_INIT_FUNCTIONS = [
    _handler.setup,
    start_task_poller,
    start_delivery_recovery,
    start_unanswered_watchdog,
    start_needs_assurance,
    start_friction_judge,
    recover_app_chats,
    start_standing_orders,
]


async def stop_runtime(budget: float) -> None:
    """
    Stop the bot runtime cooperatively within one ``budget`` (seconds).

    Messenger intake and in-flight updates first, then the job loops, and
    the messenger HTTP sessions last (job loops may still be sending).
    """
    loop_time = asyncio.get_running_loop().time
    deadline = loop_time() + max(budget, 0.0)
    await _handler.shutdown(budget)
    await background.stop_tracked(max(deadline - loop_time(), 0.0))
    await _handler.close_clients()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Run the library lifespan (datasources, init functions), then a bounded stop."""
    mark_lifespan_started(started=False)
    async with app_factory.lifespan(
        app=app, init_functions=_INIT_FUNCTIONS, settings=_settings
    ):
        mark_lifespan_started()
        try:
            yield
        finally:
            await stop_runtime(_settings.background_shutdown_seconds)


app = app_factory.create_app(settings=_settings, lifespan_func=lifespan)
install_tracing(app)
# Root logger: config_logger() above disabled loggers created before it.
if _sentry_release:
    logging.info("Sentry initialized (release=%s)", _sentry_release)
else:
    logging.info("Sentry disabled (no DSN, or not the server process)")



@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Prometheus scrape target; reachable on the Docker network only."""
    return Response(REGISTRY.render(), media_type=CONTENT_TYPE)


server_router = APIRouter()

for router in [
    bale_router,
    ai_router,
    purchase_notify_router,
    referral_notify_router,
    release_notify_router,
    support_router,
    agent_core_router,
    agent_app_router,
]:
    server_router.include_router(router)

app.include_router(server_router, prefix=config.Settings.base_path)

install_url_logger_redaction()
