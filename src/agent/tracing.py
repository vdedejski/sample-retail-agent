"""Structured per-turn trace log (observability), shared by CLI and server.

Backend is env-gated (config.TRACE_BACKEND):
  - "redis" (default): a capped recent-events list in Redis — no local files.
    A Redis outage drops the event (observability is best-effort) rather than
    falling back to disk or failing the turn.
  - "file" (escape hatch): appends to data/traces.jsonl.
"""
import json
import threading
from datetime import datetime

from src.agent import config

_WRITE_LOCK = threading.Lock()
_REDIS_KEY = "agent:traces"

TRACE_FIELDS = ("intent", "sql", "attempts", "error", "row_count",
                "pii_redactions", "saved_report_id")

# Nodes whose payload carries the user-facing result of a turn.
FINAL_NODES = ("scrub_output", "decline", "set_preference", "resolve_reports", "confirm_delete")


def new_turn_id(user: str) -> str:
    return f"{user}-{datetime.now().strftime('%H%M%S%f')}"


def trace(turn_id: str, node: str, payload: dict, channel: str = "cli") -> None:
    """Record one structured event per node transition."""
    event = {
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "turn_id": turn_id,
        "channel": channel,
        "node": node,
        **{k: payload[k] for k in TRACE_FIELDS if k in payload},
    }
    line = json.dumps(event, default=str)
    if config.TRACE_BACKEND == "redis":
        try:
            from src.agent import redis_client
            r = redis_client.client()
            r.lpush(_REDIS_KEY, line)              # newest at head
            r.ltrim(_REDIS_KEY, 0, config.TRACE_MAX - 1)
        except Exception:
            pass  # best-effort: never write locally, never fail the turn
        return
    config.DATA_DIR.mkdir(exist_ok=True)
    with _WRITE_LOCK, (config.DATA_DIR / "traces.jsonl").open("a") as f:
        f.write(line + "\n")


def recent_traces(limit: int = 100) -> list[dict]:
    """Most recent trace events, oldest-first (matches the append-log ordering)."""
    if config.TRACE_BACKEND == "redis":
        try:
            from src.agent import redis_client
            raw = redis_client.client().lrange(_REDIS_KEY, 0, limit - 1)  # newest → oldest
        except Exception:
            return []
        out = []
        for item in reversed(raw):                # → oldest-first
            try:
                out.append(json.loads(item))
            except (json.JSONDecodeError, TypeError):
                continue
        return out
    trace_file = config.DATA_DIR / "traces.jsonl"
    if not trace_file.exists():
        return []
    out = []
    for line in trace_file.read_text().splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # skip a torn line from a concurrent append
    return out
