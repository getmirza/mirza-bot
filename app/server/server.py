"""FastAPI application factory and router registration."""

from typing import cast

from fastapi import APIRouter
from fastapi_mongo_base.core import app_factory

from apps.ai.routes import router as ai_router
from apps.ai.task_poller import start_task_poller
from apps.bots.bale.routes import router as bale_router
from apps.bots.runtime.handlers import BotHandler
from utils.sentry_filters import install_http_402_filter

from . import config

_settings = cast(config.Settings, config.Settings())
_handler = cast(BotHandler, BotHandler())
app = app_factory.create_app(
    settings=_settings,
    init_functions=[_handler.setup, start_task_poller],
)

server_router = APIRouter()

for router in [bale_router, ai_router]:
    server_router.include_router(router)

app.include_router(server_router, prefix=config.Settings.base_path)

install_http_402_filter()
