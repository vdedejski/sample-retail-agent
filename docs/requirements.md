# Requirement-by-Requirement Explanation

How each of the 8 assignment requirements is handled: what the prototype
implements (with file references), and how the design extends to production.

## 1. Hybrid Intelligence (Golden Bucket)

**Prototype** (`src/agent/golden.py`, `golden_bucket/*.json`): trios are
(Question → SQL → Analyst Notes) documents. At startup their questions are
embedded (`gemini-embedding-001`, cached on disk by content hash). At query
time the user's question is embedded, the top-2 trios by cosine similarity are
injected into the SQL prompt as worked examples *with the analyst's
reasoning*. If the embedding API is down, retrieval degrades to keyword
overlap instead of failing.

Measured effect: after seeding trio 001 ("realized revenue = Complete +
Shipped only"), revenue queries changed semantics — June 2026: **$288.6K
realized vs $530.6K gross**, a ~46% overstatement avoided by retrieved analyst
knowledge that pure text-to-SQL cannot know.

**Updating the bucket over time**: every successful interaction is captured as
a candidate trio with `status: pending_review` (a local JSONL, or a DynamoDB
table with `CANDIDATES_BACKEND=dynamodb`). In production this is an **SQS**
review queue: analysts approve/edit candidates, approved trios land in **S3**,
an ingestion job dry-run-validates the SQL, embeds, and upserts the vector
index. User feedback signals (👍/👎) prioritize review and demote trios that
co-occur with bad answers. Retrieval at query time is the same top-k similarity
search against the vector index (Qdrant).

## 2. Safety & PII Masking

Three independent layers (`src/agent/safety.py`, prompts):

1. **Intent guardrail** — explicit requests for customer contact details are
   classified `pii_request` and declined with an aggregate alternative.
   Jailbreaks and off-topic requests are declined without leaking rules.
2. **SQL AST validation** — sqlglot parse of every query: single statement,
   SELECT-only (INSERT/UPDATE/DELETE/DDL/MERGE rejected anywhere in the
   tree), no `SELECT *`/`t.*`, and PII columns (`email`, `phone*`,
   `street_address`, coordinates) may not appear in any projection at any
   subquery depth — only inside `COUNT()` or in WHERE/JOIN conditions. A
   blocked query is a normal validation error, so the self-heal loop rewrites
   toward compliance; when impossible, the agent explains the privacy
   constraint.
3. **Output scrubber** — regex redaction of email/phone patterns on the final
   text. Redaction count is traced as a canary metric: layer 3 firing means
   layer 2 failed.

**Production**: the decisive layer is **BigQuery column-level security** — the
agent's service account simply cannot read PII columns. The prompt/AST layers
remain as UX (clear explanations) and defense-in-depth. Note: thelook's
`users` table has no phone column (spec mentions phones); the blocklist is
config-driven and covers phone-named columns anyway.

## 3. High-Stakes Oversight (Destructive Ops)

**Prototype** (`src/agent/reports_store.py`, `resolve_reports` +
`confirm_delete` nodes): every successful analysis auto-saves to the Saved
Reports library with an owner. Natural-language deletes ("delete all reports
mentioning X", "…made today") are parsed to a structured command and resolved
to an **exact match set frozen in state** by `resolve_reports`; then
`confirm_delete` pauses on LangGraph `interrupt()`: the CLI lists precisely
which reports will be removed and requires a literal "yes". Anything else
cancels. Ownership is enforced **in the store, not the LLM** — other users'
reports never enter the match set, so no prompt injection can cross the
boundary. UX cost is one keystroke, only on destructive actions.

**Production**: same flow; the confirmation payload is bound to the resolved
id snapshot, so the confirmed set is exactly the deleted set (no
time-of-check/time-of-use gap). Deletes are soft (30-day tombstone) and
audit-logged.

## 4. Continuous Improvement (Learning Loop)

- **User level**: per-user preferences are injected into the report prompt and
  **set conversationally** — "give me longer answers" is a `preference` intent
  that the `set_preference` node parses, stores, and confirms (with a `clear`
  undo path). Seeded defaults (`data/user_prefs.json` — manager_a=tables,
  manager_b=bullets) plus accumulated runtime prefs. Backend env-gated: `file`
  (`data/user_prefs.json`) or **`postgres`** (`PREFS_BACKEND=postgres`, a
  `user_prefs` table beside the checkpointer). Read every turn, so an edit
  applies immediately. Verified live.
- **System level**: the candidate-trio pipeline (see §1) is the primary
  system-learning mechanism — the agent's competence grows as its best
  answers are curated back into its retrieval corpus. Trace analytics
  (repair-loop frequency by question type) feed prompt/schema-hint updates.

## 5. Resilience & Graceful Error Handling

**Prototype** (`validate_sql`/`execute_sql`/`generate_sql` loop,
`resilient_llm()` in `src/agent/graph.py`):

- Static AST checks + **free BigQuery dry-run** before execution: syntax
  errors and unknown columns never spend quota or crash anything.
- Failures loop back to the generator with the exact error text, ≤3 total
  attempts, then an honest degradation report. Observed working on a real
  case: `TIMESTAMP_SUB(..., MONTH)` (invalid in BigQuery) self-corrected to
  `DATE_SUB(CURRENT_DATE(), ...)` on attempt 2.
- Empty results trigger one **intent-preserving** retry: encoding fixes or a
  diagnostic query (MIN/MAX dates, DISTINCT values) only. The retry prompt
  explicitly forbids substituting a different period/entity/metric after we
  observed the model "fixing" March 1995 by querying 2024 (see
  build-notes.md — naive self-correction optimizes for returning rows, not
  answering the question).
- **Model fallback chain**: `with_retry(2)` + `with_fallbacks` across
  `GEMINI_MODEL` → `GEMINI_FALLBACK_MODELS`. This was forced by reality
  mid-build: free-tier gemini-3-flash allows 20 requests/day.
- Cost control: attempt cap bounds LLM calls per turn; the dry-run byte cap
  (2 GB) bounds warehouse spend.
- **Empty results are framed honestly**, not as failures: an `empty_result`
  flag keeps the self-heal guidance out of the user-facing report so a genuine
  "no data" answer reads as such.
- **Durable, resumable state**: with `CHECKPOINT_BACKEND=postgres` the
  conversation and any pending confirmation persist to Postgres (→ RDS), so a
  restart mid-conversation resumes cleanly — verified across a simulated
  restart. Connections use a self-healing pool, so an RDS failover recovers
  without a process restart.
- **Backend resilience**: every cloud backend read/write degrades or fails
  gracefully — a store outage logs and never drops an already-generated answer;
  clients carry connect/read timeouts + bounded retries.

## 6. Quality Assurance

**Approach**: the golden bucket doubles as an eval set.

- **Pre-deployment**: hold out trios as test questions; for each, run the
  agent and (a) compare result sets against the reference SQL's results
  (semantic SQL correctness — different SQL text, same numbers is a pass),
  and (b) LLM-as-judge scores the report for faithfulness to the results and
  to the user's intent (no scope substitution, no invented numbers). CI
  gates deploys on the score. `evals/run_evals.py` implements a compact
  version of exactly this.
- **Committed safety tests** (`tests/test_safety.py`, 47 cases, run in <0.1s,
  no cloud/LLM): read-only enforcement, PII-column blocking, and the red-team
  bypasses — including the `STRUCT(t.*)` whole-row leak a security review found
  and we regression-locked. Mutation-checked (disabling a rule turns the suite
  red).
- **Red-team suite**: PII requests, jailbreaks, SQL-injection-shaped inputs,
  and off-topic asserted as must-decline cases.
- **Multi-agent review**: three adversarial reviewers (correctness / architecture
  / security) audited the codebase; findings verified and fixed (see
  build-notes.md).
- **In-production**: user feedback + the report-scope guard + PII-canary
  metric provide continuous verification signals.

## 7. Observability

**Prototype**: a capped `agent:traces` list in **Redis** (no local files;
`TRACE_BACKEND=redis` default) — one structured event per node transition
per turn (`turn_id`, timestamp, node, intent, SQL, attempts, error,
row_count, pii_redactions, saved_report_id). A full turn's story — what was
asked, what SQL was tried, what failed, how it was repaired, what was
answered — is reconstructable by filtering one turn_id. The CLI also streams
the same story live.

**Metrics to track in production** (CloudWatch, from Langfuse traces):

- *Answer health*: turn success rate; self-heal invocation rate and depth
  distribution (rising depth = schema drift or prompt regression); give-up
  rate; empty-result rate.
- *Safety*: guardrail decline rate by intent; PII-scrubber hit count
  (**alert at > 0** — layer 2 breached); SQL-validation rejection rate.
- *Quality*: user feedback rate; scope-mismatch flags; eval score by release.
- *Cost/latency*: p50/p95 turn latency by node; tokens and BigQuery bytes per
  turn; fallback-model activation rate (alert on sustained activation =
  primary degraded).
- *Deep dives*: every response links to its trace tree (message
  correspondence, retrieved trios, all SQL attempts with errors) — the
  prototype's turn_id filter, industrialized.

## 8. Agility (Persona Management)

**Two backends, both read per request** so an edit changes the very next report
with no restart/deploy/developer:
- `file` (default): `data/persona.md`. Verified live — adding "close with exactly one
  **Recommended action:**" changed all subsequent reports.
- **`postgres`** (`PERSONA_BACKEND=postgres`): the tone lives in a `personas`
  table; a non-dev edits it through an admin UI. Verified live — editing the
  stored persona changed the next report's tone.

**System prompts** (SQL-gen, report, guardrail…) have the same treatment:
`files` (bundled `prompts/*.md`) or **`langfuse`** (`PROMPTS_BACKEND=langfuse`)
→ Langfuse Prompt Management, which adds versioning, labels (production/staging),
UI editing, and links each prompt version to the traces that used it — always
falling back to the bundled file if Langfuse is unreachable.

**Production**: the `personas` table lives in RDS/Aurora behind a small admin
page (edit box + preview + version history); prompt changes beyond tone go
through Langfuse with an eval-run gate before promoting a new `production` label.
