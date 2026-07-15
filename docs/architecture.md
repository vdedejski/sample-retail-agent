# Architecture

Two views throughout: the **prototype** (what actually runs in this repo) and the
**production HLD** (how the same design deploys for a real executive team). The
prototype is a faithful miniature — every box in the production diagram has a
working, env-swappable counterpart in the code, and the *same graph* is the body
of the production Lambda handler.

This document is organised as the two required deliverables:

- **Deliverable 1 — Architecture Diagram** (§1): building blocks, services, flow.
- **Deliverable 2 — Detailed technical explanation** (§2): service reasoning,
  data flow, error handling, setup + example run, and how each requirement is
  solved. §3 is the local mirror.

---

# 1. Architecture Diagram (Deliverable 1)

## 1.1 The agent graph — building blocks & flow (implemented)

The agent is a LangGraph `StateGraph`. Every turn enters an **intent gateway**;
analysis turns run a **self-healing SQL loop** with a deterministic safety gate;
destructive report operations pause on a **human-confirmation interrupt**.

```mermaid
flowchart TD
    U([User · CLI / Web console]) --> G[guardrail<br/>intent router · LLM]
    G -->|analysis| GS[generate_sql<br/>schema + golden trios + history]
    G -->|report_management| MR[resolve_reports<br/>parse command · freeze match set]
    G -->|preference| PREF[set_preference<br/>LLM-consolidate tone / format]
    G -->|pii_request · other| D[decline<br/>polite refusal + safe alternative]

    GS --> V[validate_sql<br/>sqlglot AST gate + PII blocklist<br/>+ BigQuery dry-run + 2GB cap]
    V -->|ok| X[execute_sql<br/>read-only BigQuery]
    V -->|error · attempts &lt; 3| GS
    X -->|ok| R[generate_report<br/>persona + user tone + format]
    X -->|error / empty · attempts &lt; 3| GS
    V -->|attempts exhausted| R
    X -->|attempts exhausted| R
    R --> S[scrub_output<br/>PII regex backstop<br/>+ auto-save report<br/>+ capture candidate trio]
    S --> OUT([Answer streamed to user])

    MR -->|delete scope resolved| I[confirm_delete<br/>interrupt · explicit yes/no<br/>deletes exactly the frozen ids]
    MR -->|list / no match| OUT
    I --> OUT
    D --> OUT
    PREF --> OUT

    subgraph DP [Data plane · production stack by default, on local Docker]
        VEC[(Qdrant<br/>golden-trio embeddings)]
        DDB[(DynamoDB<br/>saved reports · candidate trios)]
        RED[(Redis<br/>schema cache · traces · limits)]
        PG[(Postgres<br/>checkpointer · personas · user_prefs)]
    end

    G -.checkpoint load/save.-> PG
    GS -.retrieve top-2 trios.-> VEC
    R -.read persona + prefs.-> PG
    S -.save report + candidate.-> DDB
    S -.trace events.-> RED
```

## 1.2 Production HLD — AWS-native, locally runnable

The production target is **AWS-native**. The one deliberate non-AWS dependency is
the **LLM (Gemini)**, called as an ordinary external HTTPS API — the same model
the prototype validated. The whole data plane runs locally under Docker (§3) so
the identical code and wiring demo offline.

