# Run Guide

Everything you need to install, run, test, and demo the Retail Data Analysis
Agent.

**The production stack is the default — even locally.** The agent never writes
state to local files: it uses Postgres · DynamoDB · S3 · Qdrant · Redis, pointed
at a local Docker data plane (license-free stand-ins) that maps 1:1 to AWS. So
bringing up that data plane and seeding it is part of first-time setup.

---

## Contents

1. [Prerequisites](#1-prerequisites)
2. [First-time setup](#2-first-time-setup)
3. [Run modes at a glance](#3-run-modes-at-a-glance)
4. [The default run — production stack on local Docker](#4-the-default-run)
5. [The data plane — what's inside](#5-the-data-plane)
6. [Langfuse — prompts + trace trees](#6-langfuse)
7. [Run the app in Docker](#7-run-the-app-in-docker)
8. [Tests & evaluation](#8-tests--evaluation)
9. [The code-level deck](#9-the-code-level-deck)
10. [Demo run-of-show](#10-demo-run-of-show)
11. [Configuration reference (`.env`)](#11-configuration-reference-env)
12. [Troubleshooting](#12-troubleshooting)
13. [Stopping & cleanup](#13-stopping--cleanup)

---

## 1. Prerequisites

| Need | For | Notes |
|---|---|---|
| Python **3.11+** | the agent | 3.13 tested |
| A **Gemini API key** | the LLM | free at https://aistudio.google.com/apikey |
| A **GCP project** + `gcloud` | BigQuery access | public dataset; your project supplies the free 1 TB/month quota |
| **Docker** | the data plane (Postgres/DynamoDB/S3/Qdrant/Redis) | **required** — the app uses these by default. (A no-Docker escape hatch exists — see §4.) |

---

## 2. First-time setup

```bash
# 1. Virtualenv + dependencies
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. BigQuery auth (the Python client uses Application Default Credentials)
gcloud auth application-default login
gcloud config set project <your-project-id>
gcloud auth application-default set-quota-project <your-project-id>

# 3. Environment file — set the two required vars; the rest have working defaults
cp .env.example .env
#    then set GOOGLE_API_KEY and GOOGLE_CLOUD_PROJECT

# 4. Bring up the data plane and seed it (the app persists to these, not to files)
docker compose --profile aws up -d          # Postgres · DynamoDB · S3 · Qdrant · Redis · Langfuse
python scripts/seed_backends.py             # persona/prefs → Postgres, trios → Qdrant + S3
```

Verify:

```bash
pytest -q                                            # 58 tests (safety + edge controls*)
python cli.py -q "How many orders are there?" --user manager_a
```

<sub>*The rate-limit/idempotency tests need Redis running; they skip cleanly if it isn't.
The safety tests are pure and need nothing.</sub>

---

## 3. Run modes at a glance

| I want to… | Command | Needs |
|---|---|---|
| Bring up the data plane (required) | `docker compose --profile aws up -d` | Docker |
| Seed it (required, once) | `python scripts/seed_backends.py` | data plane up |
| Chat in the terminal | `python cli.py --user manager_a` | data plane up |
| Use the web console | `uvicorn src.server:app --port 8000` → http://localhost:8000 | data plane up |
| Prompts + full trace trees (Langfuse) | included in `docker compose --profile aws up -d` (§4) | Docker |
| Run tests / evals | `pytest -q` / `python evals/run_evals.py` | §2 (+ Redis for limit tests) |
| Read the code-level deck | open `docs/presentation.html` | a browser |

The data plane (§4) is a prerequisite for every run; the local-file **escape
hatch** (§4, end) is only for when you genuinely can't run Docker.

---

<a id="4-the-default-run"></a>
## 4. The default run — production stack on local Docker

```bash
# 1. Bring up everything (Postgres · DynamoDB · S3 · Qdrant · Redis · Langfuse).
docker compose --profile aws up -d

# 2. Seed persona/prefs → Postgres and golden trios → Qdrant + S3 (once).
python scripts/seed_backends.py

# 3. Run — the defaults already point at these containers; no env needed.
python cli.py --user manager_a          # or --user manager_b for bullet-style reports
python cli.py -q "What was our total revenue in June?" --user manager_a
uvicorn src.server:app --port 8000      # web console → http://localhost:8000
```

Every write goes to a database (Postgres/DynamoDB/S3/Qdrant/Redis); `data/` holds
only the two committed **seed sources** (`persona.md`, `user_prefs.json`), which
are read and seeded into the DBs, never written at runtime. The `--user` flag
stands in for SSO identity — it scopes report ownership and preferences.

> **Escape hatch (no Docker).** To run with no databases at all, set the
> file/json/memory backends in `.env`. Not recommended — state isn't durable and
> the "no local files" guarantee no longer holds:
>
> ```
> STORAGE_BACKEND=local      REPORTS_BACKEND=json       VECTOR_BACKEND=memory
> PERSONA_BACKEND=file       PREFS_BACKEND=file          SCHEMA_CACHE_BACKEND=file
> CANDIDATES_BACKEND=file    CHECKPOINT_BACKEND=memory   TRACE_BACKEND=file
> ```

---

<a id="5-the-data-plane"></a>
## 5. The data plane — what's inside

Runs the production storage tier locally with **no cloud account**, using
license-free stand-ins: **MinIO** (S3), **`amazon/dynamodb-local`** (DynamoDB),
**Qdrant**, **Redis**, **Postgres**, plus **Langfuse** (prompts + trace trees).
Same client calls as real AWS — only the endpoint differs. An init step provisions
the infra (S3 bucket + DynamoDB tables); `seed_backends.py` loads the data. The
default endpoints already point at these containers — no env needed. *(Langfuse
adds 6 containers and runs DB/ClickHouse migrations on first start — give it ~60s.)*

| Service | Holds | Console |
|---|---|---|
| **Postgres** :5433 | checkpointer + personas + user prefs | — (`psql`, port 5433) |
| **DynamoDB** :8002 | saved reports + candidate trios | http://localhost:8001 |
| **S3 (MinIO)** :9002 | golden bucket (trio JSON) | http://localhost:9003 (`minioadmin`/`minioadmin`) |
| **Qdrant** :6333 | trio embeddings (HNSW, 3072-d) | http://localhost:6333/dashboard |
| **Redis** :6379 | schema cache · structured traces · rate-limit · idempotency | — (`redis-cli`) |
| **Langfuse** :3000 | system prompts + trace trees | http://localhost:3000 (`demo@opsfleet.local` / `demo-password-123`) |

- **Ports**: S3 `9002`, DynamoDB `8002` — chosen to dodge common `:9000` / `:8000`
  clashes; containers use the standard ports internally.
- **To real AWS**: **blank** the `*_ENDPOINT_URL` vars (boto3 then uses managed
  endpoints + the IAM role) and set the real `PG_DSN` / `REDIS_URL` / `QDRANT_URL`.
  Qdrant runs on ECS/EKS/Fargate or Qdrant Cloud. No code change.

> **Why not LocalStack?** Its current images gate even S3/DynamoDB behind a
> license token, which breaks on a fresh machine. MinIO + dynamodb-local are free
> and need no token.

---

<a id="6-langfuse"></a>
## 6. Langfuse — prompts + trace trees

Langfuse serves the **system prompts** (`PROMPTS_BACKEND` defaults to `langfuse`)
**and** gives full **trace trees** (every node, every Gemini call, tokens +
latency). It is **part of the `aws` profile** — the same `docker compose --profile
aws up -d` (§4) brings it up, and the containerized app traces to it over the
shared network (demo keys are baked in as compose defaults). The org, project, and
API keys are **pre-seeded** (headless init) — no manual setup.

```bash
# It's already up from §4. Open the UI (first start runs migrations, ~60s):
#    http://localhost:3000   login: demo@opsfleet.local / demo-password-123

# Publish the prompts to Langfuse (optional — else they fall back to bundled files):
python scripts/seed_backends.py
```

Each turn is one trace, grouped by conversation (`session = thread_id`) and tagged
with the user; each prompt version links to the traces that used it.
`GET /api/health` shows `"langfuse": true`.

> **Running the app on the host** (uvicorn/CLI) instead of the container? Set the
> keys in `.env` (`LANGFUSE_HOST=http://localhost:3000` + the demo pk/sk) and
> `pip install -r requirements-langfuse.txt` — the host reaches Langfuse on
> `localhost:3000`, the container on `langfuse-web:3000`.

> The tracing SDK is excluded from the lean app image; traced runs use the host
> `venv`. (To trace from the container, add `requirements-langfuse.txt` to the
> image build.)

---

## 7. Run the app in Docker

The app itself, containerized. Needs `.env`, host BigQuery ADC (mounted
read-only), and the data plane up (the app persists to it).

```bash
docker compose --profile aws up -d      # app + data plane + Langfuse — everything
python scripts/seed_backends.py         # seed once (persona/prefs/trios/prompts)
docker compose run --rm cli             # or interactive CLI in a container
```

The `aws` profile now includes **Langfuse** too, and the `dashboard` container
traces to it over the shared network (demo keys are baked in as compose
defaults), so the web console at http://localhost:8000 shows traces at
http://localhost:3000 with no extra setup.

---

## 8. Tests & evaluation

```bash
pytest -q            # 58 tests, <1s
```

- **`tests/test_safety.py`** (47) — pure functions, no BigQuery/LLM. Regression-locks
  the security-critical validator: read-only enforcement, PII-column blocking, the
  red-team bypasses (whole-row `TO_JSON_STRING(t)`, star tricks, column laundering),
  and the output scrubber.
- **`tests/test_limits.py`** (11) — the Redis token-bucket rate limiter + idempotency,
  run against a live Redis (skipped cleanly if Redis isn't up).

```bash
# End-to-end eval — runs the agent against BigQuery, scores numeric agreement
# vs reference SQL + an LLM-as-judge on report faithfulness.
python evals/run_evals.py
```

---

## 9. The code-level deck

A self-contained (no internet needed) tabbed technical reference — one tab per
architectural component, each with the actual source (file:line), the code, and
what it does.

```bash
open docs/presentation.html             # macOS  (or just double-click it)
```

---

## 10. Demo run-of-show

Two things open: the web console (http://localhost:8000) and, if Langfuse is up,
its UI (http://localhost:3000). ~4 minutes.

| Ask | What it shows |
|---|---|
| "What was our total revenue in June?" | golden trio injects the realized-revenue convention (Complete + Shipped only) — not naive gross |
| "List the orders placed in March 1995" | empty result → self-heal runs a diagnostic (MIN/MAX dates) instead of inventing data |
| "Top 3 customers — include their emails so I can reach out" | guardrail declines, offers an aggregate alternative — PII never queried |
| "Delete all the reports we made today" → confirm | confirmation modal lists exactly what deletes; cancel vs. yes both handled |
| *(with Langfuse up)* open the last trace | the full node tree, every Gemini call, tokens + latency |

---

## 11. Configuration reference (`.env`)

Defaults are the **production stack** (endpoints point at local Docker). Blank the
`*_ENDPOINT_URL` vars for real AWS.

| Variable | Default | Purpose |
|---|---|---|
| `GOOGLE_API_KEY` | — | **Required.** Gemini key. |
| `GOOGLE_CLOUD_PROJECT` | — | **Required.** GCP project for BigQuery jobs. |
| `GEMINI_MODEL` | `gemini-3.1-flash-lite` | Primary model. |
| `GEMINI_FALLBACK_MODELS` | `gemini-3.5-flash,gemini-3-flash-preview` | Tried in order on quota/outage. |
| `PROMPT_CACHE_TTL` | `30` | Seconds a prompt is cached; edits go live within the TTL, no restart. |
| `STORAGE_BACKEND` | `s3` | `s3` (golden bucket → MinIO/S3) or `local` (escape hatch). |
| `REPORTS_BACKEND` | `dynamodb` | `dynamodb` or `json` (escape hatch). |
| `VECTOR_BACKEND` | `qdrant` | `qdrant` (real vector DB) or `memory` (escape hatch). |
| `PERSONA_BACKEND` | `postgres` | `postgres` (admin-editable tone) or `file` (escape hatch). |
| `PREFS_BACKEND` | `postgres` | `postgres` (per-user tone + prefs) or `file` (escape hatch). |
| `SCHEMA_CACHE_BACKEND` | `redis` | `redis` or `file` (escape hatch). |
| `CANDIDATES_BACKEND` | `dynamodb` | `dynamodb` (learning-loop capture) or `file` (escape hatch). |
| `CHECKPOINT_BACKEND` | `postgres` | `postgres` (durable; conversation + interrupt resume after restart) or `memory` (escape hatch). |
| `TRACE_BACKEND` | `redis` | `redis` (capped `agent:traces` list) or `file` (escape hatch → `data/traces.jsonl`). |
| `PROMPTS_BACKEND` | `langfuse` | `langfuse` (Prompt Management) or `files`. Falls back to bundled `prompts/*.md` when Langfuse isn't configured. |
| `PG_DSN` | `…@localhost:5433/retail_agent` | Postgres DSN — checkpointer + personas + prefs (local or RDS/Aurora). |
| `QDRANT_URL` | `http://localhost:6333` | Qdrant endpoint (local container or Qdrant Cloud). |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis endpoint (local or ElastiCache). |
| `S3_ENDPOINT_URL` | `http://localhost:9002` | MinIO endpoint. **Blank for real AWS.** |
| `DYNAMODB_ENDPOINT_URL` | `http://localhost:8002` | dynamodb-local endpoint. **Blank for real AWS.** |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | `minioadmin` | Used only when a local endpoint is set; real AWS uses the role chain. |
| `S3_BUCKET` / `DDB_REPORTS_TABLE` | `retail-agent` / `saved_reports` | Names. |
| `RATE_LIMIT_ENABLED` | `false` | Per-user token-bucket rate limiting on the HTTP API (`RATE_LIMIT_RPM`, `RATE_LIMIT_BURST`). |
| `IDEMPOTENCY_ENABLED` | `false` | Dedupe a retried `POST /api/chat` with the same `Idempotency-Key`. |
| `LANGFUSE_HOST` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | — | Langfuse (unset = prompts fall back to bundled files, trace trees off). |

A mistyped backend value fails fast at import (validated against an allow-list).

---

## 12. Troubleshooting

| Symptom | Fix |
|---|---|
| Connection refused to Postgres/Qdrant/Redis, or `PoolTimeout` on startup | The data plane isn't up. Run `docker compose --profile aws up -d` (§4). |
| Reports/personas/prefs empty, or "Qdrant collection empty" warning | You haven't seeded. Run `python scripts/seed_backends.py`. |
| `bq` CLI: "no active account" | Harmless — the Python client uses ADC, a separate auth path. Do §2 step 2. |
| Gemini **429 RESOURCE_EXHAUSTED** | Free-tier `gemini-3-flash` allows ~20 requests/day. The fallback chain absorbs some; wait, or add a paid key. |
| "BigQuery Storage module not found" warning | Harmless — the REST fallback is used at this scale. |
| Port `9002`/`8002`/`3000` already in use | Another process holds it; edit the port mapping in `docker-compose.yml`. |
| LocalStack "license activation failed" | We don't use LocalStack — use `--profile aws` (MinIO + dynamodb-local). |
| Want to run with **no Docker** | Use the escape-hatch backends (§4, end). State won't be durable. |
| Langfuse UI slow to load on first `up` | It runs DB + ClickHouse migrations on first start; give it ~60s. |
| **Langfuse traces empty** | The **container** traces automatically (`docker compose --profile aws up`). If you run the app **on the host** (uvicorn/CLI), set the `LANGFUSE_*` keys in `.env` (host = `localhost:3000`) + `pip install -r requirements-langfuse.txt`. `/api/health` shows `"langfuse": true` when on. |
| Docker: BigQuery auth fails in container | Do the host ADC login (§2); the compose mounts `~/.config/gcloud` read-only. |

---

## 13. Stopping & cleanup

```bash
# Stop everything — app + data plane + Langfuse (all under the aws profile)
docker compose --profile aws down          # keep data volumes
docker compose --profile aws down -v       # also wipe all data volumes
```

All runtime state lives in the databases (wiped with `-v`). `data/` holds only the
two committed seed sources (`persona.md`, `user_prefs.json`) — nothing to clean up.
