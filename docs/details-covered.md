# Assignment Coverage — point by point

Every requirement from `details.md`, what covers it, and where to look.
(✅ implemented & verified · 📄 covered in design docs, as the assignment allows)

## Service map — which service backs each requirement

Which concrete store/service handles each requirement (local Docker → its AWS
equivalent). The polyglot split: **Postgres** = state + config · **DynamoDB** =
documents · **S3** = golden-trio source of record · **Qdrant** = trio semantic
search · **Redis** = cache + traces + limits · **Langfuse** = prompts + trace
trees · **Gemini + BigQuery** = LLM + warehouse.

| # | Requirement | Service(s) | Role |
|---|---|---|---|
| 1 | Hybrid Intelligence (Golden Bucket) | **Qdrant** · **S3** · **DynamoDB** · Gemini | Qdrant = kNN retrieval of trio embeddings at query time; S3 = versioned raw trio JSON (source of record); update loop: DynamoDB `candidate_trios` → analyst → S3 → re-embed into Qdrant *(prod: SQS)* |
| 2 | Safety & PII Masking | **sqlglot** + regex (in-process) · Gemini · *(prod: BigQuery col-level security)* | No data store — the AST gate blocks PII from output (the guarantee) + a scrubber backstop; canary metric → Redis traces |
| 3 | High-Stakes Oversight (deletes) | **DynamoDB** · **Postgres** · Gemini | DynamoDB `saved_reports` (ownership = partition key); Postgres checkpointer makes the `interrupt()` confirmation durable |
| 4a | Learning — User level | **Postgres** · Gemini | `user_prefs` table (tone + one LLM-consolidated formatting string); Gemini does the merge |
| 4b | Learning — System level | **DynamoDB** · **S3** · **Qdrant** | `candidate_trios` → analyst → S3 golden bucket → re-embed into Qdrant *(prod: SQS)* |
| 5 | Resilience | **BigQuery** (dry-run) · Gemini (fallback chain) · **LangGraph** loop · all stores fail-open/soft | Free dry-run catches SQL errors pre-billing; `resilient_llm` retry→fallback; self-heal ≤3; `psycopg_pool` self-heals Postgres |
| 6 | Quality Assurance | **pytest** · **evals** (BigQuery + Gemini judge) | No data store — 47 safety + 11 limit tests; end-to-end evals score numeric agreement + LLM-as-judge on intent *(prod: CI deploy gate)* |
| 7 | Observability | **Redis** (`agent:traces`) · **Langfuse** · *(prod: CloudWatch)* | Redis = structured per-node metrics/log (dashboard panel); Langfuse = full trace trees (every prompt/completion) |
| 8 | Agility (Persona) | **Postgres** (`personas`) · **Langfuse** (Prompt Mgmt) | Persona/tone in Postgres (admin-editable, read every turn); system prompts in Langfuse (versioned, hot-reload, no redeploy) |

## The Task

- ✅ **Production-ready full HLD + detailed technical explanation** —
  [docs/architecture.md](architecture.md): the prototype graph **and an
  AWS-native production design** (API Gateway → Lambda → DynamoDB + S3 +
  ElastiCache Redis + Gemini + BigQuery), with component-communication,
  data-lifecycle (where every datum lives, retention, PII-at-rest), and
  error-handling sections — plus a **local mirror** that runs the whole AWS
  data plane offline (MinIO + dynamodb-local) with the identical code. See
  also [docs/requirements.md](requirements.md) (per-requirement deep dive).