```mermaid
flowchart LR
    subgraph Client
        UI[Chat Web UI / Slack]
    end
    subgraph Edge [Edge & Identity]
        APIGW[API Gateway<br/>WebSocket API]
        COG[Cognito<br/>verified SSO identity]
    end
    subgraph Compute [Agent runtime]
        L[AWS Lambda<br/>LangGraph agent<br/>same graph as prototype<br/>stateless per invocation]
    end
    subgraph StatePlane [State & data plane]
        PG[(RDS/Aurora Postgres<br/>checkpointer + personas + user_prefs)]
        DDB[(DynamoDB<br/>saved reports · candidate trios)]
        S3[(S3<br/>golden bucket · report artifacts)]
        RED[(ElastiCache Redis<br/>cache · traces · rate-limit · idempotency)]
        VEC[(Qdrant<br/>trio embeddings · HNSW kNN)]
        SEC[Secrets Manager<br/>Gemini key · BQ service acct]
    end
    subgraph External [External APIs]
        GEM[Gemini<br/>SQL · report · embeddings]
        BQ[(BigQuery<br/>read-only · column-level PII security · byte cap)]
    end
    subgraph Learning [Learning loop · async]
        SQS[SQS<br/>candidate queue] --> REVIEW[Analyst review] --> ING[Ingestion Lambda<br/>validate · embed · index]
    end
    subgraph Obs [Observability & QA]
        LF[Langfuse<br/>prompts + trace trees]
        CW[CloudWatch<br/>metrics · logs · alarms]
        EVAL[Eval harness in CI<br/>golden-set deploy gate]
    end

    UI <-->|WSS| APIGW --> COG
    APIGW <-->|invoke + stream| L
    L <-->|checkpoint · persona · prefs| PG
    L <-->|reports · candidates| DDB
    L <-->|trios raw · artifacts| S3
    L <-->|cache · buckets · idempotency| RED
    L <-->|kNN retrieve| VEC
    L -->|dry-run + execute| BQ
    L <-->|generate · embed| GEM
    L -->|read secrets| SEC
    L -->|prompts + traces| LF
    L -->|successful run| SQS
    ING --> VEC
    L --> CW
    EVAL -.gates deploys.-> L
```

## 1.3 Building block → chosen service (at a glance)

| Building block | Prototype (local Docker) | Production (AWS) | Env seam |
|---|---|---|---|
| Orchestration | LangGraph `StateGraph` (in-proc) | same graph on **Lambda** | — |
| Client / stream | FastAPI ndjson · CLI | **API Gateway** WebSocket | `src/server/` |
| Identity | `--user` flag (stand-in) | **Cognito** SSO | (see §2.5 R2 caveat) |
| Graph + message state | `postgres:17` | **RDS/Aurora** (`PostgresSaver`) | `CHECKPOINT_BACKEND` |
| Persona + user prefs | `postgres:17` | **RDS/Aurora** | `PERSONA_/PREFS_BACKEND` |
| Saved reports + candidates | dynamodb-local | **DynamoDB** | `REPORTS_/CANDIDATES_BACKEND` |
| Golden-trio vectors | Qdrant | **Qdrant Cloud / ECS** | `VECTOR_BACKEND` |
| Golden-trio raw JSON | MinIO | **S3** | `STORAGE_BACKEND` |
| Cache · traces · limits | `redis:7` | **ElastiCache** | `SCHEMA_CACHE_/TRACE_BACKEND` |
| System prompts | Langfuse (or bundled files) | **Langfuse Prompt Mgmt** | `PROMPTS_BACKEND` |
| LLM | Gemini (HTTPS) | Gemini (HTTPS) | `resilient_llm()` |
| Warehouse | BigQuery (HTTPS) | BigQuery (HTTPS) | `bg_client.py` |
| Secrets | `.env` | **Secrets Manager** | — |
| Async learning | in-line capture → DynamoDB | **SQS → Lambda → Step Functions** | `capture_candidate` |

---

# 2. Detailed technical explanation (Deliverable 2)

## 2.1 Reasoning for the chosen frameworks, LLM, and cloud services

**Framework — LangGraph (not Bedrock Agents, not a plain chain).** Every hard
guarantee in the brief needs *node-level control flow*, not prompt-level
suggestion: a deterministic **≤3-attempt** self-heal cap (a routing function), a
**PII AST gate as a hard node** SQL can't pass, and a **resolve→confirm split**
that freezes the delete set before the human sees it. A managed loop (Bedrock
Agents) would turn these into best-effort prompt behavior and isn't locally
emulable. LangGraph gives an explicit state machine + a checkpointer that makes
the confirmation interrupt durable. (Bedrock as a *model provider* would drop
into `resilient_llm()` in ~15 lines if ever wanted.)

