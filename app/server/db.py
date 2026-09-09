"""Database initialization helpers."""

from __future__ import annotations

from typing import cast

from redis.asyncio import Redis

from .config import Settings


def _build_redis_client(redis_uri: str) -> Redis | None:
    """
    Build the async Redis client, or None if Redis isn't configured.

    decode_responses=True is required, not optional: fastapi_mongo_base's
    own init_redis() constructs a client without it, which makes
    hgetall()/smembers() return bytes keys/values -- pending_tasks.py
    indexes/compares those as plain str (e.g. data["meta_data"]), which
    raises KeyError/behaves wrong on every call with an undecoded client.
    Building our own client here instead of using that shared one is the fix.
    An empty redis_uri (as in the test environment, see conftest.py) means
    Redis-backed features are simply unavailable -- matches init_redis()'s
    own "not configured" behavior.
    """
    if not redis_uri:
        return None
    return Redis.from_url(
        redis_uri,
        socket_connect_timeout=1,
        socket_timeout=1,
        decode_responses=True,
    )


_settings = cast(Settings, Settings())
redis: Redis | None = _build_redis_client(_settings.redis_uri)


class RedisNotConfiguredError(RuntimeError):
    """Raised when Redis-backed features run without a configured client."""


def get_redis() -> Redis | None:
    """Return the shared async Redis client, or None if Redis isn't configured."""
    return redis


def require_redis() -> Redis:
    """Return the shared Redis client, or raise if Redis isn't configured."""
    client = get_redis()
    if client is None:
        raise RedisNotConfiguredError()
    return client


def redis_text(value: bytes | str | None) -> str | None:
    """Normalize a Redis GET/HGET value to str when decode_responses is on."""
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode()
    return value
