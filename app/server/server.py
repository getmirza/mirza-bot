"""FastAPI application factory and router registration."""

from typing import cast

from fastapi import APIRouter, Response
from fastapi_mongo_base.core import app_factory

from apps.ai import task_lifecycle  # ruff: ignore[F401]  registers task metrics
from apps.ai.routes import router as ai_router
from apps.ai.task_poller import start_task_poller
from apps.ai.delivery_ledger import start_delivery_recovery
from apps.ai.unanswered_watchdog import start_unanswered_watchdog
from apps.ai.user_needs_assurance import start_needs_assurance
from apps.bots.bale.routes import router as bale_router
from apps.bots.common.purchase_notify import router as purchase_notify_router
from apps.bots.common.referral_notify import router as referral_notify_router
from apps.bots.common.release_notify import router as release_notify_router
from apps.bots.runtime.handlers import BotHandler
from utils.prom import CONTENT_TYPE, REGISTRY
from utils.sentry_filters import install_http_402_filter
from utils.tracing import install_tracing

from . import config

_settings = cast(config.Settings, config.Settings())
_handler = cast(BotHandler, BotHandler())
app = app_factory.create_app(
    settings=_settings,
    init_functions=[
        _handler.setup,
        start_task_poller,
        start_delivery_recovery,
        start_unanswered_watchdog,
        start_needs_assurance,
    ],
)
install_tracing(app)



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
]:
    server_router.include_router(router)

app.include_router(server_router, prefix=config.Settings.base_path)

install_http_402_filter()
