"""Central configuration: environment, paths, and prompt loading."""
import os
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
DATA_DIR = PROJECT_ROOT / "data"

GOOGLE_CLOUD_PROJECT = os.getenv("GOOGLE_CLOUD_PROJECT")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
# Tried in order when the primary model errors after retries (quota, outage).
GEMINI_FALLBACK_MODELS = [
    m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "").split(",") if m.strip()
]

DATASET_ID = "bigquery-public-data.thelook_ecommerce"
TABLES = ["orders", "order_items", "products", "users"]

# Rows included in the report-generation prompt (full row count is still reported).
MAX_REPORT_ROWS = 50
# Self-healing: total SQL generation attempts before giving up gracefully.
MAX_SQL_ATTEMPTS = 3
# Refuse queries that would scan more than this (cost hygiene; dry-run enforced).
MAX_BYTES_SCANNED = 2 * 1024**3  # 2 GB

# PII columns that must never appear in query output (SELECT projections).
# They remain usable inside COUNT() and WHERE/JOIN filters for aggregate analysis.
# Note: thelook users table has no phone column; phone names are blocked anyway
# to future-proof against schema changes (the assignment mandates phones+emails).
PII_BLOCKED_COLUMNS = {
    "email", "phone", "phone_number", "street_address", "postal_code", "zip", "zipcode",
    "latitude", "longitude", "user_geom",
}
# Scope decision (documented): first_name/last_name/city/state are NOT blocked —
# the product explicitly shows customer names ("top customers") and does regional
# analysis by state/city. postal_code IS blocked as address-precision PII.
# Conversation messages kept when calling the LLM (token control).
MAX_HISTORY_MESSAGES = 12

# ── Storage backends (env-gated) ──────────────────────────────────────────
# The PRODUCTION STACK is the default — even locally. Nothing is ever persisted
# to local files: state lives in Postgres / DynamoDB / S3 / Qdrant / Redis. When
# running locally those defaults point at the Docker `aws` profile (MinIO /
# dynamodb-local / Qdrant / Redis / Postgres — bring it up first); for real AWS,
# blank the *_ENDPOINT_URL vars and set real DSNs (identical code path). The
# "local file" backends still exist as an explicit escape hatch, but are never
# the default. So: `docker compose --profile aws up -d` before running.
STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "s3")      # s3 | local
REPORTS_BACKEND = os.getenv("REPORTS_BACKEND", "dynamodb")  # dynamodb | json
# Golden-trio embedding store. "qdrant" is a real vector DB — native HNSW at full
# dimensionality, with a web UI. "memory" (escape hatch) caches vectors to a JSON
# file and does in-memory cosine search.
VECTOR_BACKEND = os.getenv("VECTOR_BACKEND", "qdrant")    # qdrant | memory
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
AWS_REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
# Per-service endpoints. Default to the local Docker stack (MinIO / dynamodb-local).
# BLANK them (set to "") for real AWS — boto3 then uses managed endpoints + IAM.
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL", "http://localhost:9002")     # MinIO
DYNAMODB_ENDPOINT_URL = os.getenv("DYNAMODB_ENDPOINT_URL", "http://localhost:8002")
# Credentials used ONLY when a local endpoint is set (MinIO). On real AWS these
# are ignored and boto3's default chain / IAM role is used instead.
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "minioadmin")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "minioadmin")
S3_BUCKET = os.getenv("S3_BUCKET", "retail-agent")
S3_TRIOS_PREFIX = os.getenv("S3_TRIOS_PREFIX", "golden_bucket/")
DDB_REPORTS_TABLE = os.getenv("DDB_REPORTS_TABLE", "saved_reports")

# Report persona (tone/voice, business-owned). "postgres" reads it from a table
# so a non-dev can change tone via an admin UI with no redeploy. "file" (escape
# hatch) reads data/persona.md. Read per request either way, so edits apply now.
PERSONA_BACKEND = os.getenv("PERSONA_BACKEND", "postgres")  # postgres | file
PERSONA_NAME = os.getenv("PERSONA_NAME", "default")

# Per-user preferences (user-level memory — Requirement 4): a replaceable tone
# and accumulating formatting prefs, both set conversationally. "postgres" keeps
# them in a self-contained user_prefs table; "file" (escape hatch) reads/writes
# the single data/user_prefs.json (whose committed content is the seed defaults).
PREFS_BACKEND = os.getenv("PREFS_BACKEND", "postgres")    # postgres | file

# BigQuery schema summary cache. "redis" caches it in Redis/ElastiCache;
# "file" (escape hatch) writes data/schema_cache.json.
SCHEMA_CACHE_BACKEND = os.getenv("SCHEMA_CACHE_BACKEND", "redis")  # redis | file
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
SCHEMA_CACHE_TTL = int(os.getenv("SCHEMA_CACHE_TTL", str(24 * 3600)))

# Structured per-node trace log (observability). "redis" keeps a capped recent
# list — no local files; "file" (escape hatch) appends to data/traces.jsonl.
# (Langfuse is the richer, separate trace-tree sink; this is the lightweight one.)
TRACE_BACKEND = os.getenv("TRACE_BACKEND", "redis")   # redis | file
TRACE_MAX = int(os.getenv("TRACE_MAX", "2000"))       # events retained in Redis

# Candidate trios (learning-loop capture). "dynamodb" writes each candidate to a
# table (prod: an SQS review queue); "file" (escape hatch) appends to a JSONL.
CANDIDATES_BACKEND = os.getenv("CANDIDATES_BACKEND", "dynamodb")  # dynamodb | file
DDB_CANDIDATES_TABLE = os.getenv("DDB_CANDIDATES_TABLE", "candidate_trios")

