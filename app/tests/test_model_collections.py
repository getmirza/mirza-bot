"""
Every bot model is registered at startup with its own collection.

0.2.65 gave BotUser a ``Settings(UserOwnedEntity.Settings)`` subclass. It
inherited ``__abstract__ = True``, so startup left BotUser out, it read the
parent's empty ``UserOwnedEntity`` collection, and every user was asked to
log in again.
"""

import inspect

from beanie import Document
from fastapi_mongo_base.db.mongo import discover_beanie_document_models

from apps.bots.common import models


def _module_documents() -> set[type]:
    return {
        cls
        for _, cls in inspect.getmembers(models, inspect.isclass)
        if issubclass(cls, Document) and cls.__module__ == models.__name__
    }


def test_bot_user_is_registered_at_startup():
    assert models.BotUser in discover_beanie_document_models()


def test_every_bot_model_is_registered_at_startup():
    missing = _module_documents() - set(discover_beanie_document_models())
    assert not missing, sorted(c.__name__ for c in missing)


def test_bot_user_keeps_its_collection_name():
    assert getattr(models.BotUser.Settings, "name", None) == "BotUser"
