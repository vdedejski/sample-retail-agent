"""Postgres connection pool + app tables (personas, user prefs).

The same Postgres that backs the LangGraph checkpointer also holds the small
relational config — personas and per-user preferences — so there's one
relational store (→ RDS/Aurora in production). A `ConnectionPool` (not a single
shared connection) gives bounded concurrency for the FastAPI threadpool and
transparently replaces connections dropped by the server. psycopg/psycopg_pool
are imported lazily so the core agent has no hard dependency when off.
"""
from src.agent import config

_pool = None


def pool():
    """Return the process-wide connection pool, creating it (and the app tables) once."""
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool
        p = ConnectionPool(
            config.PG_DSN, min_size=1, max_size=10,
            kwargs={"autocommit": True}, open=True,
        )
        with p.connection() as c:
            c.execute("CREATE TABLE IF NOT EXISTS personas (name text PRIMARY KEY, text text)")
            c.execute("CREATE TABLE IF NOT EXISTS user_prefs "
                      "(user_id text PRIMARY KEY, prefs jsonb, tone text)")
            # tone was added later — ensure it exists on pre-existing tables.
            c.execute("ALTER TABLE user_prefs ADD COLUMN IF NOT EXISTS tone text")
        _pool = p
    return _pool


def close() -> None:
    """Close the pool on shutdown (called from the server's lifespan)."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


import atexit  # noqa: E402 — ensure the pool closes on CLI/script exit too
atexit.register(close)