**LLM — Gemini (`gemini-3.1-flash-lite` + fallbacks + `gemini-embedding-001`).**
Preferred by the brief; flash-lite is cheap and fast enough for SQL/report/intent
work at `temperature=0` (deterministic classification). Reality forced the
fallback chain — free-tier quotas differ per model — so `resilient_llm()` wraps
`with_retry(2).with_fallbacks([...])`. `gemini-embedding-001` gives 3072-dim
vectors for trio retrieval. The interface is LangChain, so OpenRouter/Ollama/
Bedrock are drop-in.

**Warehouse — BigQuery** (given). Queried **read-only** with a free **dry-run**
before every billed query, a **2 GB scan cap**, and — in production — a read-only
service account + **column-level security on PII** so masking is an
infrastructure guarantee, not model behavior.

**Relational state — RDS/Aurora Postgres.** The LangGraph checkpointer *is* the
conversation/message store (each thread's history + any pending confirmation,
persisted transactionally), so a **stateless** Lambda resumes a paused delete
across invocations. The small relational config — `personas` and `user_prefs` —
lives in the *same* Postgres rather than a second DB. Chosen over a DynamoDB
checkpointer because no production-ready one exists (the community package is
broken — see build-notes), and the official `PostgresSaver` is battle-tested.

**Document store — DynamoDB.** Saved reports and learning-loop candidates are
document/append patterns. Ownership is **structural**: partition key = `user`,
so a query can only ever return the caller's own reports (not enforced by the
LLM). Scale-to-zero, per-request billing.

**Object store — S3 (MinIO locally).** The golden bucket (versioned raw trio
JSON — the system of record) and, in production, generated artifacts fetched by
**presigned URL** (never proxied through the agent). Same boto3 calls, only the
endpoint differs.

**Vector store — Qdrant (not pgvector).** Trio-question embeddings for kNN.
`gemini-embedding-001` is **3072 dims**; RDS pgvector's index caps at 2000, so
pgvector was ruled out. Qdrant does native HNSW at full dimensionality with a web
UI, and deploys on Qdrant Cloud / ECS unchanged.

**Cache & control — ElastiCache Redis.** One hot-path store for four jobs:
BigQuery **schema-summary cache** (24 h TTL), the **structured trace log** (a
capped `agent:traces` list — no local files), per-user **token-bucket rate
limiting** (atomic Lua), and **idempotency** keys. All fail-open.

**Prompts & tracing — Langfuse.** System prompts live in Langfuse **Prompt
Management** (versioned, labelled, non-dev-editable, each version linked to the
traces that used it), with a bundled-file fallback. Trace trees capture every
Gemini call's prompt/completion/tokens/latency, grouped by conversation.

**Edge — API Gateway (WebSocket) + Cognito + Lambda.** WebSocket carries the
per-node event stream out and the yes/cancel back; each inbound message is one
stateless Lambda invocation that resumes from Postgres. Cognito supplies the
**verified** identity that must drive ownership (see the R2 caveat in §2.5).

## 2.2 Data flow between components

**One analysis turn, end to end** (*"What was our total revenue in June?"*):

1. **Client → agent.** The web console POSTs `{user, message}`; the server opens
   an ndjson stream (WebSocket in prod). `guardrail` loads the thread's
   checkpoint from **Postgres** and classifies intent = `analysis`.
2. **Retrieve.** `generate_sql` embeds the question (**Gemini**), does a kNN
   query against **Qdrant** (`golden_trios`), and injects the top-2 trios — their
   SQL *and analyst notes* — into the prompt. The trio teaches the house
   convention (`status IN ('Complete','Shipped')`).
3. **Validate.** `validate_sql` runs the **sqlglot AST gate** (single statement,
   SELECT-only, no `*`/whole-row, PII columns blocked from projections) then a
   free **BigQuery dry-run** + 2 GB cap. Malformed SQL never spends quota; any
   failure routes back to `generate_sql` with the error text (≤3 attempts).
