"""Fixtures shared by Activity tests that execute steering against Redis."""

import subprocess
import time

import pytest
import redis as redis_lib


def _b(value):
    return value if isinstance(value, bytes) else str(value).encode("utf-8")


class FakeRedis:
    """Minimal Redis client for the Activity flag tests."""

    def __init__(self):
        self.kv = {}
        self.hashes = {}
        self.expiry = {}

    def _alive(self, key):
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

    def exists(self, key):
        return int(self._alive(key))

    def delete(self, *keys):
        removed = 0
        for key in keys:
            removed += int(self._alive(key))
            self.kv.pop(key, None)
            self.hashes.pop(key, None)
            self.expiry.pop(key, None)
        return removed

    def ttl(self, key):
        if not self._alive(key):
            return -2
        deadline = self.expiry.get(key)
        return -1 if deadline is None else max(0, int(deadline - time.time() + 0.999))

    def expire(self, key, seconds):
        if not self._alive(key):
            return False
        self.expiry[key] = time.time() + seconds
        return True

    def hset(self, key, field, value):
        self._alive(key)
        fields = self.hashes.setdefault(key, {})
        added = int(_b(field) not in fields)
        fields[_b(field)] = _b(value)
        return added

    def hdel(self, key, *fields):
        if not self._alive(key):
            return 0
        removed = sum(self.hashes[key].pop(_b(field), None) is not None for field in fields)
        if not self.hashes[key]:
            self.delete(key)
        return removed

    def hgetall(self, key):
        return dict(self.hashes.get(key, {})) if self._alive(key) else {}


@pytest.fixture
def redis(monkeypatch):
    """Provide the isolated Redis-like client expected by flag tests."""
    from docsgpt.activity import flags

    client = FakeRedis()
    monkeypatch.setattr(flags, "get_redis_instance", lambda: client)
    monkeypatch.setattr(flags, "_stop_redis", lambda: client)
    return client


@pytest.fixture(scope="module")
def redis_server():
    """Run isolated Redis for Activity tests, with no application data in it."""
    container = subprocess.run(
        [
            "docker", "run", "--rm", "-d", "-p", "127.0.0.1::6379", "redis:7-alpine",
            "redis-server", "--save", "", "--appendonly", "no",
        ],
        capture_output=True, text=True, check=True, timeout=45,
    ).stdout.strip()
    try:
        port_line = subprocess.run(
            ["docker", "port", container, "6379/tcp"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip().splitlines()[0]
        port = int(port_line.rsplit(":", 1)[1])
        client = redis_lib.Redis(host="127.0.0.1", port=port, socket_connect_timeout=1, socket_timeout=1)
        deadline = time.monotonic() + 10
        while True:
            try:
                client.ping()
                break
            except redis_lib.ConnectionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        yield client
    finally:
        subprocess.run(["docker", "stop", container], capture_output=True, text=True, timeout=15, check=True)
