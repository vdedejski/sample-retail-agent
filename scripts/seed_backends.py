"""One-time bootstrap: load the authored seed files into their databases.

The app runs in one of two modes. In the default *local* mode it reads its seed
data straight from files (data/, golden_bucket/, src/agent/prompts/). In
*database* mode — the ``*_BACKEND`` env vars pointed at Postgres / Qdrant / S3 /
Langfuse — the app connects only to those services and reads no static files at
launch, so the seed data must be loaded into them first. That is this script.

It reads each authored source and writes it to whichever backend is configured:

    source                       destination (when configured)     env
    ──────────────────────────   ───────────────────────────────   ────────────────────────
    data/persona.md              Postgres  personas                 PERSONA_BACKEND=postgres
    data/user_prefs.json         Postgres  user_prefs               PREFS_BACKEND=postgres
    golden_bucket/*.json         Qdrant    golden_trios (vectors)   VECTOR_BACKEND=qdrant
    golden_bucket/*.json         S3        golden_bucket/ (raw)     STORAGE_BACKEND=s3
    src/agent/prompts/*.md       Langfuse  Prompt Management        PROMPTS_BACKEND=langfuse

Anything still on a file backend is left in place (and reported, so the output
shows exactly what got seeded where). Everything is idempotent (upsert), so
re-running is safe.

    python scripts/seed_backends.py
"""
import os
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json

from src.agent import config, golden
from src.agent.persona_store import _from_file


def seed_persona() -> None:
    """data/persona.md → Postgres personas table."""
    if config.PERSONA_BACKEND != "postgres":
        print("• PERSONA_BACKEND=file — persona stays in data/persona.md (not seeded)")
        return
    from src.agent import pg
    text = _from_file()
    with pg.pool().connection() as c:
        c.execute(
            "INSERT INTO personas (name, text) VALUES (%s, %s) "
            "ON CONFLICT (name) DO UPDATE SET text = EXCLUDED.text",
            (config.PERSONA_NAME, text),
        )
    print(f"✓ persona '{config.PERSONA_NAME}' → Postgres personas ({len(text)} chars)")


def seed_prefs() -> None:
    """data/user_prefs.json (tone + prefs) → Postgres user_prefs table."""
    if config.PREFS_BACKEND != "postgres":
        print("• PREFS_BACKEND=file — prefs stay in data/user_prefs.json (not seeded)")
        return
    from src.agent import pg
    seed_file = config.DATA_DIR / "user_prefs.json"
    if not seed_file.exists():
        print("• no data/user_prefs.json — skipping pref defaults")
        return
    with pg.pool().connection() as c:
        for user, entry in json.loads(seed_file.read_text()).items():
            # Normalize legacy shapes (bare list, or a list under "prefs") to a
            # single consolidated string, matching the runtime prefs model.
            entry = {"prefs": entry} if isinstance(entry, list) else entry
            prefs = entry.get("prefs") or ""
            if isinstance(prefs, list):
                prefs = " ".join(p for p in prefs if p)
            tone = entry.get("tone") or None
            c.execute(
                "INSERT INTO user_prefs (user_id, prefs, tone) VALUES (%s, %s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET prefs = EXCLUDED.prefs, "
                "tone = EXCLUDED.tone",
                (user, json.dumps(prefs), tone),
            )
            print(f"✓ prefs for '{user}' → Postgres user_prefs "
                  f"(format{', tone' if tone else ''})")


def seed_trios() -> None:
    """golden_bucket/*.json → Qdrant (embeddings) and/or S3 (raw JSON)."""
    trios = _local_trios()
    if not trios:
        print("• no golden_bucket/*.json — skipping trio seeding")
        return
    seeded = False
    if config.STORAGE_BACKEND == "s3":
        _trios_to_s3(trios)
        seeded = True
    if config.VECTOR_BACKEND == "qdrant":
        added = golden.ingest_trios_to_qdrant(trios)
        print(f"✓ {len(trios)} trios embedded → Qdrant "
              f"'{golden.QdrantRetriever.COLLECTION}' ({added} new, {len(trios) - added} already present)")
        seeded = True
    if not seeded:
        print("• STORAGE_BACKEND/VECTOR_BACKEND are local — trios stay in golden_bucket/ (not seeded)")


def seed_prompts() -> None:
    """src/agent/prompts/*.md → Langfuse Prompt Management."""
    if config.PROMPTS_BACKEND != "langfuse":
        print("• PROMPTS_BACKEND=files — prompts stay bundled in src/agent/prompts/ (not seeded)")
        return
    if not (os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")):
        print("• PROMPTS_BACKEND=langfuse but LANGFUSE_* unset — cannot seed prompts")
        return
    from langfuse import Langfuse
    lf = Langfuse()
    for path in sorted(config.PROMPTS_DIR.glob("*.md")):
        lf.create_prompt(
            name=path.stem, prompt=path.read_text(),
            labels=[config.PROMPTS_LABEL], type="text",
        )
        print(f"✓ prompt '{path.stem}' → Langfuse (label={config.PROMPTS_LABEL})")
    lf.flush()


# ── helpers ─────────────────────────────────────────────────────────────────
def _local_trios() -> list[dict]:
    """Read the authored trios straight off disk (the seed source of truth)."""
    bucket = config.PROJECT_ROOT / "golden_bucket"
    return [json.loads(p.read_text()) for p in sorted(bucket.glob("*.json"))]


def _trios_to_s3(trios: list[dict]) -> None:
    from src.agent import aws
    s3 = aws.client("s3")
    for trio in trios:
        s3.put_object(
            Bucket=config.S3_BUCKET,
            Key=f"{config.S3_TRIOS_PREFIX}{trio['id']}.json",
            Body=json.dumps(trio).encode(),
            ContentType="application/json",
        )
    print(f"✓ {len(trios)} trios → S3 {config.S3_BUCKET}/{config.S3_TRIOS_PREFIX}")


if __name__ == "__main__":
    print("Seeding configured backends from the authored files…\n")
    failures = 0
    for step in (seed_persona, seed_prefs, seed_trios, seed_prompts):
        try:
            step()
        except Exception as exc:
            failures += 1
            print(f"✗ {step.__name__} failed ({exc}) — are the target services up?")
    print("\nDone." if not failures else f"\nDone with {failures} failure(s) — see above.")