4. **Execute.** `execute_sql` runs the read-only query on **BigQuery**; the
   DataFrame preview goes into state.
5. **Report.** `generate_report` composes the answer with **Gemini**, layering
   the prompt: org **persona** → this user's **tone** → **formatting** (all read
   from **Postgres** every turn).
6. **Scrub & persist.** `scrub_output` regex-redacts any residual PII (a canary
   metric), **auto-saves** the report to **DynamoDB** (owner = user), and
   **captures a candidate trio** for the learning loop. Each node also writes a
   trace event to **Redis**.
7. **Stream out.** Node events streamed live; the final event carries the report
   + `saved_report_id`.

**Component communication (production):** Client ↔ API Gateway over WSS (node
events out, yes/cancel in); API Gateway ↔ Lambda one invoke per message, Lambda
streams back via the management API; Lambda ↔ Postgres `get_state`/`put` each
turn (this is what makes the interrupt durable); Lambda ↔ Redis sub-ms cache/
limit/idempotency; Lambda → BigQuery/Gemini outbound HTTPS (creds from Secrets
Manager, cached warm); a successful turn fires `SendMessage` to **SQS**
off the response path.

**Data lifecycle — where every datum lives:**

| Datum | Store | Key / format | Retention | PII posture |
|---|---|---|---|---|
| Conversation + pending confirm | Postgres | rows per `thread_id` (checkpointer) | prune ~30 d idle | scrubbed before persist |
| Saved reports | DynamoDB | `pk=user, sk=id` | soft-delete 30 d | already-scrubbed text |
| Learning candidates | DynamoDB (prod: SQS) | item per candidate | until reviewed | none (Q + SQL) |
| Persona / user prefs | Postgres | `personas` / `user_prefs` rows | indefinite | none |
| Golden trios (raw) | S3 | `golden_bucket/<id>.json`, versioned | indefinite | analyst-authored |
| Trio embeddings | Qdrant | 3072-d vector + payload | re-embeddable from S3 | none |
| Structured traces | Redis (prod: + CloudWatch) | capped `agent:traces` list | bounded (TRACE_MAX) | SQL/metadata only, no rows |
| Secrets | Secrets Manager (`.env` local) | Gemini key, BQ SA | rotated | — |

**Raw customer PII (emails, phones, addresses, coordinates) is never stored by
the agent at all** — the AST gate blocks it from result sets, so nothing
downstream (DynamoDB, S3, Redis, Langfuse) ever receives it.

## 2.3 Error handling & fallback strategies

Two principles: **self-heal before giving up**, and **every side-channel fails
open/soft** so a dependency blip never takes the turn down.

| Failure | Handling |
|---|---|
| SQL syntax / unknown column | Free BigQuery **dry-run** catches it pre-billing; error fed back to the generator (≤3 attempts), then an honest "couldn't complete" report. |
| Empty result | One **intent-preserving** retry (value-encoding fix or a diagnostic query only — never a different period/entity/metric), then an honest "no data exists" answer distinguished from a failure. |
| Gemini 429 / 503 | `with_retry(2)` backoff → next model in the `resilient_llm()` fallback chain (proven necessary: free-tier flash ≈ 20 req/day). |
| Embedding API down | Trio retrieval degrades to **keyword (Jaccard) overlap** instead of failing. |
| BigQuery reject / outage | Reject → self-heal loop; outage → circuit-breaker, agent explains rather than crashing. |
| Redis down | Rate-limit + idempotency **fail open** (request allowed); schema cache falls to a live BigQuery fetch; traces are dropped (best-effort) — never a local file, never a failed turn. |
| DynamoDB throttle / blip | boto3 retries + on-demand capacity; a save failure is best-effort and **never drops the already-generated answer**. |
| Postgres/RDS failover | Self-healing `psycopg_pool` transparently replaces dropped connections; checkpointer writes are idempotent by thread version. |
| Langfuse unreachable | Tracing is a no-op; prompts fall back to the bundled `*.md` — the agent runs unchanged. |
| Runaway cost | Dry-run **byte cap** per query; attempt cap bounds LLM spend; (prod) per-user daily byte/token budgets in Redis. |
| Duplicate request | Redis **idempotency** key per `Idempotency-Key` → the retry replays the first result, no double-run. |

