import logging
import os
from collections.abc import AsyncGenerator, Generator

# Tests must not use the Docker-only Redis hostname from the developer shell
# or from .env (load_dotenv does not override an already-set key).
os.environ["REDIS_URI"] = ""
os.environ.setdefault("WEBHOOK_API_KEY", "test-webhook-key")

import httpx
import pytest
import pytest_asyncio
from beanie import init_beanie
from fastapi_mongo_base import models as base_mongo_models
from fastapi_mongo_base.utils.basic import get_all_subclasses

from server.config import Settings
from server.server import app as fastapi_app


@pytest.fixture(scope="session")
def setup_debugpy() -> None:
    if os.getenv("DEBUGPY", "False").lower() in ("true", "1", "yes"):
        import debugpy  # ruff:ignore[debugger]

        debugpy.listen(("127.0.0.1", 3020))  # ruff:ignore[debugger]
        logging.info("Waiting for debugpy client")
        debugpy.wait_for_client()  # ruff:ignore[debugger]


@pytest.fixture(scope="session")
def mongo_client() -> Generator[object]:
    # TEST_MONGO_URI runs the tests against a real (throwaway!) MongoDB, e.g.
    # to check the durable inbox beyond what mongomock emulates.
    if uri := os.getenv("TEST_MONGO_URI"):
        from pymongo import AsyncMongoClient

        yield AsyncMongoClient(uri)
        return
    from mongomock_motor import AsyncMongoMockClient

    mongo_client: AsyncMongoMockClient = AsyncMongoMockClient()
    yield mongo_client


# Async setup function to initialize the database with Beanie
async def init_db(mongo_client: object) -> None:
    if os.getenv("TEST_MONGO_URI"):
        await mongo_client.drop_database("test_db")  # type: ignore[attr-defined]
    database = mongo_client.get_database("test_db")

    # Patch mongomock Database.list_collection_names to accept extra kwargs
    # from newer beanie versions (authorizedCollections, nameOnly).
    import mongomock

    orig = mongomock.Database.list_collection_names

    def _compat_list(self: object, *args: object, **kwargs: object) -> list[str]:
        kwargs.pop("authorizedCollections", None)
        kwargs.pop("nameOnly", None)
        return orig(self, *args, **kwargs)

    mongomock.Database.list_collection_names = _compat_list

    await init_beanie(
        database=database,
        document_models=get_all_subclasses(base_mongo_models.BaseEntity),
    )


@pytest_asyncio.fixture(scope="session")
async def db(mongo_client: object) -> AsyncGenerator[None]:
    Settings.config_logger()
    logging.info("Initializing database")
    await init_db(mongo_client)
    logging.info("Database initialized")
    yield
    logging.info("Cleaning up database")


@pytest.fixture(autouse=True)
def no_signup_gift_call() -> Generator[object]:
    """
    Keep every signup in a test away from the real shop, which gives nothing.

    Yields the real client method, for the test of that method itself.
    """
    from unittest.mock import AsyncMock, patch

    from utils.clients.finance import ShopClient

    real = ShopClient.grant_signup_gift
    with patch.object(
        ShopClient, "grant_signup_gift", AsyncMock(return_value={"granted": False})
    ):
        yield real


@pytest.fixture(autouse=True)
def no_title_model() -> Generator[None]:
    """
    Never call the real title model; files are named from their content.

    Tests that check titling patch ``suggest_result_title`` themselves.
    """
    from unittest.mock import AsyncMock, patch

    with patch(
        "apps.bots.common.titles.suggest_result_title", AsyncMock(return_value=None)
    ):
        yield


@pytest_asyncio.fixture(autouse=True)
async def isolated_delivery_state(db: None) -> AsyncGenerator[None]:
    """Keep durable delivery/action/support records isolated between scenarios."""
    from apps.bots.common.models import (
        ActionRequest,
        BaleInboxUpdate,
        FeedbackCase,
        SupportCounter,
        SupportMessage,
        SupportPending,
        TaskDelivery,
        TelegramInboxUpdate,
    )

    for model in (
        ActionRequest,
        BaleInboxUpdate,
        FeedbackCase,
        SupportCounter,
        SupportMessage,
        SupportPending,
        TaskDelivery,
        TelegramInboxUpdate,
    ):
        await model.delete_all()
    yield
    for model in (
        ActionRequest,
        BaleInboxUpdate,
        FeedbackCase,
        SupportCounter,
        SupportMessage,
        SupportPending,
        TaskDelivery,
        TelegramInboxUpdate,
    ):
        await model.delete_all()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        for fixture_name in ("setup_debugpy", "db"):
            if fixture_name not in item.fixturenames:
                item.fixturenames.append(fixture_name)


@pytest_asyncio.fixture(scope="session")
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    """Fixture to provide an AsyncClient for FastAPI app."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url=f"https://test.uln.me{Settings.base_path}",
    ) as ac:
        yield ac


@pytest_asyncio.fixture(scope="session")
async def authenticated_client(
    client: httpx.AsyncClient,
) -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url=client.base_url,
        headers={"x-api-key": os.getenv("API_KEY") or ""},
    ) as ac:
        yield ac


@pytest.fixture
def sentry_events() -> Generator[list[dict]]:
    """
    Run with a real Sentry client and the bot's hooks; record events, no network.

    Events are serialised payloads exactly as they would leave the process.
    """
    import sentry_sdk
    from sentry_sdk.transport import Transport

    from utils import sentry_filters

    events: list[dict] = []

    class _Capture(Transport):
        def capture_envelope(self, envelope: object) -> None:
            event = envelope.get_event()  # type: ignore[attr-defined]
            if event is not None:
                events.append(event)

    sentry_sdk.init(
        dsn="https://public@sentry.invalid/1",
        transport=_Capture(),
        release="test",
        before_send=sentry_filters.before_send,
        before_send_transaction=sentry_filters.before_send_transaction,
        before_breadcrumb=sentry_filters.before_breadcrumb,
    )
    try:
        yield events
    finally:
        sentry_sdk.get_global_scope().set_client(None)
        sentry_sdk.get_isolation_scope().clear_breadcrumbs()
