"""Fetch and cache BigQuery table schemas, formatted for the SQL prompt.

The cached JSON is stored in a file ("file") or in Redis/ElastiCache ("redis",
config.SCHEMA_CACHE_BACKEND) — the Redis path is what actually exercises the
cache tier. Either way it just avoids re-fetching table schemas on every start.
"""
import json

from bg_client import BigQueryRunner
from src.agent import config

_CACHE_FILE = config.DATA_DIR / "schema_cache.json"
_CACHE_KEY = f"schema_summary:{config.DATASET_ID}"


def _cache_get() -> dict | None:
    if config.SCHEMA_CACHE_BACKEND == "redis":
        try:
            from src.agent import redis_client
            raw = redis_client.client().get(_CACHE_KEY)
            return json.loads(raw) if raw else None
        except Exception:
            return None
    if _CACHE_FILE.exists():
        return json.loads(_CACHE_FILE.read_text())
    return None


def _cache_set(schemas: dict) -> None:
    if config.SCHEMA_CACHE_BACKEND == "redis":
        try:
            from src.agent import redis_client
            redis_client.client().set(
                _CACHE_KEY, json.dumps(schemas), ex=config.SCHEMA_CACHE_TTL
            )
        except Exception:
            pass
        return
    _CACHE_FILE.parent.mkdir(exist_ok=True)
    _CACHE_FILE.write_text(json.dumps(schemas, indent=2))


def get_schema_summary(runner: BigQueryRunner, refresh: bool = False) -> str:
    schemas = None if refresh else _cache_get()
    if schemas is None:
        schemas = {table: runner.get_table_schema(table) for table in config.TABLES}
        _cache_set(schemas)

    lines = []
    for table, columns in schemas.items():
        lines.append(f"Table `{config.DATASET_ID}.{table}`:")
        for col in columns:
            desc = f" — {col['description']}" if col.get("description") else ""
            lines.append(f"  - {col['name']} ({col['type']}){desc}")
        lines.append("")
    return "\n".join(lines)
