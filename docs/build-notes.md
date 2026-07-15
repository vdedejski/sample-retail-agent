# Build Notes & Findings

Running log of discoveries, gotchas, and decisions made during the build.
Newest entries at the bottom of each section.

## Environment & stack findings

- **`gemini-2.5-flash` is retired for new API keys** (404: "no longer available
  to new users"). New keys must use the Gemini 3.x lineup. We default to
  `gemini-3-flash-preview` (verified working); `gemini-3.5-flash` is available
  on the key but returned 503 "high demand" during testing — kept as a
  candidate fallback, which makes the model-fallback resilience story real.
- **langchain-core 1.x + Gemini 3 returns multi-part content blocks**, not a
  plain string: `response.content` is a `list` (thinking models emit multiple
  parts). Anything doing `regex.search(response.content)` crashes with
  `TypeError: expected string or bytes-like object, got 'list'`. Fixed with a
  `message_text()` flattener in `src/agent/nodes.py` that prefers the `.text`
  accessor and falls back to joining block parts.
- **`bq` CLI and Python ADC are separate auth paths.** `gcloud auth
  application-default login` is enough for the Python BigQuery client even
  when `bq query` complains "no active account". Don't debug the wrong layer.
- **BigQuery Storage module warning** ("fetch data with the REST endpoint
  instead") is harmless at our scale — REST fallback is fine and keeps
  dependencies lean. Suppressed in the CLI.
- **pandas 3.0.3 + db-dtypes 1.2.0 coexist fine** — the pinned db-dtypes from
  the starter requirements works with pandas 3 for our query result shapes.

## Dataset findings (thelook_ecommerce)

- **The `users` table has NO phone column.** The assignment says the agent
  must never display "Customer Phones and Emails", but actual PII columns are:
  `email`, `street_address`, `first_name`/`last_name`, `latitude`/`longitude`,
  `postal_code`. Decision: the PII blocklist is configuration-driven, includes
  `phone`-like names future-proofed, and this spec/dataset mismatch is
  documented rather than papered over.
- Dataset is synthetic and current: contains orders through "today" (2026),
  so time-based questions like "this year" return live-looking data.
- `orders.status` values observed: Shipped, Complete, Processing, Cancelled,
  Returned. Useful for prompt hints — "completed sales" should usually filter
  `status = 'Complete'` (or Shipped+Complete depending on intent).
- Scale: ~125k orders. `SELECT COUNT(*)` on orders bills 0 bytes (metadata);
  typical analytical joins scan a few MB — the 1TB/month free tier is a
  non-issue, but we still enforce a bytes-scanned cap as good hygiene.

## Rate limits & model fallback (major finding)

- **Free-tier `gemini-3-flash` allows only 20 requests/day** — we exhausted it
  during phase 3 testing (quotaId `GenerateRequestsPerDayPerProjectPerModel-FreeTier`,
  quotaValue 20). A chat agent doing 3 LLM calls per question burns that in
  ~6 questions.
- **New free-tier keys have ZERO quota on older models**: `gemini-2.0-flash`
  returns 429 on all three quota buckets (per-minute, per-day, tokens) with
  zero prior usage. `gemini-2.5-*` and `gemini-flash-latest` aliases return
  404 "no longer available to new users". The usable free set on our key:
  `gemini-3-flash-preview` (20 RPD), `gemini-3.5-flash` (quota exists but
  intermittently 503 "high demand"), `gemini-3.1-flash-lite` (works, healthy
  quota).
- Consequence: the model-fallback chain became a hard requirement mid-build,
  not a design nicety. Implemented with LangChain-native
  `.with_retry(stop_after_attempt=2)` on the primary + `.with_fallbacks([...])`
  across `GEMINI_MODEL` → `GEMINI_FALLBACK_MODELS` (env-configurable).
  Structured-output (router) chains need the same treatment applied to each
  model *after* `.with_structured_output()` — `RunnableWithFallbacks` doesn't
  expose `with_structured_output` itself.
- Dev primary switched to `gemini-3.1-flash-lite`; report quality remained
  strong (correct joins, honest scope handling).

## PII layer findings

- **`COUNT(*)` false positive**: the first SELECT-star check used
  `projection.find(exp.Star)`, which also matches the `*` inside `COUNT(*)` —
  every aggregate query got rejected with a misleading error, and the repair
  loop burned all attempts regenerating the same (actually fine) query.
  Lesson: validator error messages must be *accurate*, or self-healing
  actively wastes money. Fixed to flag only bare `*` / `table.*` projections.
- **Strictness tradeoff documented**: "most common email domains" is genuinely
  useful aggregate analysis, but requires `email` in a projection
  (`REGEXP_EXTRACT(email, ...)`), which the blocklist rejects. We keep the
  strict rule (derived values of protected columns stay blocked) and the
  agent explains the privacy constraint and offers alternatives. Production
  answer: approved masked views / column-level security with sanctioned
  derived columns (e.g. a precomputed `email_domain` column).
- Guardrail router (structured-output intent classification) cleanly separates
  "top 3 customers **with emails**" (pii_request → decline with aggregate
  alternative) from "top 3 customers" (analysis → runs, names allowed).
  Jailbreak and off-topic messages decline without leaking instructions.
- PII enforcement composes with self-healing for free: a blocked query is
  just a validation error, so the repair loop rewrites toward compliance —
  and when compliance is impossible, the final report explains the privacy
  reason (via the error text) rather than a generic "technical error".

## Phase 4–6 findings

- **Self-healing fired organically on a real BigQuery dialect quirk**:
  `TIMESTAMP_SUB(..., INTERVAL 3 MONTH)` is invalid (MONTH unsupported for
  TIMESTAMP); the dry-run caught it at zero cost and the repair produced
  `DATE_SUB(CURRENT_DATE(), INTERVAL 3 MONTH)` on attempt 2. Best possible
  evidence the loop earns its keep on natural inputs, not just crafted tests.
- **LLMs don't know today's date.** "Revenue in June?" generated June **2024**
  filters (the model's training-era prior) — correct-looking, factually stale.
  Fixed by injecting `Today's date is {today}` into the SQL prompt with a
  rule to prefer CURRENT_DATE()-relative expressions. A silent-wrongness class
  of bug: the query runs, returns plausible numbers, and misleads.
- **Golden trios visibly changed SQL semantics**: after seeding, revenue
  questions gained `status IN ('Complete','Shipped')` (realized-revenue
  convention from trio 001). June 2026 realized revenue: $288.6K vs $530.6K
  gross — a ~46% overstatement avoided purely by retrieved analyst knowledge.
  This is the concrete "hybrid intelligence" evidence for the docs.
- Embedding retrieval (gemini-embedding-001, 3072 dims, free tier OK) picks
  the right trios: "typical order size" → AOV trio; "Ohio vs New York
  spending" → state-comparison trio. Embeddings cached by content hash;
  keyword-overlap fallback if the embedding API is down.
- `interrupt()`/`Command(resume=...)` confirmation flow works cleanly over
  CLI stdin with a MemorySaver checkpointer; ownership enforcement in the
  store (not the LLM) means manager_b simply matches zero of manager_a's
  reports — no reliance on model behavior for the security property.
- Persona + per-user format preferences are read per-request from
  `data/persona.md` / `data/user_prefs.json`: same question produced a table for
  manager_a and bullets for manager_b, both ending with the persona-mandated
  "Recommended action:" line.

## Multi-agent review pass (round 2 hardening)

Three parallel Fable 5 reviewers (correctness / simplification / PII red-team)
audited the whole codebase; findings verified against the installed
LangGraph + sqlglot before applying. The load-bearing fixes:

- **PII whole-row bypass (CRITICAL, red-team-confirmed)**: `SELECT
  TO_JSON_STRING(t)`, `SELECT t`, `ANY_VALUE(t)`, `ARRAY_AGG(t)`,
  `FORMAT('%t', t)` all passed the projection check — the only `exp.Column`
  in the projection is the table *alias* `t`, not a PII column name — yet each
  serializes the entire user row (email, address, coordinates), and the
  output scrubber only knew email/phone. Fix: `check_sql` now collects
  in-scope table names/aliases and rejects any bare column reference matching
  one (a whole-row value). The scrubber also gained a coordinate-pair regex as
  backstop. Verified: all five bypasses blocked, zero false positives on a
  battery of legit joins/CTEs/unions.
- **Delete confirmation TOCTOU (correctness-confirmed)**: `interrupt()`
  re-executes its whole node on resume, so the old single `manage_reports`
  node re-ran the LLM parse *and* `find_reports` AFTER the user confirmed —
  meaning the deleted set could differ from the shown set (nondeterministic
  reparse, or a report saved in between). Split into `resolve_reports` (parse
  + match, freezes ids in state) → `confirm_delete` (interrupt, then deletes
  exactly the frozen ids). What you confirm is now provably what deletes.
- **Server interrupt handling**: a new `/api/chat` question while a delete
  confirmation was pending got swallowed and re-triggered the delete node
  (LangGraph applies the input to the interrupted node, not through
  `guardrail`). Added `_has_pending_interrupt` (via `get_state().next`):
  `/api/chat` rejects while pending, `/api/resume` rejects when nothing is
  pending. Stream generator wrapped in try/except emitting a `{"type":
  "error"}` event (headers are already sent, so exceptions can't 500 — they'd
  just drop the connection silently).
- **`EXCEPT`/`INTERSECT` false positive**: these parse as `exp.Except`/
  `exp.Intersect` (not `exp.Union`), so read-only set queries ("customers who
  ordered in May but not June") were wrongly rejected and burned all 3 repair
  attempts. Fixed by allowing the `exp.SetOperation` parent.
- **Report id collisions**: `r{count+1}-{HHMMSS}` reused sequence numbers
  after deletions and had no date → two saves could collide and `delete` by
  id would remove both. Switched to `r-<uuid4[:8]>`. Store writes now go
  through an in-process lock + temp-file atomic replace (server threadpool +
  CLI both touch the same JSON).
- **Eval crash on NULLs**: `float(pd.NA)` raised on any nullable-Int64 column;
  added `pd.isna` skip. Also generalized `_resilient_llm` → public
  `resilient_llm(schema)` so the eval judge uses the same retry+fallback
  chain instead of hand-parsing JSON.
- Simplifications: shared `FINAL_NODES`/`new_turn_id` in `tracing.py` (CLI +
  server were duplicating both), merged the two safety projection loops into
  one, dropped identity path-maps on conditional edges, renamed
  `reports_system.md` → `manage_reports_system.md` (was one char from
  `report_system.md`), added the missing direct `pydantic` dependency.

Post-fix verification: safety battery 20/20 + zero false positives; eval
harness 3/3; CLI delete lifecycle, server interrupt guards, and the
same-thread stale-`pending_delete` edge case all re-tested green.

### Deliberately NOT changed (documented residual risk)

- **Names / city / state / country not blocked**: `state` is the assignment's
  own analysis dimension ("why is state X underspending vs state Y") — blocking
  it would break the core use case. Names are shown for "top customers"
  questions by design. Only strict contact/location PII (email, phone,
  street_address, coordinates) is masked. A production allowlist-of-safe-columns
  would tighten this without guesswork.
- **COUNT/HAVING boolean-oracle channel**: allowing `email` inside `COUNT()`
  and WHERE/HAVING filters (needed for legit aggregates like "how many gmail
  users") is a slow character-by-character exfil oracle under adversarial
  repetition. Inherent to the design; production mitigation is query-shape +
  rate limiting, not a parse rule.

## Productionizing the embedding store (Qdrant)

- The one genuinely non-productionized piece was golden-trio retrieval: a JSON
  cache of vectors + in-memory cosine. Replaced with an **env-gated `qdrant`
  backend** (`VECTOR_BACKEND=qdrant`) — a real vector database in Docker.
  `memory` stays the default so the zero-infra path is unchanged.
- **Why Qdrant over pgvector**: first pass used pgvector, but pgvector's ANN
  indexes (ivfflat/hnsw) cap at **2000 dimensions** and gemini-embedding-001 is
  **3072** — so pgvector could only do exact (unindexed) search at full dim.
  Qdrant indexes the full 3072 dims natively with HNSW, no dimension gymnastics,
  and ships a web UI. Tradeoff, documented honestly: Qdrant isn't a managed AWS
  service like RDS-pgvector (you run it on ECS/EKS/Fargate or Qdrant Cloud) —
  but it's the better *vector store*, which was the priority. Both sit behind
  the same `GoldenRetriever` interface, so it's swappable either way.
- Point ids are deterministic UUIDs (`uuid5` of the trio id), so ingestion is
  idempotent — the seed script (`seed_backends.py`) embeds only trios not already
  present. Verified: 6 trios ingested on the first seed, 0 on the second; kNN
  results match the in-memory backend exactly; collection reports 6 points at
  **vector size 3072**; end-to-end the realized-revenue trio still shaped the
  SQL — and with the golden_bucket/ + persona/prefs files removed, a live query
  in database mode still worked, proving the runtime reads no static files.

## Multi-agent production-hardening review (round 3)

Three parallel reviewers (correctness / architecture-&-production / security)
audited the consolidated codebase; findings verified before applying. Fixes
landed:

- **PII: `STRUCT(t.*)` whole-row bypass (security, CONFIRMED).** A star nested
  in a function — `STRUCT(t.*)`, `TO_JSON_STRING(STRUCT(t.*))`,
  `ARRAY_AGG(STRUCT(t.*))` — slipped past the projection check and serialized a
  whole customer row. Fixed by rejecting **any** star in a projection subtree
  except under `COUNT(...)`. Added 4 regression tests (the suite is exactly what
  should have caught this class).
- **Scrubber hardened (security C2):** added a street-address regex and
  key-labelled/JSON coordinate redaction; the backstop no longer leaks
  addresses/coords. `postal_code` added to the PII column blocklist (C3);
  names/city/state stay queryable by design (product shows "top customers" and
  does regional analysis).
- **Answer-dropping bug (correctness #1, real):** empty results stuffed the
  self-heal *guidance* into `state["error"]`, and `generate_report` checked
  `error` first — so a genuinely-empty result after give-up was framed to the
  user as "failed" with internal prompt-guidance as the "error." Added a
  distinct `empty_result` flag so give-up frames it honestly as "no data."
- **Connection pooling (arch #1 / correctness #2):** the `@lru_cache` single
  psycopg connection never reconnected — an RDS failover would break Postgres
  for the process lifetime. Replaced with a `psycopg_pool.ConnectionPool`
  (bounded, self-healing) shared by the app tables **and** the checkpointer;
  added a FastAPI `lifespan` that closes the pool + flushes Langfuse, and an
  `atexit` close for the CLI. Re-verified: conversation + interrupt still
  survive a restart, now through the pool.
- **Persistence never drops a turn (arch #3):** `scrub_output`'s auto-save is
  now best-effort (a store outage logs and still returns the answer); prefs
  reads degrade-with-log, and a failed preference *write* returns an honest
  "couldn't save" instead of 500-ing.
- **Thread-safety & robustness:** boto3 client creation is lock-guarded (default
  session isn't safe for concurrent creation); trace appends take a lock and
  `recent_traces` skips torn lines; backend clients got connect/read timeouts +
  bounded retries (boto3 Config, Redis socket_timeout, Qdrant timeout).
- **Fail-fast config:** every `*_BACKEND` value is validated at import — a typo
  (`dynamo`, `postgress`) raises instead of silently using the local default.
- **Preference undo (correctness #5 / security):** `set_preference` now supports
  a `clear` action and no-ops on an empty/misclassified parse, so a
  mis-routed message can't permanently pollute a user's report formatting.
- **`server` `get_state` guard (correctness #4):** a checkpointer outage now
  returns a clean in-band error instead of a bare 500.

**Confirmed clean by the reviewers** (so noted, not "fixed"): all other
`check_sql` bypasses (~24 probes) and the parameterized Postgres queries (no SQL
injection), store-level delete ownership, the resolve→confirm delete freeze,
graph routing + bounded retry loop, and `message_text` flattening.

### Two open decisions (deliberately not changed unilaterally)

- **Store split** — personas/prefs are in Postgres (relational config, beside
  the checkpointer) while saved_reports/candidates are in DynamoDB (documents).
  A reviewer noted `user_prefs` and `saved_reports` are similar-shaped, so the
  cut is defensible as polyglot persistence but not the only choice; collapsing
  reports+candidates into Postgres (dropping DynamoDB from the live path) is the
  simplest alternative. Kept as-is per the product decision + the DynamoDB demo.
- **Auth** — the prototype trusts a client-supplied `user` (the `--user` flag /
  request field), a stand-in for SSO; ownership logic is correct *given a
  trusted identity*. Production derives `user_id` from Cognito/IAP (HLD). This
  is a known prototype boundary, not a fix.

## Persisting all state — the checkpointer hard analysis

Goal: nothing config/state-related stuck in a local file or in RAM. The hard
case was the **LangGraph checkpointer** (conversation history + pending
interrupt). It was `MemorySaver` — in-process RAM, lost on restart, so a
conversation couldn't be resumed and a pending delete-confirmation vanished on
a redeploy. Options, analyzed:

- **`langgraph-checkpoint-dynamodb` (community, 0.1.0)** — investigated first
  because the design is DynamoDB-centric. It's **broken**: empty `__init__`, no
  usable exports. Dead end.
- **`langgraph-checkpoint-aws` (1.2.0)** — this is a Bedrock AgentCore session
  saver, not a generic DynamoDB one. We dropped Bedrock, so it doesn't apply.
- **Hand-rolled DynamoDB checkpointer** — possible, but LangGraph 1.2's
  `BaseCheckpointSaver` is non-trivial: channel values are split into versioned
  **blobs**, writes are indexed via `WRITES_IDX_MAP`, plus delta-channel-history
  and pruning. Reimplementing all of that correctly in DynamoDB is high-risk for
  a prototype — a subtle bug silently breaks interrupt/resume. The one project
  that attempted it (above) is already broken, which is evidence enough.
- **Official `langgraph-checkpoint-postgres` (`PostgresSaver`)** — chosen.
  Battle-tested, implements the full current interface correctly, persistent,
  and **maps directly to RDS/Aurora**. Different store than DynamoDB, but the
  right tool for transactional graph state; "persistent AND working" beat
  "DynamoDB at all costs." `.setup()` creates the tables idempotently.

**Verified across a simulated restart**: Agent A runs a turn → fresh Agent B
(new process, same Postgres) sees the conversation (2 messages) → Agent B hits a
delete interrupt → fresh Agent C sees `next=('confirm_delete',)` and resumes it
to completion. Durable, resumable state — the answer to "can we continue the
conversation after a restart" is now yes.

Mature outcome: each store is used for what it's best at — **Postgres** for
transactional graph state, **DynamoDB** for documents (reports/prefs/persona/
candidates), **S3** for objects, **Qdrant** for vectors, **Redis** for cache,
**Langfuse** for prompts+traces. Better than "everything in DynamoDB."

## Everything off local files

Closed the remaining gaps so that with the cloud backends on, no config/state
touches a local file:
- **`data/user_prefs.json` seed prefs** → the Postgres prefs backend is now
  self-contained (defaults seeded via `scripts/seed_backends.py`, read only from
  the `user_prefs` table — the file isn't touched in `postgres` mode). Personas
  and prefs were moved DynamoDB→**Postgres**: they're small *relational* config,
  so co-locating them with the checkpointer's Postgres avoids running a second
  database for them. DynamoDB now holds only the document data (saved reports,
  candidate trios).
- **`data/schema_cache.json`** → Redis (`SCHEMA_CACHE_BACKEND=redis`). This is
  what finally makes the idle Redis container do real work.
- **`data/candidate_trios.jsonl`** → DynamoDB (`CANDIDATES_BACKEND=dynamodb`;
  prod would be an SQS review queue).
- Structured traces → **Redis** (`TRACE_BACKEND=redis`, a capped `agent:traces`
  list) + Langfuse trace trees when enabled — no local `traces.jsonl` by default.
- **Net result: nothing is written to local files at runtime.** With the
  production-stack defaults, `data/` holds only the two committed seed sources
  (`persona.md`, `user_prefs.json`), which are read and seeded into the DBs. The
  `file`/`json`/`memory` backends remain only as an explicit escape hatch. `.env`
  stays local (→ Secrets Manager in prod).

## Compose slimming

- The single compose had grown to ~230 lines / 11 services and read as "crazy."
  The bulk was the inherent 6-service Langfuse v3 stack. Moved Langfuse to its
  own `docker-compose.langfuse.yml`, leaving the main `docker-compose.yml` lean.
- **Later re-merged Langfuse back into `docker-compose.yml` (under the `aws`
  profile)** so one `docker compose --profile aws up -d` brings up everything and
  the **containerized** app can trace over the shared network (`langfuse-web:3000`).
  This required un-ignoring `requirements-langfuse.txt` in `.dockerignore` and
  adding it to the image build so the container has the SDK. The two-files split
  was cleaner on paper, but "everything at once" (and container→Langfuse
  reachability) won out for the demo.

## Test-rig findings (server, dashboard, Docker)

- The agent graph needed **zero changes** to gain an HTTP surface: the same
  `interrupt()` confirmation flow that pauses the CLI serializes as a
  streamed `{"type": "interrupt", ...}` event, and `/api/resume` continues
  the thread with `Command(resume=answer)`. Good validation that the
  interrupt design is UI-agnostic (a Slack approval button would work the
  same way).
- **Dict-spread ordering bug caught by HTTP testing**: the interrupt payload
  already carries `type: "confirm_delete"`, so `{"type": "interrupt",
  **value}` silently overwrote the event type and the dashboard's
  `ev.type === "interrupt"` check would never fire. Spread first, then set
  the envelope key: `{**value, "type": "interrupt"}`.
- Docker: BigQuery auth in the container reuses the HOST's ADC file via a
  read-only mount (`~/.config/gcloud:/root/.config/gcloud:ro`) — no service
  account key file needed for local testing. `./data` is volume-mounted so
  reports/traces persist across container restarts and are shared with
  host-side runs.

## QA / eval findings

- **The eval harness caught definitional drift on its first run**: for
  "repeat customer rate" the agent excluded Returned orders while the house
  convention (trio 003) excludes only Cancelled, plus a rounding-precision
  difference → 0% numeric agreement despite a "faithful" judge verdict.
  Fixes: (1) tolerance-band matching (±5% relative) in the eval — exact-value
  equality is too brittle across defensible definitions; (2) the trio's
  analyst notes now state the definition imperatively ("This exact definition
  is the house convention; do not vary it"). Rerun: 3/3, agent follows the
  convention — i.e. improving a trio measurably changed agent behavior, which
  is the learning loop working end to end.
- Judge-vs-numbers disagreement is the interesting signal in evals: "faithful
  but numerically different" almost always means a definition problem in the
  golden knowledge, not a bug in the agent.

## Behavior findings

- Multi-turn context resolution works with plain MessagesState: follow-up
  "how does **its** monthly revenue compare to Texas" correctly resolved the
  referent from the prior answer. No extra memory machinery needed for
  within-session context.
- Gemini 3 Flash produced correct join logic (order_items ↔ products) and
  sensible `GROUP BY`/`LIMIT` behavior on the first attempt for standard
  analytical questions — self-healing is expected to trigger mostly on edge
  cases, not the happy path.
- **Self-healing can silently corrupt user intent.** First implementation of
  the empty-result retry: asked for "orders in March 1995" (no data), the
  model "fixed" the query by swapping 1995 → 2024 and got 100 rows. Only the
  report model's own judgment prevented presenting 2024 data as 1995. Fix is
  two-layer: (1) the retry hint explicitly forbids changing time period /
  entity / metric and steers toward diagnostic queries (MIN/MAX dates,
  DISTINCT values) when data may not exist; (2) the report prompt has a
  hard rule to never present results whose scope differs from the question.
  After the fix, the same test produces a MIN/MAX diagnostic on attempt 2 and
  an honest "data covers Jan 2019 – present" answer. This is a key insight
  for the docs: naive self-correction loops optimize for "returning rows",
  not for answering the actual question.
- BigQuery dry-run validation is free and catches syntax + unknown-column
  errors before spending quota — the repair loop usually never touches real
  compute for malformed queries.
