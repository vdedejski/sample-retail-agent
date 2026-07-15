"""Rate limiter + idempotency tests (run against a live Redis; skipped if absent).

These exercise the real Lua token bucket and the real SET-NX idempotency path —
the correctness-critical bits — so they need Redis. When Redis isn't running the
whole module is skipped (the pure-function safety suite still covers the rest).
"""
import json
import time
import uuid

import pytest

from src.agent import limits, redis_client
from src.server import routes
from src.server.routes import _idem_capture


def _redis_up() -> bool:
    try:
        redis_client.client().ping()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _redis_up(), reason="Redis not running")


def _key(prefix: str) -> str:
    return f"test:{prefix}:{uuid.uuid4().hex}"


def _client():
    from fastapi.testclient import TestClient
    from src.server import app
    return TestClient(app)


# ── token bucket ─────────────────────────────────────────────────────────────
def test_bucket_allows_burst_then_blocks():
    key = _key("rl")
    # tiny refill rate so nothing refills during the test → exactly `capacity` pass
    results = [limits._token_bucket(key, capacity=3, rate=1e-6)[0] for _ in range(5)]
    assert results == [True, True, True, False, False]
    redis_client.client().delete(key)


def test_bucket_refills_over_time():
    key = _key("rl")
    assert limits._token_bucket(key, capacity=1, rate=50)[0] is True   # spend the one token
    assert limits._token_bucket(key, capacity=1, rate=50)[0] is False  # empty
    time.sleep(0.1)                                                     # 0.1s * 50 = 5 tokens
    assert limits._token_bucket(key, capacity=1, rate=50)[0] is True   # refilled
    redis_client.client().delete(key)


def test_bucket_reports_retry_after_when_blocked():
    key = _key("rl")
    limits._token_bucket(key, capacity=1, rate=1)                      # spend it
    allowed, left, retry = limits._token_bucket(key, capacity=1, rate=1)
    assert allowed is False and retry > 0
    redis_client.client().delete(key)


def test_rate_limit_is_noop_when_disabled(monkeypatch):
    monkeypatch.setattr(limits.config, "RATE_LIMIT_ENABLED", False)
    allowed, retry, left = limits.rate_limit("anyone")
    assert allowed is True and retry == 0.0


def test_rate_limit_enforced_when_enabled(monkeypatch):
    monkeypatch.setattr(limits.config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(limits.config, "RATE_LIMIT_BURST", 2)
    monkeypatch.setattr(limits.config, "RATE_LIMIT_RPM", 1e-4 * 60)     # ~no refill
    user = _key("user")
    verdicts = [limits.rate_limit(user)[0] for _ in range(4)]
    assert verdicts[:2] == [True, True]
    assert verdicts[2] is False
    redis_client.client().delete(f"rl:{user}")


# ── idempotency ──────────────────────────────────────────────────────────────
def test_idempotency_new_then_in_progress_then_done():
    key = _key("idem")
    assert limits.idem_begin(key) == ("new", None)
    assert limits.idem_begin(key) == ("in_progress", None)             # duplicate while running
    limits.idem_complete(key, '{"type":"final","report":"hi"}')
    state, stored = limits.idem_begin(key)
    assert state == "done" and stored == '{"type":"final","report":"hi"}'
    redis_client.client().delete(f"idem:{key}")


def test_idempotency_fail_clears_marker():
    key = _key("idem")
    assert limits.idem_begin(key)[0] == "new"
    limits.idem_fail(key)                                              # errored → marker gone
    assert limits.idem_begin(key)[0] == "new"                         # retry can proceed
    redis_client.client().delete(f"idem:{key}")


def test_idem_capture_stores_final_event():
    """The stream wrapper remembers the final event and stores it for replay."""
    key = _key("idem")
    limits.idem_begin(key)
    stream = iter(['{"type":"node","node":"guardrail"}\n', '{"type":"final","report":"ok"}\n'])
    out = list(_idem_capture(stream, key))
    assert len(out) == 2                                              # passes the stream through
    state, stored = limits.idem_begin(key)
    assert state == "done" and json.loads(stored)["report"] == "ok"
    redis_client.client().delete(f"idem:{key}")


# ── server edge (no agent build needed — all paths short-circuit) ────────────
def test_chat_returns_429_when_rate_limited(monkeypatch):
    monkeypatch.setattr(limits.config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(limits.config, "RATE_LIMIT_BURST", 0)          # empty bucket → instant block
    monkeypatch.setattr(limits.config, "RATE_LIMIT_RPM", 60)
    r = _client().post("/api/chat", json={"user": _key("u"), "message": "hi"})
    assert r.status_code == 429 and "Rate limit" in r.text


def test_chat_replays_done_idempotent_result(monkeypatch):
    monkeypatch.setattr(routes.config, "IDEMPOTENCY_ENABLED", True)
    key = _key("idem")
    limits.idem_complete(key, '{"type":"final","report":"CACHED"}')
    r = _client().post("/api/chat", json={"user": "u", "message": "hi"},
                       headers={"Idempotency-Key": key})
    assert r.status_code == 200 and "CACHED" in r.text                # replayed, agent never ran
    redis_client.client().delete(f"idem:{key}")


def test_chat_409_when_idempotent_request_in_progress(monkeypatch):
    monkeypatch.setattr(routes.config, "IDEMPOTENCY_ENABLED", True)
    key = _key("idem")
    limits.idem_begin(key)                                            # mark in-progress
    r = _client().post("/api/chat", json={"user": "u", "message": "hi"},
                       headers={"Idempotency-Key": key})
    assert r.status_code == 409
    redis_client.client().delete(f"idem:{key}")
