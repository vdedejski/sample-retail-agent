# Retail Data Analysis Chat Agent

An internal data agent for a retail company's non-technical executives: ask
questions about sales, customers, and products in plain language and get
analyst-grade reports backed by live BigQuery data — with expert "golden trio"
knowledge, self-healing SQL, layered PII protection, and confirmation-gated
destructive operations.

Built with **LangGraph + Gemini + BigQuery** (`bigquery-public-data.thelook_ecommerce`).
Production target is **AWS-native** (Lambda · RDS · DynamoDB · S3 · ElastiCache),
and the whole data plane **runs locally** with no cloud account. Every store is
env-gated: the agent runs with zero infra by default, or you flip on real
backends with the same code path.

## Documentation

| Doc | What's in it |
|---|---|
| **[RUN_GUIDE.md](docs/RUN_GUIDE.md)** | **How to install, run, test, and demo — start here.** |
| [docs/architecture.md](docs/architecture.md) | Prototype graph + AWS-native production HLD, component communication, data lifecycle |
| [docs/requirements.md](docs/requirements.md) | How each of the 8 requirements is solved |
| [docs/details-covered.md](docs/details-covered.md) | Point-by-point assignment coverage |
| [docs/build-notes.md](docs/build-notes.md) | Findings & gotchas from the build (the honest log) |
| [docs/production-readiness.md](docs/production-readiness.md) | The road to production — honest gap list, prioritized (auth, secrets, ops) |
| [docs/presentation.html](docs/presentation.html) | Technical briefing deck — open in a browser |

## What it does

Beyond the mandatory core (natural language → SQL → self-heal → report), it
implements **all five** optional requirements:

| Requirement | How |
|---|---|
| Safety & PII masking | 3 layers: intent guardrail, SQL AST blocklist, output scrubber (red-team-verified) |
| High-stakes oversight | Saved-reports library, `interrupt()` confirmation, ownership enforced in the store |
| Resilience | Dry-run validation, ≤3-attempt repair loop, model fallback chain |
| Quality assurance | Golden-set eval harness + LLM-as-judge, plus 47 safety unit tests |
| Observability | Per-node JSONL traces + live progress, optional Langfuse trace trees |

Plus golden-trio hybrid intelligence, conversational per-user preferences, a
runtime-editable persona, and a candidate-trio learning loop.

## Data stores

The **production stack is the default — even locally**. No application state is
ever written to local files: it lives in the databases below. Locally they run
under `docker compose --profile aws up` (license-free stand-ins); the same code
targets the managed AWS service (just blank the `*_ENDPOINT_URL` vars). The
`file`/`json`/`memory` backends still exist as an explicit escape hatch, but are
never the default.

| Data | Default backend (local Docker → AWS) | Toggle |
|---|---|---|
| Conversation + interrupt state (checkpointer) | Postgres → RDS/Aurora | `CHECKPOINT_BACKEND` |
| Report persona + user preferences | Postgres → RDS/Aurora | `PERSONA_BACKEND` · `PREFS_BACKEND` |
| Saved reports + learning-loop candidates | DynamoDB (dynamodb-local) → DynamoDB | `REPORTS_BACKEND` · `CANDIDATES_BACKEND` |
| Golden trios (versioned JSON) | S3 (MinIO) → S3 | `STORAGE_BACKEND` |
| Trio embeddings (vector search) | Qdrant → Qdrant Cloud/ECS | `VECTOR_BACKEND` |
| BigQuery schema cache + structured traces | Redis → ElastiCache | `SCHEMA_CACHE_BACKEND` · `TRACE_BACKEND` |
| System prompts (read-only code) | bundled files → Langfuse | `PROMPTS_BACKEND` |

## Quickstart

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
gcloud auth application-default login && gcloud auth application-default set-quota-project <project>
cp .env.example .env                     # set GOOGLE_API_KEY + GOOGLE_CLOUD_PROJECT
docker compose --profile aws up -d       # the data plane (Postgres/DynamoDB/S3/Qdrant/Redis)
python scripts/seed_backends.py          # load persona/prefs/trios into the databases
python cli.py --user manager_a
```

Full instructions, the config reference, the AWS-deploy override, and
troubleshooting are in **[RUN_GUIDE.md](docs/RUN_GUIDE.md)**.

## Project layout

```
cli.py                      CLI chat (streaming, confirmations, tracing hook)
bg_client.py                Provided BigQuery client
static/dashboard.html       Web console UI (self-contained)
src/server/                 FastAPI web console + JSON API (same graph)
  app.py                    application factory + lifespan (uvicorn src.server:app)
  routes.py                 HTTP endpoints (chat/resume/reports/traces/health)
  runtime.py                agent lifecycle + ndjson turn streaming
  models.py                 request shapes (Pydantic)
src/agent/
  graph.py                  LangGraph assembly + resilient models + checkpointer
  nodes.py                  guardrail · SQL gen/validate/execute · report · scrub · reports · preference
  safety.py                 SQL AST checks, PII blocklist, output scrubber
  golden.py                 golden-trio retrieval (memory | Qdrant) + candidate capture
  storage.py                object store — local filesystem or S3/MinIO
  reports_store.py          saved-reports dispatcher (json | dynamodb)
  reports_dynamo.py         DynamoDB reports backend
  persona_store.py          org-wide report persona (file | postgres)
  prefs_store.py            per-user tone + formatting prefs (file | postgres)
  pg.py                     Postgres connection pool + app tables
  aws.py                    boto3 client factory (timeouts, thread-safe)
  observability.py          optional Langfuse callback (env-gated)
  tracing.py                structured per-node JSONL traces
  schema.py · state.py · config.py
  prompts/*.md              all prompts as editable files (or → Langfuse)
golden_bucket/*.json        expert trios (Question → SQL → Analyst Notes)
data/persona.md             org-wide report persona — edit anytime, no redeploy
data/user_prefs.json        per-user tone + formatting prefs (seed + runtime)
tests/test_safety.py        47 safety regression tests
evals/                      golden-set eval harness
scripts/                    aws-init.sh · seed_backends.py (bootstrap: persona/prefs→PG, trios→Qdrant/S3, prompts→Langfuse)
docs/                       RUN_GUIDE · architecture · requirements · coverage · build notes · deck · details (brief)
docker/Dockerfile           app image
docker-compose.yml          app + `aws` profile (S3·DynamoDB·Qdrant·Redis·Postgres + Langfuse)
```

## Notes

- The `--user` flag stands in for SSO identity (report ownership + preferences);
  production identity comes from **Cognito** — see the HLD.
- Model and fallbacks are set in `.env`; free-tier Gemini quotas vary sharply by
  model (details in build-notes).
- Every backend is env-gated (see the Data stores table). With them off, all
  state lives under `data/` as files/JSON; with them on, nothing config/state
  touches local disk. Seed the cloud config once: `python scripts/seed_backends.py`.
- The golden bucket, persona, and prompts are versioned content (source of truth);
  `data/` runtime artifacts are gitignored.
```
