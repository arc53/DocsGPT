"""Shared fixtures for the Activity tests."""

from __future__ import annotations

import math
import time

import pytest


def _b(value) -> bytes:
    return value if isinstance(value, bytes) else str(value).encode("utf-8")


class FakeRedis:
    """In-memory stand-in for the redis-py commands the Activity flags use.

    The repo has no fakeredis dependency. Values come back as bytes, as from
    redis-py; a key past its expiry is gone.
    """

    def __init__(self) -> None:
        self.kv: dict = {}
        self.hashes: dict = {}
        self.expiry: dict = {}

    def _alive(self, key) -> bool:
        deadline = self.expiry.get(key)
        if deadline is not None and deadline <= time.time():
            self.kv.pop(key, None)
            self.hashes.pop(key, None)
            self.expiry.pop(key, None)
        return key in self.kv or key in self.hashes

    def get(self, key):
        return self.kv.get(key) if self._alive(key) else None

    def set(self, key, value, ex=None):
        self.kv[key] = _b(value)
        self.hashes.pop(key, None)
        if ex is None:
            self.expiry.pop(key, None)
        else:
            self.expiry[key] = time.time() + ex
        return True

    def exists(self, key) -> int:
        return int(self._alive(key))

    def delete(self, *keys) -> int:
        removed = 0
        for key in keys:
            if self._alive(key):
                removed += 1
            self.kv.pop(key, None)
            self.hashes.pop(key, None)
            self.expiry.pop(key, None)
        return removed

    def ttl(self, key) -> int:
        if not self._alive(key):
            return -2
        deadline = self.expiry.get(key)
        return -1 if deadline is None else math.ceil(deadline - time.time())

    def expire(self, key, seconds) -> bool:
        if not self._alive(key):
            return False
        self.expiry[key] = time.time() + seconds
        return True

    def hset(self, key, field, value) -> int:
        self._alive(key)
        fields = self.hashes.setdefault(key, {})
        added = int(_b(field) not in fields)
        fields[_b(field)] = _b(value)
        return added

    def hdel(self, key, *fields) -> int:
        if not self._alive(key):
            return 0
        stored = self.hashes[key]
        removed = sum(1 for field in fields if stored.pop(_b(field), None) is not None)
        if not stored:
            self.delete(key)
        return removed

    def hgetall(self, key) -> dict:
        return dict(self.hashes.get(key, {})) if self._alive(key) else {}


@pytest.fixture
def redis(monkeypatch):
    """A ``FakeRedis`` behind both of the flags module's clients."""
    from docsgpt.activity import flags

    fake = FakeRedis()
    monkeypatch.setattr(flags, "get_redis_instance", lambda: fake)
    monkeypatch.setattr(flags, "_stop_redis", lambda: fake)
    return fake

@pytest.fixture
def redis_server(monkeypatch):
    """Use the configured Redis via the stop-flag client for Lua integration."""
    import os
    from uuid import uuid4

    from redis import RedisError

    from docsgpt import cache
    from docsgpt.activity import flags, steering
    from docsgpt.core.settings import settings

    url = os.environ.get("CACHE_REDIS_URL")
    if not url:
        pytest.skip("Set CACHE_REDIS_URL to run the real Redis steering tests")
    monkeypatch.setattr(settings, "CACHE_REDIS_URL", url)
    monkeypatch.setattr(cache, "_redis_creation_failed", False)
    monkeypatch.setattr(flags, "_stop_redis_instance", None)
    client = flags._stop_redis()
    keys = set()
    try:
        try:
            client.ping()
        except RedisError as exc:
            pytest.fail(f"Configured Redis is unavailable: {exc}")

        monkeypatch.setattr(steering, "_STEERING_PREFIX", f"test:steering:{uuid4()}:")
        make_key = steering._key

        def track_key(message_id):
            key = make_key(message_id)
            keys.add(key)
            keys.add(key + ":accepted")
            keys.add(key + ":acknowledged")
            return key

        monkeypatch.setattr(steering, "_key", track_key)
        yield client
    finally:
        try:
            if keys:
                client.delete(*keys)
        finally:
            try:
                try:
                    client.close()
                finally:
                    client.connection_pool.disconnect()
            finally:
                if cache._redis_instance is not None:
                    try:
                        cache._redis_instance.close()
                    finally:
                        cache._redis_instance.connection_pool.disconnect()
