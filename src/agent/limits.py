"""Edge controls backed by Redis: per-user rate limiting + request idempotency.

Both are enforced at the HTTP edge (the server routes) — the production analogue
is a Redis limiter in the Lambda/API-Gateway ingress, not the agent logic. Both
are env-gated (off by default) and **fail-open**: if Redis is unreachable the
request is allowed through rather than the whole API going down because a
side-channel is unavailable. A limiter outage must never be an availability
outage.

Rate limiting uses a **token bucket** evaluated by a Lua script, so the
read-modify-write is atomic on the Redis server — correct even under many
concurrent requests for the same user (a plain GET/INCR/SET would race). The
bucket refills continuously (`RATE_LIMIT_RPM/60` tokens/sec) up to a capacity of
`RATE_LIMIT_BURST`, allowing short bursts while bounding the sustained rate.

Idempotency uses `SET key val NX EX ttl`: the first request for a key wins and
runs; a duplicate sees the marker and is either told it's in progress or replayed
the stored result — so a client/network retry can't double-run a turn (e.g.
double-save a report or re-issue a delete).
"""
import logging

from src.agent import config, redis_client

# Token-bucket refill, atomic on the server. Uses Redis TIME (no client clock
# skew across app servers). Returns {allowed, tokens_left, retry_after_seconds}.
_BUCKET_LUA = """
local key      = KEYS[1]
local capacity = tonumber(ARGV[1])
local rate     = tonumber(ARGV[2])   -- tokens per second
local cost     = tonumber(ARGV[3])
local t        = redis.call('TIME')
local now      = tonumber(t[1]) + tonumber(t[2]) / 1000000.0
local data     = redis.call('HMGET', key, 'tokens', 'ts')
local tokens   = tonumber(data[1])
local ts       = tonumber(data[2])
if tokens == nil then tokens = capacity; ts = now end
tokens = math.min(capacity, tokens + math.max(0, now - ts) * rate)
local allowed = 0
local retry   = 0
if tokens >= cost then
  allowed = 1
  tokens  = tokens - cost
else
  retry = (cost - tokens) / rate
end
redis.call('HMSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, math.ceil(capacity / rate) + 1)
return {allowed, tostring(tokens), tostring(retry)}
"""

_script = None
_IN_PROGRESS = "__in_progress__"


def _bucket_script():
    global _script
    if _script is None:
        _script = redis_client.client().register_script(_BUCKET_LUA)
    return _script


def _token_bucket(key: str, capacity: int, rate: float, cost: int = 1) -> tuple[bool, float, float]:
    """Atomically take `cost` tokens from `key`'s bucket. Returns (allowed, left, retry_after)."""
    allowed, left, retry = _bucket_script()(keys=[key], args=[capacity, rate, cost])
    return bool(allowed), float(left), float(retry)


def rate_limit(user_id: str) -> tuple[bool, float, float]:
    """Rate-limit one request for a user. Returns (allowed, retry_after_s, tokens_left).

    No-op (always allowed) when disabled; fail-open on any Redis error.
    """
    if not config.RATE_LIMIT_ENABLED:
        return True, 0.0, -1.0
    try:
        allowed, left, retry = _token_bucket(
            f"rl:{user_id}", config.RATE_LIMIT_BURST, config.RATE_LIMIT_RPM / 60.0
        )
        return allowed, retry, left
    except Exception as exc:  # limiter must never take the API down
        logging.warning(f"rate limiter unavailable ({exc}); allowing request")
        return True, 0.0, -1.0


# ── Idempotency ─────────────────────────────────────────────────────────────
def idem_begin(key: str) -> tuple[str, str | None]:
    """Claim an idempotency key. Returns one of:

    ("new", None)            — first time; caller should process and then call idem_complete
    ("in_progress", None)    — a request with this key is still running
    ("done", result_string)  — a prior request finished; replay this stored result
    """
    try:
        r = redis_client.client()
        k = f"idem:{key}"
        if r.set(k, _IN_PROGRESS, nx=True, ex=config.IDEMPOTENCY_TTL):
            return "new", None
        val = r.get(k)
        if val is None:  # expired between SET and GET — try to claim again
            if r.set(k, _IN_PROGRESS, nx=True, ex=config.IDEMPOTENCY_TTL):
                return "new", None
            return "in_progress", None
        val = val.decode() if isinstance(val, bytes) else val
        return ("in_progress", None) if val == _IN_PROGRESS else ("done", val)
    except Exception as exc:  # fail-open: treat as a fresh request
        logging.warning(f"idempotency store unavailable ({exc}); processing without dedupe")
        return "new", None


def idem_complete(key: str, result: str) -> None:
    """Store the final result so a later duplicate replays it instead of re-running."""
    try:
        redis_client.client().set(f"idem:{key}", result, ex=config.IDEMPOTENCY_TTL)
    except Exception as exc:
        logging.warning(f"idempotency result not stored ({exc})")


def idem_fail(key: str) -> None:
    """Clear the in-progress marker (turn errored / produced no final) so a retry can proceed."""
    try:
        redis_client.client().delete(f"idem:{key}")
    except Exception:
        pass