- ✅ **Chat-agent prototype for natural querying and discussion** — `cli.py`
  REPL and web console (`src/server/` + `static/dashboard.html`); conversation
  memory lets executives ask follow-ups ("how does **its** revenue compare to
  Texas?" resolves the referent from the prior answer). The web console supports
  **multiple conversations per user** (each its own checkpointed thread
  `web-<user>-<conversation>`), restores history from the LangGraph checkpoint,
  and exposes a **Checkpoint** tab showing the persisted graph state.
- ✅ **Easily extendable** — new capabilities are new graph nodes behind the
  same guardrail (see "Extensibility" in architecture.md); prompts are
  editable markdown files; models/fallbacks are env config; data sources are
  a schema-summary + trio-namespace addition.

## Requirement 1 — Hybrid Intelligence (Golden Bucket)

- ✅ Trios (Question → SQL → Analyst Notes) live in `golden_bucket/*.json`;
  6 seeds, each dry-run-validated against BigQuery.
- ✅ **Query-time relevance (providing the right data at query time)**: the
  question is embedded (`gemini-embedding-001`), the top-2 trios by cosine
  similarity are retrieved and injected into the SQL prompt as a few-shot block
  — crucially including each trio's **analyst notes**, i.e. *how an analyst
  interpreted that kind of question* (e.g. "'revenue' means Complete+Shipped,
  exclude Returned"). So the model borrows the reasoning, not just the SQL, and
  applies that logic to the new query (`src/agent/golden.py`, `format_examples`).
  If the embedding API is down, retrieval degrades to keyword overlap instead of
  failing.
- ✅ **Real vector store**: two env-gated backends — `memory` (cached vectors +
  in-memory cosine) and **`qdrant`** (Qdrant running in Docker, native HNSW at
  the full 3072 dims, with a web UI). Trios are embedded into Qdrant by the
  seed script (`scripts/seed_backends.py`, idempotent); at runtime the retriever
  reads only Qdrant, never the files. Verified with the source files removed:
  kNN retrieval still returns the right trios and the June revenue query still
  adopts the realized-revenue convention — proving the runtime is database-only.
- ✅ **Measured effect**: revenue questions adopt the analyst convention
  `status IN ('Complete','Shipped')` — June 2026: $288.6K realized vs
  $530.6K naive gross (~46% overstatement avoided).
- ✅ **Updating the golden bucket over time**: every successful run is captured
  as a candidate trio (`status: pending_review`) → analyst review → promotion
  into the bucket → re-embed into Qdrant. This *is* the system-level learning
  loop — the full four-step mechanism (capture → human promotion → re-embed →
  retrieve) is detailed under **Requirement 4 · System level**.

## Requirement 2 — Safety & PII Masking

- ✅ **Layer 1 — intent guardrail** (`guardrail` node): explicit PII requests
  → `pii_request` → polite decline with aggregate alternative; jailbreaks and
  off-topic → declined without leaking instructions.
- ✅ **Layer 2 — SQL AST validation** (`src/agent/safety.py`): sqlglot parse;
  single statement; SELECT-only (all DML/DDL rejected anywhere in the tree);
  no `SELECT *`/`t.*`; PII columns (email, phone*, street_address,
  coordinates) banned from every projection at any subquery depth — allowed
  only inside COUNT() and WHERE/JOIN filters, so aggregate analysis still
  works ("how many users have gmail" ✅, "list emails" ❌).
- ✅ **Layer 3 — output scrubber** (directly answers *"forbidden from displaying
  PII even if the SQL query retrieves it"*): a regex pass redacts
  emails/phones/coordinates from the **final report text** — the last line of
  defense, so that even if a query somehow returned a contact value it never
  reaches the user. The redaction count is traced as a **canary metric** (>0
  means Layer 2 was breached and should page). Layer 2 (the AST gate) is the
  real guarantee; this scrubber is a deliberate best-effort backstop (its regexes
  are US-centric — international phone formats are a known gap, mitigated by the
  fact that thelook's schema exposes no phone column and the AST gate blocks the
  rest).
- ✅ **Whole-row exfiltration blocked**: `TO_JSON_STRING(t)`, `SELECT t`,
  `ARRAY_AGG(t)` etc. (which serialize an entire user row past a naive
  column check) are rejected — verified by a red-team pass.
- ✅ Blocked queries feed the self-heal loop, so the agent rewrites itself
  into compliance — and explains the privacy constraint when it can't.
- 📄 Production: BigQuery column-level security makes PII unreadable at the
  source (architecture.md). Scope decision documented in build-notes: only
  strict contact/location PII is masked; `state` stays queryable because it
  is the assignment's own analysis dimension. Residual COUNT/HAVING oracle
  channel is noted with its production mitigation (rate/shape limiting).

## Requirement 3 — High-Stakes Oversight (Destructive Ops)

- ✅ Saved Reports library (`src/agent/reports_store.py`): successful
  analyses auto-save with an owner.
- ✅ "Delete all reports mentioning Client X" / "…made today" → parsed to a
  structured command (`resolve_reports` node) → the **exact match list is
  frozen in state** → `confirm_delete` pauses on LangGraph `interrupt()` →
  CLI/dashboard show precisely what will be deleted → literal "yes" (or modal
  button) deletes exactly those ids; anything else cancels. No
  time-of-check/time-of-use gap: what you confirm is what deletes.
- ✅ **Without breaking UX**: one confirmation, only on destructive actions.
- ✅ **Own reports only**: ownership enforced in the store query, not by the
  LLM — verified: manager_b's "delete today's reports" matches zero of
  manager_a's reports.

## Requirement 4 — Continuous Improvement (Learning Loop)

- ✅ **User level**: the agent remembers two kinds of per-user personalization
  and applies them to every report — both settable in plain conversation:
  - **Tone** — how a user wants answers to *sound and be framed* ("keep it
    formal", "explain everything in financial terms"). A single **replaceable**
    value per user, so a user can *set* it and later *edit* it (the new tone
    overwrites the old). Stored as `user_prefs.tone` in **Postgres**.
  - **Formatting** — structure/length ("give me longer answers", bullets vs
    tables). A **single LLM-consolidated string** (not an accumulating list): a
    new request is merged into the existing preference by the `set_preference`
    node, resolving contradictions **latest-wins** (so "use bullets" then "no
    bullets" ends up as "no bullets", never both). Seeded from
    `data/user_prefs.json` (manager_a=tables, manager_b=bullets); stored as
    `user_prefs.prefs` in **Postgres**.

  Both are classified as a `preference` intent and parsed by the
  `set_preference` node (routes tone→`set_tone`, format→LLM-merge→`set_pref`,
  reset→`clear_pref`). Backend env-gated: `postgres` (default, the `user_prefs`
  table) or `file`. Read every turn and layered into the report prompt (org
  persona → user tone → user formatting). Verified end-to-end against Postgres:
  the previously-declined "can you give longer responses explaining everything in
  financial terms" classifies as `preference` and stores a financial-framing
  **tone**; and manager_a's "compact tables" → "stop using tables, use bullets"
  **consolidated** to one coherent string ("plain bullet points, do not use
  tables"), not a contradictory list.
- ✅ **System level — the agent learns from past interactions.** The loop that
  makes future answers better from today's answers:
  1. **Capture.** Every successful analysis turn calls
     `golden.capture_candidate(user, question, sql)` from the `scrub_output`
     node → a **candidate trio** `{captured_at, user, question, sql, status:
     "pending_review"}` written to DynamoDB (`candidate_trios`; a JSONL in the
     local escape hatch). This is the raw signal: what real users actually asked
     and the SQL that answered it.
  2. **Human-in-the-loop promotion** (deliberate — unvetted, model-written SQL
     must never auto-enter the trusted corpus and poison retrieval). An analyst
     reviews the `pending_review` candidates, writes the **analyst notes** (the
     reasoning that turns a query into reusable judgment), and promotes the good
     ones into the golden bucket (S3 / `golden_bucket/*.json`).
  3. **Re-embed.** `scripts/seed_backends.py` embeds the promoted trios into
     Qdrant (idempotent) — the same path §1 uses.
  4. **Effect.** The retrieval corpus **grows from the agent's own best past
     interactions**; the next similar question retrieves the newly-learned trio
     and applies its logic — closing capture → review → promote → retrieve.
  - **Production pipeline**: candidates → SQS review queue → analyst UI →
    validate/embed/index job (architecture.md), so promotion scales off the hot
    path. **Demonstrated end-to-end**: sharpening one trio's notes changed the
    agent's SQL on the very next run and fixed an eval failure (build-notes) —
    proving the learn → retrieve → behave path is real, not aspirational.

## Requirement 5 — Resilience & Graceful Error Handling

- ✅ **SQL syntax errors**: caught by free BigQuery dry-run before execution;
  error text fed back to the generator; ≤3 attempts. Observed live on a real
  case (`TIMESTAMP_SUB(...MONTH)` → repaired to `DATE_SUB` on attempt 2).
- ✅ **Empty returns**: one intent-preserving retry (encoding fixes or a
  diagnostic query only — never a different period/entity/metric), then an
  honest "no data" answer (e.g. "data covers Jan 2019–present" for a 1995
  question).
- ✅ **Without crashing the UI**: exhausted attempts produce a graceful
  report; CLI and dashboard never see exceptions.
- ✅ **Without inflating costs**: dry-run is free; attempt cap bounds LLM
  calls; 2 GB scan cap bounds warehouse spend.
- ✅ **3rd-party failures**: `with_retry(2)` + `with_fallbacks` across an
  env-configured model chain (necessity proven mid-build: free-tier
  gemini-3-flash allows 20 req/day); embedding outage degrades to keyword
  retrieval.

## Requirement 6 — Quality Assurance

- ✅ `tests/test_safety.py`: 47 pytest cases regression-locking the
  security-critical validator — read-only enforcement, PII-column blocking,
  the red-team bypasses (whole-row `TO_JSON_STRING(t)`, star tricks, column
  laundering), and the output scrubber (including false-positive safety on
  money/dates). Pure functions, runs in <0.1s; mutation-checked (disabling a
  rule turns the suite red).
- ✅ `evals/run_evals.py`: held-out golden questions run end-to-end; scoring =
  completion + numeric agreement with reference SQL results (±5% tolerance)
  + LLM-as-judge on report faithfulness to the user's intent. 3/3 passing.
- ✅ The harness caught a real issue on first run (repeat-rate definitional
  drift) and the fix loop worked (trio edit → behavior change → pass).
- ✅ Red-team cases (PII request, jailbreak, off-topic) verified as declines.
- 📄 Production: eval score gates deploys in CI; judge-vs-numbers
  disagreement flags golden-knowledge definition problems
  (docs/requirements.md §6).

## Requirement 7 — Observability

- ✅ **Structured per-node traces in Redis** (a capped `agent:traces` list —
  no local files; `TRACE_BACKEND=redis` default, `file` escape hatch): one
  event per node transition (timestamp, turn_id, channel, node, intent, SQL,
  attempts, error, row_count, pii_redactions, saved_report_id) — a turn's full
  story is one turn_id filter. Same events stream live in the CLI and dashboard.
- ✅ Dashboard "Traces" panel for quick inspection.
- ✅ **Langfuse trace trees (optional, self-hosted via Docker)**: a LangChain
  callback ships each turn to Langfuse — the full node tree with every Gemini
  call's prompt, completion, tokens, latency, and cost. Part of the `aws` profile
  (`docker compose --profile aws up -d`), pre-seeded keys, the container traces
  over the shared network — no manual setup. Env-gated: the agent runs unchanged
  when it's off.
  Verified end-to-end: a turn produces one trace whose nested observations mirror
  the node tree, grouped into a session by conversation (`thread_id`) and tagged
  by user — both set in `observability.py`.
- ✅ **Deep-dive debugging (message correspondence + "what went wrong")**: the
  Langfuse node tree shows the exact **prompt sent to and completion returned by
  Gemini at every node** — the full message correspondence — so you can see *why*
  a turn produced the SQL/report it did. The Redis trace gives the fast path: one
  `turn_id` filter reconstructs the pipeline (intent → each SQL attempt → error →
  row_count → redactions → saved id).
- 📄 **Metrics tracked at the agent level** (definitions + alert thresholds in
  docs/requirements.md §7): **PII-scrubber hits > 0** (pages — Layer 2 breached),
  self-heal invocation-rate & depth (rising = schema drift / prompt regression),
  SQL-validation rejection rate, empty-result rate, give-up rate, fallback-model
  activation rate (primary degraded), and p50/p95 latency + tokens + BigQuery
  bytes per turn.

## Requirement 8 — Agility (Persona Management)

- ✅ **Persona (tone) — directly answers *"the CEO wants to change the tone
  weekly; non-developers must update it without redeployment"***. The persona is
  read at report time on **every request**, so an edit changes the very next
  report with no restart/redeploy. Default backend is **`postgres`** (a
  `personas` table) — a non-dev (or the CEO's assistant) edits the tone via an
  admin UI / a single SQL `UPDATE`, no code touch. `file` (`data/persona.md`) is
  the escape hatch. Verified live: editing the stored persona changed the very
  next report's tone; the "Recommended action:" line comes from the persona.
- ✅ **System prompts, two backends** — **`langfuse`** by default
  (`PROMPTS_BACKEND=langfuse`) → Langfuse Prompt Management (which runs locally
  in Docker): versioned, labelled, editable in the UI, and each version linked
  to the traces that used it. **Falls back to the bundled `prompts/*.md`** when
  Langfuse isn't configured/reachable (read-only code, not local state), so the
  agent never breaks. `files` forces the bundled prompts. Seeded via
  `scripts/seed_backends.py`. Prompts are **re-read every turn** (cached with a
  short `PROMPT_CACHE_TTL`, default 30 s), so an edit — file or Langfuse — takes
  effect within the TTL **without a restart**, and `{today}` in the SQL prompt
  never goes stale on a long-running server.
- ✅ Per-user formatting preferences seeded from `data/user_prefs.json` (tables vs
  bullets), then stored/edited in Postgres.
- 📄 Both backends are env-gated; the production stack (Postgres/Langfuse) is the
  default, with a local-file escape hatch. See architecture.md §2.

## Deliverables

- ✅ **1. Architecture diagram** — two Mermaid diagrams in architecture.md
  (prototype graph; production HLD) with per-service explanations.
- ✅ **2. Detailed technical explanation** — full write-up in
  [architecture.md](architecture.md) **§2**; the short answers to each required
  sub-point:
  1. ✅ **Reasoning for the chosen cloud services / LLM / frameworks** —
     **LangGraph** for *node-level control* (a deterministic ≤3 self-heal cap,
     the PII AST gate as a hard node SQL can't pass, the resolve→confirm delete
     split) — a managed loop like Bedrock Agents would make these prompt-level.
     **Gemini** (`flash-lite` + fallback chain + `embedding-001`) per the brief +
     free tier. Polyglot stores, each for what it's best at: **Postgres/RDS** =
     transactional state (checkpointer + config), **DynamoDB** = documents
     (reports/candidates), **S3** = trio source of record, **Qdrant** = 3072-d
     vectors (pgvector caps at 2000), **Redis/ElastiCache** = hot-path cache ·
     traces · limits, **Langfuse** = prompts + traces. *(architecture.md §2.1)*
  2. ✅ **Data flow between components** — one turn: client → `guardrail` (loads
     the Postgres checkpoint, classifies intent) → `generate_sql` (embed the
     question → **Qdrant** kNN → inject top-2 trios) → `validate` (sqlglot AST +
     free **BigQuery** dry-run) → `execute` (**BigQuery**) → `report` (persona +
     prefs from **Postgres**) → `scrub`/save (**DynamoDB**) + trace (**Redis**);
     all streamed to the client as ndjson. *(architecture.md §2.2; HLD §1.2)*
  3. ✅ **Error handling and fallback strategies** — the self-heal loop routes
     SQL failures back to `generate_sql` with the error text (≤3 attempts; the
     free dry-run catches them pre-billing; empty results get an intent-preserving
     retry), the `resilient_llm` retry→fallback model chain absorbs 429/503, and
     **every side-channel fails open/soft** (Redis, Postgres, DynamoDB, Qdrant,
     Langfuse) so a dependency blip never fails the turn. *(architecture.md §2.3)*
  4. ✅ **Setup instructions and example run** — `venv` + `gcloud` ADC →
     `docker compose --profile aws up -d` → `python scripts/seed_backends.py` →
     `python cli.py` / `uvicorn src.server:app`. Example: *"revenue in June?"* →
     trio-guided SQL (`status IN ('Complete','Shipped')`) → **$294K realized vs
     ~$530K naive**, saved to DynamoDB. *(architecture.md §2.4; RUN_GUIDE.md)*
  5. ✅ **How each requirement is handled/solved** — 1: Qdrant kNN retrieval +
     the S3/DynamoDB learning loop · 2: sqlglot AST gate + output scrubber · 3:
     `interrupt()` on a state-frozen delete set · 4: Postgres tone/prefs +
     candidate→S3→Qdrant loop · 5: self-heal + fail-open · 6: pytest + LLM-judge
     evals · 7: Redis traces + Langfuse trees · 8: Postgres persona + Langfuse
     prompts. *(architecture.md §2.5; full deep-dives in Requirements 1–8 above)*
- ✅ **3. Working prototype** — generates and runs SQL against BigQuery,
  self-heals, creates reports. Implements **all five** optional requirements
  (only 2 were required): PII masking, oversight, resilience, QA,
  observability.
- ✅ **4. CLI interface** — `cli.py` (the web dashboard is an extra test rig,
  not a substitute).
- ✅ **5. Runnable elsewhere** — RUN_GUIDE.md setup (venv + gcloud ADC + free
  Gemini key) **and** `docker compose up dashboard` / `docker compose run
  --rm cli`; `.env.example` provided.
- ✅ **6. Framework of choice** — LangGraph (v1.2), as preferred by the brief.

## Dataset & Expected Capabilities

- ✅ `bigquery-public-data.thelook_ecommerce` — orders, order_items,
  products, users (schemas fetched live and cached).
- ✅ Customer behavior: top customers by spend, distinct buyers, repeat rate.
- ✅ Product performance: top products/categories by revenue and units.
- ✅ Time-based metrics: monthly revenue trends, realized revenue by month,
  month-over-month comparisons (partial-month caveats flagged).
- ✅ Database-structure questions: answered from the cached schema ("what
  data do you have access to?").
- ✅ Dynamic SQL construction + execution via the provided `bg_client.py`.
- ✅ Gemini models (per the brief's preference) with rate-limit mindfulness:
  fallback chain + attempt caps; OpenRouter/Ollama remain drop-in options
  via the same LangChain interface.
