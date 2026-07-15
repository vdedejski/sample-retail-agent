"""Report persona (tone/voice) — business-owned config, read per request.

"file" backend reads data/persona.md. "postgres" backend reads the active
persona from the `personas` table, so a non-developer can change the report tone
through an admin UI with no redeploy. Reads happen every turn either way, so an
edit applies to the very next report. Postgres failures fall back to the file.
"""
import logging
import re

from src.agent import config

_PERSONA_FILE = config.DATA_DIR / "persona.md"


def get_persona() -> str:
    """Return the active persona text (tone instructions), or '' if none."""
    if config.PERSONA_BACKEND == "postgres":
        try:
            from src.agent import pg
            with pg.pool().connection() as c:
                row = c.execute(
                    "SELECT text FROM personas WHERE name = %s", (config.PERSONA_NAME,)
                ).fetchone()
            if row and row[0]:
                return row[0].strip()
        except Exception as exc:
            logging.warning(f"Persona '{config.PERSONA_NAME}' from Postgres unavailable "
                            f"({exc}); using data/persona.md")
    return _from_file()


def _from_file() -> str:
    if not _PERSONA_FILE.exists():
        return ""
    lines = _PERSONA_FILE.read_text().splitlines()
    body = "\n".join(ln for ln in lines if not ln.startswith("#"))
    return re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL).strip()