*(Honest note — see docs/production-readiness.md: some fail-soft paths are silent
today; surfacing a "degraded" marker to the user is a tracked P1.)*

## 2.4 Setup instructions & example run

Full detail is in **[RUN_GUIDE.md](RUN_GUIDE.md)**; the essentials:

```bash
# 1. Deps + BigQuery auth
python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
gcloud auth application-default login
gcloud auth application-default set-quota-project <your-project>

# 2. Config — set the two required vars
cp .env.example .env          # GOOGLE_API_KEY + GOOGLE_CLOUD_PROJECT

# 3. Bring up the production stack (default even locally) and seed it
docker compose --profile aws up -d      # Postgres · DynamoDB · S3 · Qdrant · Redis
python scripts/seed_backends.py         # persona/prefs → Postgres, trios → Qdrant + S3

# 4. Run
python cli.py --user manager_a          # terminal
uvicorn src.server:app --port 8000      # web console → http://localhost:8000
```

The app uses the databases by default and **never writes state to local files**;
`data/` holds only the two committed seed sources. (An escape-hatch set of
`file`/`json`/`memory` backends exists for no-Docker runs — see RUN_GUIDE.)

**Example run** — `python cli.py -q "What was our total revenue in June?" --user manager_a`:

```
→ Intent: analysis
→ SQL (trio-guided):  SELECT ROUND(SUM(oi.sale_price),2) … WHERE o.status IN ('Complete','Shipped') AND …
→ Validation passed (AST + dry-run, 0 bytes billed)
→ Query returned 1 row
→ Report saved to your library as r-68355c66
Agent: ### June 2026 Revenue …  Total realized revenue: $294,446.30  (vs ~$530K naive gross)
```

The trio flipped the model onto realized revenue (~46% overstatement avoided);
the report saved to DynamoDB, traces to Redis — no local files written.

## 2.5 How each requirement is solved

Concise map; full point-by-point detail (with verification) is in
**[details-covered.md](details-covered.md)**.

1. **Hybrid Intelligence (Golden Bucket).** Trios (Question → SQL → *analyst
   notes*) in S3, embedded into **Qdrant**. At query time the question is
   embedded and the **top-2** trios are injected into the SQL prompt — the
   *reasoning*, not just SQL — so the model applies the house convention. Updated
   over time by the learning loop (see R4-System). *Files:* `golden.py`, `schema.py`.
