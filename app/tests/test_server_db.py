"""Smoke test for server db module."""

from unittest.mock import MagicMock, patch

import pytest

from server import db as server_db


def test_get_redis_is_exposed() -> None:
    assert callable(server_db.get_redis)


def test_require_redis_is_exposed() -> None:
    assert callable(server_db.require_redis)


def test_require_redis_raises_when_unconfigured() -> None:
    with (
        patch.object(server_db, "get_redis", return_value=None),
        pytest.raises(server_db.RedisNotConfiguredError),
    ):
        server_db.require_redis()


def test_require_redis_returns_client() -> None:
    client = MagicMock()
    with patch.object(server_db, "get_redis", return_value=client):
        assert server_db.require_redis() is client


def test_redis_text_normalizes_bytes_and_null() -> None:
    assert server_db.redis_text(None) is None
    assert server_db.redis_text(b"token") == "token"
    assert server_db.redis_text("token") == "token"


def test_build_redis_client_skips_empty_uri() -> None:
    assert server_db._build_redis_client("") is None
