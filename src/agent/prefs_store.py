"""Per-user preferences — user-level memory (Requirement 4).

Two kinds of per-user personalization, both set conversationally and remembered
as a SINGLE coherent string each (never a growing, self-contradicting list):

  - **tone**   — how a user wants answers to *sound and be framed* (voice +
                 emphasis: "formal", "warm", "explain everything in financial
                 terms"). Replaceable — a new tone overwrites the old.
  - **format** — structural preferences (tables vs bullets, length, detail).
                 Kept as one consolidated statement: when a user adds a new
                 request, the `set_preference` node has an LLM merge it into the
                 existing preference, resolving contradictions in favour of the
                 latest instruction (so "use bullets" then "no bullets" ends up
                 as "no bullets", not both). This store just replaces the value.

Single per-user file, data/user_prefs.json, shaped
`{user_id: {"tone": str, "prefs": str}}` (a legacy list `prefs` is tolerated on
read and collapsed). Backends (config.PREFS_BACKEND):
  - "file":     reads/writes data/user_prefs.json directly.
  - "postgres": a `user_prefs` table (user_id, prefs jsonb, tone text) — no local
                file is read; seed it once with scripts/seed_backends.py.
"""
import json
import logging
import threading

from src.agent import config

_PREFS_FILE = config.DATA_DIR / "user_prefs.json"
_LOCK = threading.Lock()


def _as_str(value) -> str:
    """Normalize a stored pref value to a string (legacy lists get joined)."""
    if isinstance(value, list):
        return " ".join(v for v in value if v)
    return value or ""


# ── Format preference (a single, LLM-consolidated string) ───────────────────
def get_pref(user_id: str) -> str:
    """This user's consolidated formatting preference (empty if none)."""
    if config.PREFS_BACKEND == "postgres":
        return _pg_pref(user_id)
    return _file_pref(user_id)


def set_pref(user_id: str, preference: str) -> None:
    """Replace this user's formatting preference with the given consolidated string.

    The caller (the set_preference node) is responsible for merging any new
    request into the existing preference first; this store only persists the
    final single string.
    """
    preference = (preference or "").strip()
    with _LOCK:
        if config.PREFS_BACKEND == "postgres":
            _pg_put(user_id, preference)
        else:
            _file_put(user_id, preference)


# ── Tone (single value, replaceable — "set or edit your tone") ──────────────
def get_tone(user_id: str) -> str:
    """This user's current preferred tone (empty if they've never set one)."""
    if config.PREFS_BACKEND == "postgres":
        return _pg_tone(user_id)
    return _file_tone(user_id)


def set_tone(user_id: str, tone: str) -> None:
    """Set — or edit — this user's tone. The new value replaces any previous one."""
    tone = tone.strip()
    if not tone:
        return
    with _LOCK:
        if config.PREFS_BACKEND == "postgres":
            _pg_put_tone(user_id, tone)
        else:
            _file_put_tone(user_id, tone)


def clear_pref(user_id: str) -> None:
    """Reset a user's runtime personalization — both format preference and tone."""
    with _LOCK:
        if config.PREFS_BACKEND == "postgres":
            _pg_put(user_id, "")
            _pg_put_tone(user_id, None)
        else:
            _file_put(user_id, "")
            _file_put_tone(user_id, None)


# ── Postgres backend ────────────────────────────────────────────────────────
def _pg_pref(user_id: str) -> str:
    try:
        from src.agent import pg
        with pg.pool().connection() as c:
            row = c.execute(
                "SELECT prefs FROM user_prefs WHERE user_id = %s", (user_id,)
            ).fetchone()
        return _as_str(row[0]) if row else ""
    except Exception as exc:
        # Config read degrades gracefully (report just lacks the preference).
        logging.warning(f"prefs read for '{user_id}' failed ({exc}); using none")
        return ""


def _pg_tone(user_id: str) -> str:
    try:
        from src.agent import pg
        with pg.pool().connection() as c:
            row = c.execute(
                "SELECT tone FROM user_prefs WHERE user_id = %s", (user_id,)
            ).fetchone()
        return (row[0] or "") if row else ""
    except Exception as exc:
        logging.warning(f"tone read for '{user_id}' failed ({exc}); using none")
        return ""


def _pg_put(user_id: str, preference: str) -> None:
    # Touches only `prefs` on conflict, so a user's tone is left intact. Stored as
    # a JSON string scalar in the jsonb column.
    from src.agent import pg
    with pg.pool().connection() as c:
        c.execute(
            "INSERT INTO user_prefs (user_id, prefs) VALUES (%s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET prefs = EXCLUDED.prefs",
            (user_id, json.dumps(preference)),
        )


def _pg_put_tone(user_id: str, tone: str | None) -> None:
    # Touches only `tone` on conflict, so the format preference is left intact.
    from src.agent import pg
    with pg.pool().connection() as c:
        c.execute(
            "INSERT INTO user_prefs (user_id, tone) VALUES (%s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET tone = EXCLUDED.tone",
            (user_id, tone),
        )


# ── File backend ────────────────────────────────────────────────────────────
def _load() -> dict:
    return json.loads(_PREFS_FILE.read_text()) if _PREFS_FILE.exists() else {}


def _entry(data: dict, user_id: str) -> dict:
    """A user's runtime entry, normalizing the legacy bare-list format."""
    e = data.get(user_id, {})
    return {"prefs": e} if isinstance(e, list) else dict(e)


def _save(data: dict) -> None:
    _PREFS_FILE.parent.mkdir(exist_ok=True)
    tmp = _PREFS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(_PREFS_FILE)


def _file_pref(user_id: str) -> str:
    return _as_str(_entry(_load(), user_id).get("prefs", ""))


def _file_tone(user_id: str) -> str:
    return _entry(_load(), user_id).get("tone") or ""


def _file_put(user_id: str, preference: str) -> None:
    data = _load()
    entry = _entry(data, user_id)
    entry["prefs"] = preference
    data[user_id] = entry
    _save(data)


def _file_put_tone(user_id: str, tone: str | None) -> None:
    data = _load()
    entry = _entry(data, user_id)
    if tone is None:
        entry.pop("tone", None)
    else:
        entry["tone"] = tone
    data[user_id] = entry
    _save(data)