2. **Safety & PII Masking.** Three layers: (1) intent **guardrail** declines
   explicit PII/jailbreak asks; (2) the **sqlglot AST gate** — the real guarantee
   — blocks PII columns and whole-row tricks (`TO_JSON_STRING`, `STRUCT(t.*)`,
   `ARRAY_AGG`) from ever being *selected*, allowing them only inside
   `COUNT`/`WHERE`/`JOIN`; (3) an **output scrubber** backstop with a canary
   metric. *Prod:* BigQuery column-level security. *File:* `safety.py`.
   *Caveat:* `user_id` is trust-based today — production must derive it from a
   verified Cognito claim (the #1 item in production-readiness.md).
3. **High-Stakes Oversight (destructive ops).** Delete requests are parsed by
   `resolve_reports`, which **freezes the exact matched ids in state**, then
   `confirm_delete` pauses on LangGraph `interrupt()` and deletes exactly those
   ids on a literal "yes" — no TOCTOU, one confirmation, own reports only
   (structural via the DynamoDB key). Survives a restart (Postgres checkpointer).
4. **Continuous Improvement.**
   - **User level:** per-user **tone** (a replaceable value) + **formatting**
     (one **LLM-consolidated** string — a new request is merged in, contradictions
     resolved latest-wins) in Postgres `user_prefs`, layered into every report.
   - **System level — learning from past interactions:** every successful turn
     `capture_candidate`s the `{question, sql}` as `pending_review` in
     **DynamoDB** → an analyst reviews and writes the notes → promotes good ones
     into the golden bucket (**S3**) → `seed_backends.py` re-embeds into
     **Qdrant**. So the retrieval corpus **grows from the agent's own best past
     answers**; the next similar question retrieves the newly-learned trio.
     (Human-in-the-loop by design — unvetted SQL must never auto-enter the
     trusted corpus.)
5. **Resilience.** The self-heal loop + fail-open/soft strategy in §2.3.
6. **Quality Assurance.** `tests/test_safety.py` (47 cases) regression-locks the
   security validator + scrubber; `evals/run_evals.py` scores end-to-end runs by
   **numeric agreement** with reference SQL (±5%) **+ an LLM-as-judge** on report
   faithfulness to intent; `tests/test_limits.py` covers the edge controls. In
   prod the eval score **gates deploys** in CI.
7. **Observability.** Structured per-node traces in **Redis** (`agent:traces`,
   one `turn_id` filter reconstructs a turn) + **Langfuse** trace trees (every
   prompt/completion, tokens, latency — the message correspondence). Metrics to
   alert on: PII-canary > 0 (page), self-heal depth, fallback rate, empty/give-up
   rate, latency/token/byte percentiles.
8. **Agility (Persona Management).** The report **persona** lives in Postgres
   (`PERSONA_BACKEND=postgres`), read every turn — a non-dev edits the tone via
   an admin UI / one `UPDATE`, no redeploy. System **prompts** live in **Langfuse
   Prompt Management** (versioned, UI-editable) and hot-reload within a 30 s TTL.

---

# 3. Local mirror — the same AWS design, offline

`docker compose --profile aws up` stands up the whole data plane locally with
**zero cloud account**, using the identical client calls (only the endpoint URL
differs). Each production service maps 1:1:

| Production (AWS) | Local (this repo) | Notes |
|---|---|---|
| RDS/Aurora Postgres | **`postgres:17`** | `PostgresSaver` checkpointer + `personas` + `user_prefs`; interrupt survives restart (verified) |
| DynamoDB | **`amazon/dynamodb-local`** (+ `dynamodb-admin` :8001) | `saved_reports` (pk=user, sk=id) + `candidate_trios`, created by `aws-init` |
| S3 | **MinIO** (:9002 · console :9003) | golden bucket (raw trios); loaded by `seed_backends.py` |
| Qdrant Cloud / ECS | **`qdrant/qdrant`** (:6333) | native HNSW @ 3072 dims + web UI; identical client code |
| ElastiCache Redis | **`redis:7`** (:6379) | schema cache · `agent:traces` · token-bucket rate-limit · idempotency (`src/agent/limits.py`) |
| Lambda + API Gateway | uvicorn / CLI | that code *is* the handler body — packaging is a deploy concern, not a code change |
| Langfuse (Cloud) | **self-hosted** (in the `aws` profile, :3000) | prompts + trace trees; container traces via `langfuse-web:3000` |
| Secrets Manager | `.env` | Gemini key locally |

> We deliberately use MinIO + dynamodb-local, **not LocalStack** — recent
> LocalStack images gate even S3/DynamoDB behind a license token, which would
> break the demo on a fresh machine.

The seams are **env-gated** (`*_BACKEND`). The **production stack is the default**
— the app persists to Postgres/DynamoDB/S3/Qdrant/Redis even locally and writes
no runtime state to disk. Setting the `file`/`json`/`memory` backends is an
explicit no-Docker escape hatch. Blanking the `*_ENDPOINT_URL` vars points the
same code at managed AWS. Nothing in the graph logic changes — only the seam.
