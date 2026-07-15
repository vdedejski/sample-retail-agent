"""Shared, pooled Redis client.

One process-wide connection pool feeds every Redis user — the schema-summary
cache, the rate limiter, and the idempotency store — instead of opening a fresh
connection per call. Maps directly to ElastiCache in production (same client,
different URL). `redis` is imported lazily so the core agent has no hard
dependency when Redis features are off.
"""
from src.agent import config

_pool = None


def client():
    """Return a Redis client backed by the shared, lazily-created pool."""
    global _pool
    if _pool is None:
        import redis
        _pool = redis.ConnectionPool.from_url(
            config.REDIS_URL,
            socket_timeout=3,
            socket_connect_timeout=3,
            max_connections=16,
            health_check_interval=30,
        )
    import redis
    return redis.Redis(connection_pool=_pool)


def close() -> None:
    """Disconnect the pool on shutdown (called from the server lifespan / atexit)."""
    global _pool
    if _pool is not None:
        _pool.disconnect()
        _pool = None


import atexit  # noqa: E402 — ensure the pool closes on CLI/script exit too
atexit.register(close)