# LangGraph checkpointer = conversation + interrupt state ("message store").
# "postgres" persists it durably so a conversation — and a pending confirmation —
# survives a restart and resumes (maps to RDS/Aurora). "memory" (escape hatch) is
# in-process and lost on restart.
CHECKPOINT_BACKEND = os.getenv("CHECKPOINT_BACKEND", "postgres")  # postgres | memory
# The relational store: LangGraph checkpointer tables + app tables (personas,
# user prefs) live in the same Postgres → RDS/Aurora in production.
PG_DSN = os.getenv(
    "PG_DSN", "postgresql://postgres:postgres@localhost:5433/retail_agent"
)
CHECKPOINT_DSN = os.getenv("CHECKPOINT_DSN", PG_DSN)

# System prompts (engineering-owned). Default "langfuse" — fetched from Langfuse
# Prompt Management (versioned, labelled, trace-linked), which runs locally in
# Docker too (docker-compose.langfuse.yml). Falls back to the bundled prompts/*.md
# when Langfuse isn't configured/reachable, so the agent never breaks. "files"
# forces the bundled prompts. (Prompts are read-only code, so the file fallback
# is not "local state" — it doesn't violate the no-local-persistence rule.)
PROMPTS_BACKEND = os.getenv("PROMPTS_BACKEND", "langfuse")  # langfuse | files
PROMPTS_LABEL = os.getenv("PROMPTS_LABEL", "production")

# ── Edge controls (Redis) ───────────────────────────────────────────────────
# Per-user rate limiting (token bucket) at the HTTP edge — bounds abuse and
# runaway cost. OFF by default (zero-infra local mode); needs REDIS_URL when on.
RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "false").lower() == "true"
RATE_LIMIT_RPM = int(os.getenv("RATE_LIMIT_RPM", "30"))     # sustained req/min per user
RATE_LIMIT_BURST = int(os.getenv("RATE_LIMIT_BURST", "10"))  # bucket capacity (burst size)
# Idempotency: a retried POST /api/chat carrying the same Idempotency-Key header
# is not re-run — the first result is replayed. OFF by default; needs REDIS_URL.
IDEMPOTENCY_ENABLED = os.getenv("IDEMPOTENCY_ENABLED", "false").lower() == "true"
IDEMPOTENCY_TTL = int(os.getenv("IDEMPOTENCY_TTL", str(24 * 3600)))  # seconds a result is replayable

# Fail fast on a mistyped backend value (e.g. "dynamo", "postgress") rather than
# silently falling through to the local default.
_ALLOWED_BACKENDS = {
    "STORAGE_BACKEND": (STORAGE_BACKEND, {"local", "s3"}),
    "REPORTS_BACKEND": (REPORTS_BACKEND, {"json", "dynamodb"}),
    "VECTOR_BACKEND": (VECTOR_BACKEND, {"memory", "qdrant"}),
    "PERSONA_BACKEND": (PERSONA_BACKEND, {"file", "postgres"}),
    "PREFS_BACKEND": (PREFS_BACKEND, {"file", "postgres"}),
    "SCHEMA_CACHE_BACKEND": (SCHEMA_CACHE_BACKEND, {"file", "redis"}),
    "TRACE_BACKEND": (TRACE_BACKEND, {"file", "redis"}),
    "CANDIDATES_BACKEND": (CANDIDATES_BACKEND, {"file", "dynamodb"}),
    "CHECKPOINT_BACKEND": (CHECKPOINT_BACKEND, {"memory", "postgres"}),
    "PROMPTS_BACKEND": (PROMPTS_BACKEND, {"files", "langfuse"}),
}
for _name, (_val, _allowed) in _ALLOWED_BACKENDS.items():
    if _val not in _allowed:
        raise ValueError(f"{_name}={_val!r} is invalid; expected one of {sorted(_allowed)}")


# Prompts are re-read at most every PROMPT_CACHE_TTL seconds, so an edit (to the
# file or in Langfuse) takes effect within the TTL with no restart — matching the
# persona/prefs "edit, no redeploy" behavior — while avoiding a fetch every turn.
# Set to 0 to always read fresh. Nodes MUST call load_prompt() per turn (not cache
# the result at build time) for this to take effect.
PROMPT_CACHE_TTL = int(os.getenv("PROMPT_CACHE_TTL", "30"))
_PROMPT_CACHE: dict[str, tuple[float, str]] = {}


def load_prompt(name: str) -> str:
    """Load a system prompt by name, cached for PROMPT_CACHE_TTL seconds.

    "langfuse" backend fetches the labelled prompt from Langfuse Prompt
    Management and reads no local file on the happy path; the bundled
    prompts/<name>.md is read only as a fallback if Langfuse is unreachable, so
    an outage never breaks the agent. "files" backend reads prompts/<name>.md
    directly. Variable placeholders like {schema}/{today} are left intact for
    the caller to fill.
    """
    now = time.monotonic()
    cached = _PROMPT_CACHE.get(name)
    if cached and cached[0] > now:
        return cached[1]
    text = _read_prompt(name)
    _PROMPT_CACHE[name] = (now + PROMPT_CACHE_TTL, text)
    return text


def _read_prompt(name: str) -> str:
    # Only reach for Langfuse when it's actually configured (keys present), so an
    # unconfigured setup silently uses the bundled prompts instead of warning per
    # load. When configured, an outage still degrades to the bundled file.
    if PROMPTS_BACKEND == "langfuse" and os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"):
        try:
            from langfuse import Langfuse
            return Langfuse().get_prompt(name, type="text", label=PROMPTS_LABEL).prompt
        except Exception as exc:
            import logging
            logging.warning(f"Langfuse prompt '{name}' unavailable ({exc}); using bundled file")
    return (PROMPTS_DIR / f"{name}.md").read_text()
