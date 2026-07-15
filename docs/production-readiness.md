# Road to production

The prototype is functionally complete — it writes and runs BigQuery SQL,
self-heals, gates destructive ops, masks PII, remembers users, and streams over
an API that maps 1:1 to AWS. This document is the honest gap list between *that*
and something you'd put in front of real executives, in priority order.

Legend: ✅ implemented · 🟡 partial / local-only · ⬜ not started (design known)

---

## P0 — ship blockers (do these before any real user touches it)

### 1. Authentication & authorization ⬜  — the single biggest gap
Today the caller **asserts** their own identity: `--user manager_a` on the CLI,
or `{"user": "..."}` in the request body. Nothing verifies it. Every guarantee
that depends on identity — report ownership ("your reports only"), per-user
preferences, per-user rate limits — is therefore only as strong as a client that
could type any name.

- **Fix:** put identity on a verified token, not client input. API Gateway with a
  Cognito / OIDC JWT authorizer (or an ALB OIDC action); the Lambda handler reads
  `user_id` from the validated claims, never from the body. The `user` field in
  `ChatRequest`/`ResumeRequest` gets deleted.
- **Blast radius until fixed:** ownership and PII-scoping are advisory. This is
  why it's P0, not P1.

### 2. Secrets management 🟡
The Gemini key and DB DSNs live in `.env`. Fine locally, not in prod.
- **Fix:** AWS Secrets Manager / SSM Parameter Store, injected at runtime; least-
  privilege IAM; **rotate the key that has been in `.env`** (it should be treated
  as compromised the moment it left a dev machine). BigQuery via a workload-
  identity / read-only service account, not a static key.

### 3. Transport & network security 🟡
Local runs are plain HTTP on localhost.
- **Fix:** TLS everywhere (API Gateway / ALB), private subnets for RDS /
  ElastiCache / Qdrant, security groups, WAF in front of the API, CORS locked to
  the real origin. WebSocket API for the streaming path (the ndjson-over-HTTP
  transport already models the event protocol).

---

## P1 — reliability, cost, and operations

### Reliability
| Item | Status | Notes |
|---|---|---|
| Stateless compute | 🟡 | The graph *is* the Lambda handler body; packaging + API Gateway (WebSocket) is a deploy task, not a code change. |
| Durable, resumable state | ✅ | `PostgresSaver` checkpointer — conversation + pending confirmation survive a restart (verified). Default is in-memory; prod sets `CHECKPOINT_BACKEND=postgres`. |
| Connection pooling | ✅ | `src/agent/pg.py` (psycopg pool) and `src/agent/redis_client.py` (shared Redis pool), both lifespan-closed. |
| **Idempotency** | ✅ | Retried `POST /api/chat` with the same `Idempotency-Key` replays the first result — never double-runs (double-save / double-delete). `src/agent/limits.py`. |
| Graceful degradation | ✅ | Every side-channel is fail-open/soft: Redis, Langfuse, embeddings, pref/persona stores all degrade instead of failing the turn. |
| Timeouts & circuit breakers | 🟡 | BigQuery/Redis/PG have socket timeouts; LLM has retry+fallback. ⬜ add a per-turn wall-clock budget and a breaker around Gemini. |
| Concurrency safety | ✅ | Agent built once behind a double-checked lock; delete set frozen before confirmation (no TOCTOU). |

### Cost control
| Item | Status | Notes |
|---|---|---|
| Query byte cap | ✅ | Free dry-run + 2 GB scan cap before any billed query (`MAX_BYTES_SCANNED`). |
| Self-heal attempt cap | ✅ | `MAX_SQL_ATTEMPTS=3` bounds LLM calls per turn. |
| **Per-user rate limiting** | ✅ | Atomic Lua token bucket in Redis, enforced at the HTTP edge (`RATE_LIMIT_ENABLED`). |
| Per-user daily byte/token budgets | ⬜ | Same Redis pattern as the rate limiter, keyed daily — bound spend per user, not just request rate. |
| Model cost tracking | 🟡 | Langfuse captures per-call tokens/cost when on; ⬜ wire to a budget alarm. |

### Observability & ops
| Item | Status | Notes |
|---|---|---|
| Structured per-node traces | ✅ | Redis capped list (`agent:traces`, no local files); ships to a log sink in prod. |
| Full LLM trace trees | ✅ | Langfuse (optional), session = `thread_id`, tagged by user. |
| Health endpoint | ✅ | `/api/health` reports model, backends, and edge-control state. |
| Metrics + alarms | ⬜ | Emit + alert on: **PII-scrubber hits > 0** (page — layer 2 breached), self-heal depth/rate, fallback-model activation, validation-rejection rate, empty-result rate, p50/p95 latency and tokens/bytes per turn. Definitions in [requirements.md §7](requirements.md). |
| Readiness vs liveness | 🟡 | `/api/health` exists; ⬜ split a readiness probe that checks PG/Redis reachability. |

---

## P2 — data governance & delivery

| Item | Status | Notes |
|---|---|---|
| PII at rest | 🟡 | Prototype masks PII in-flight (3 layers). ⬜ prod adds BigQuery **column-level security** so PII is unreadable at the source, and a read-only service account. |
| Audit log | ⬜ | Append every turn (who, question, SQL, bytes, decision) to an immutable store — needed for a data product over customer records. |
| Data retention / deletion | ⬜ | TTLs on saved reports/traces; a delete path for GDPR/CCPA subject requests. |
| Golden-trio promotion pipeline | 🟡 | Candidate capture is implemented (`capture_candidate`); ⬜ the analyst-review → S3 → re-embed job (design in architecture.md) is not built. |
| IaC | ⬜ | Terraform/CDK for the whole stack; no click-ops. |
| CI/CD | 🟡 | `pytest` (58 tests) + `evals/` exist; ⬜ wire them as a deploy gate (block on eval-score regression) with blue/green. |
| Load & chaos testing | ⬜ | Establish throughput/latency SLOs; test Redis/PG failover behavior (the fail-open paths are coded but unproven under real partition). |

---

## Suggested sequencing

- **Phase 0 (security foundation):** auth/authz (P0-1), secrets + key rotation
  (P0-2), TLS/VPC (P0-3). Nothing else ships first.
- **Phase 1 (make it operable):** IaC + CI/CD gate, metrics/alarms (esp. the PII
  canary), per-user budgets, readiness probe. Rate limiting, idempotency, pooling,
  and durable state are already done.
- **Phase 2 (govern & harden):** column-level PII security, audit log, retention/
  deletion, the trio-promotion job, load/chaos testing.

## Already production-shaped (no rework needed)
Env-gated backends that map 1:1 to managed AWS (RDS · ElastiCache · DynamoDB · S3
· Qdrant Cloud); durable resumable checkpointer; fail-open side-channels;
connection pools; atomic Redis rate limiting + idempotency; the deterministic
safety gate (SQL AST + PII blocklist, 47 regression tests); dry-run cost guard.
The core is sound — the gaps above are the operational and security scaffolding
around it, not the agent itself.
